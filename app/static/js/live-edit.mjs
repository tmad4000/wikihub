import {Replica, position} from './live-ot.mjs';

const {actor, page, csrf} = document.querySelector('.live').dataset;
const field = document.querySelector('#live-body');
const status = document.querySelector('#live-status');
const peers = document.querySelector('#live-peers');
const layer = document.querySelector('#live-layer');
const download = document.querySelector('#live-download');
const client = crypto.randomUUID().replaceAll('-', '');
const key = 'wikihub:live:' + page + ':' + actor;
const publish = document.querySelector('#live-checkpoint');
let checkpoint = false;
let lastSend = 0;
let replica, rev, timer, busy = false, stopped = false, composing = false;
let failures = 0, people = {}, dirty = false, storage = true;

function draft() {
  dirty = Boolean(replica.pending || replica.buffer);
  try {
    if (dirty) sessionStorage.setItem(key, JSON.stringify({rev, ...replica}));
    else sessionStorage.removeItem(key);
  } catch { storage = false; }
  download.hidden = !dirty;
}

function stop(message) {
  stopped = true;
  field.readOnly = true;
  publish.disabled = true;
  status.textContent = message;
  peers.replaceChildren();
  layer.replaceChildren();
  download.hidden = !replica;
  document.querySelector('#live-reset').hidden = !dirty;
}

function paint() {
  layer.replaceChildren();
  peers.replaceChildren();
  if (!replica || stopped) return;
  layer.style.width = field.clientWidth + 'px';
  layer.style.transform = 'translate(' + -field.scrollLeft + 'px,' + -field.scrollTop + 'px)';
  const chars = [...replica.text];
  const markers = [];
  for (const [id, peer] of Object.entries(people)) {
    const color = 'hsl(' + parseInt(id.slice(0,4),16) % 360 + ' 70% 68%)';
    const name = document.createElement('span');
    name.style.color = color;
    name.textContent = peer.name;
    peers.append(name);
    if (peer.cursor === null) continue;
    let pos = peer.cursor;
    if (replica.pending) pos = position(pos, replica.pending.op);
    if (replica.buffer) pos = position(pos, replica.buffer);
    const marker = document.createElement('i');
    marker.style.color = color;
    const label = document.createElement('b');
    label.style.backgroundColor = color;
    label.textContent = peer.name;
    marker.append(label);
    markers.push({pos, marker});
  }
  if (!markers.length) return;
  let last = 0;
  for (const {pos, marker} of markers.sort((a,b) => a.pos-b.pos)) {
    layer.append(chars.slice(last,pos).join(''), marker);
    last = pos;
  }
  layer.append(chars.slice(last).join(''), '\u200b');
}

function schedule(ms) {
  clearTimeout(timer);
  if (!stopped && !busy && !composing) timer = setTimeout(sync, ms);
}

async function sync() {
  if (busy || stopped || composing) return;
  busy = true;
  lastSend = performance.now();
  const pending = replica?.send();
  const requested = checkpoint && !!replica && !replica.buffer;
  if (pending) draft(); // persist the operation id before the request leaves
  const cursor = !replica?.buffer && document.activeElement === field ?
    [...field.value.slice(0,field.selectionEnd)].length : null;
  try {
    const res = await fetch(location.href, {
      method: 'POST', headers: {'Content-Type':'application/json', 'X-CSRFToken':csrf},
      body: JSON.stringify({client, actor, rev, cursor, defer: true, checkpoint: requested, ...pending}),
      signal: AbortSignal.timeout(12000),
    });
    if (res.status === 409) {
      const {error, recovery, recoveryRev} = await res.json();
      if (error === 'superseded' && typeof recovery === 'string' && !dirty) {
        stop('The page changed outside this session. Download the retained draft to compare it with Git.');
        field.value = recovery;
        download.hidden = false;
        const discard = document.querySelector('#live-discard-stale');
        discard.hidden = false;
        discard.onclick = async () => {
          if (!confirm('Discard this server draft for all editors? Save a copy first.')) return;
          const response = await fetch(location.href, {
            method: 'POST', headers: {'Content-Type':'application/json', 'X-CSRFToken':csrf},
            body: JSON.stringify({client, actor, discardStale: recoveryRev}),
          });
          if (response.status === 409 && (await response.json()).error === 'external') location.reload();
          else status.textContent = 'Could not discard this version. Reload and check the latest draft.';
        };
        return;
      }
      if (error === 'encrypted') return stop('Use the standard editor for encrypted sections.');
      if (error === 'superseded') return stop('The saved page or permissions changed. The server retained the earlier draft for review.');
      if (replica && !dirty && !composing) {
        field.readOnly = true;
        replica = rev = undefined;
        status.textContent = 'Refreshing…';
        return;
      }
      return stop({
        private_bands: 'Private section conflict. Download your draft before reloading.',
        frontmatter: 'Properties are protected. Download your draft before reloading.',
      }[error] || 'Page changed elsewhere. Download any draft and reload to compare.');
    }
    if ([401,403,404].includes(res.status)) return stop('Access changed. Editing stopped.');
    if (res.status >= 500 || res.status === 429) throw Error('Unavailable');
    if (!res.ok || res.redirected) return stop('Save paused. Download any draft and reload.');
    const result = await res.json();
    if (composing) return; // retry the same id after IME commits
    failures = 0;
    if (!replica) {
      let saved;
      try { saved = JSON.parse(sessionStorage.getItem(key)); } catch { storage = false; }
      if (saved) {
        replica = Object.assign(new Replica(saved.text), saved);
        field.value = replica.text;
        rev = saved.rev;
        dirty = true;
        download.hidden = false;
        if (!confirm('Resume syncing the unsaved draft in this tab? Cancel to review it without saving.')) {
          return stop('Draft paused. Download a copy before leaving.');
        }
      } else {
        replica = new Replica(result.body);
        field.value = replica.text;
        rev = result.rev;
      }
      field.readOnly = false;
    } else {
      const selection = [field.selectionStart,field.selectionEnd].map(p => [...field.value.slice(0,p)].length);
      let moved;
      try { moved = replica.receive(result.changes, selection); }
      catch { return stop('Sync interrupted. Download your draft before reloading.'); }
      if (field.value !== replica.text) {
        const chars = [...replica.text];
        const scroll = field.scrollTop, direction = field.selectionDirection;
        field.value = replica.text;
        field.setSelectionRange(...moved.map(p => chars.slice(0,p).join('').length), direction);
        field.scrollTop = scroll;
      }
      rev = result.rev;
    }
    people = result.peers;
    draft();
    paint();
    if (requested && !result.pending && !dirty) checkpoint = false;
    publish.disabled = !(dirty || result.pending);
    status.textContent = dirty ? 'Saving…' : result.pending ? 'Draft saved on server' : 'Saved to Git';
  } catch {
    failures++;
    status.textContent = dirty ? 'Offline · unsaved changes' : 'Reconnecting…';
  } finally {
    busy = false;
    schedule(failures ? Math.min(8000, 400 * 2 ** failures) : dirty ? 45 : 450);
  }
}

function changed() {
  draft();
  publish.disabled = false;
  status.textContent = storage ? 'Saving…' : 'Saving… · local recovery unavailable';
  paint();
  if (!busy && !failures) {
    clearTimeout(timer);
    timer = setTimeout(sync, Math.max(0, Math.min(100, 300 - (performance.now() - lastSend))));
  }
}
publish.onclick = () => {
  if (stopped || !replica) return;
  checkpoint = true;
  status.textContent = 'Saving to Git…';
  schedule(0);
};
let priorSelection;
field.addEventListener('input', () => {
  replica.input(field.value, [...field.value.slice(0, field.selectionEnd)].length, priorSelection);
  priorSelection = null;
  changed();
});
function history(event, redo) {
  if (event.isComposing || field.readOnly) return;
  event.preventDefault();
  const caret = replica.history(redo);
  if (caret === null) return;
  field.value = replica.text;
  field.setSelectionRange(caret, caret);
  changed();
}
field.addEventListener('keydown', e => {
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
  if (e.key.toLowerCase() === 's') { e.preventDefault(); publish.click(); }
  if (e.key.toLowerCase() === 'z') history(e, e.shiftKey);
  if (e.key.toLowerCase() === 'y') history(e, true);
});
field.addEventListener('beforeinput', e => {
  priorSelection = [field.selectionStart, field.selectionEnd];
  if (e.inputType === 'historyUndo' || e.inputType === 'historyRedo') history(e, e.inputType === 'historyRedo');
});
field.addEventListener('compositionstart', () => { composing = true; });
field.addEventListener('compositionend', () => { composing = false; schedule(0); });
field.addEventListener('scroll', paint);
window.addEventListener('resize', paint);
window.addEventListener('online', () => schedule(0));
window.addEventListener('beforeunload', e => {
  if (dirty) { e.preventDefault(); e.returnValue = true; }
});
document.querySelector('#live-reset').onclick = () => {
  if (!confirm('Discard this local draft and load the saved Markdown?')) return;
  sessionStorage.removeItem(key);
  dirty = false;
  location.reload();
};
download.onclick = () => {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([field.value], {type:'text/markdown'}));
  link.download = 'shared-body.md';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
};
sync();
