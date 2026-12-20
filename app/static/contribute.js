(() => {
  const panel = document.querySelector('section.contribute');
  const get = selector => panel.querySelector(selector);
  const mode = panel.dataset.mode;
  const title = document.title;
  const form = get('form');
  const name = get('input');
  const list = get('#contrib-items');
  const notice = get('[role=alert]');
  const post = get('[data-post]');
  let draft;

  function show(state) {
    get('[data-start]').hidden = state !== 'start';
    if (get('[data-match]')) get('[data-match]').hidden = state !== 'start';
    get('[data-guide]').hidden = state !== 'guide';
    form.hidden = !['guide', 'edit'].includes(state);
    get('[data-review]').hidden = state !== 'review';
    get('[data-done]').hidden = state !== 'done';
    get('small').hidden = state === 'start';
    notice.hidden = true;
    document.title = state === 'start' ? title : get('h2').textContent + ' · ' + title;
    get('h2').focus({preventScroll: true});
    panel.scrollIntoView({block: 'start'});
  }

  const prompt = get('[data-guide] textarea');
  prompt.value = (mode === 'asks'
    ? 'Help me brainstorm up to 50 specific things someone in my community could help me with. Ask about my projects and needs first.'
    : 'Help me draft a list for ' + title + '. Ask me what I want to contribute first.') +
    ' Use only facts I confirm. Omit private details and contact information. Return one short item per line in a single plain text block, without numbering or a heading.';
  const target = location.origin + location.pathname + '#contribute';
  prompt.value += ' After the block, include a link labelled “Review on WikiHub” to ' + target +
    '. For up to five short items, prefill it by appending ?items= followed by the URL-encoded list with %0A between items. For longer lists leave the link unchanged and remind me to copy and paste the block.';
  get('[data-help]').onclick = () => show('guide');
  async function copyPrompt(event) {
    const prompt = event.currentTarget.closest('[data-match], [data-guide]').querySelector('textarea');
    const button = event.currentTarget;
    try {
      await navigator.clipboard.writeText(prompt.value);
      button.textContent = 'Copied';
    } catch {
      prompt.select();
      button.textContent = 'Select Copy on your device';
    }
  }
  get('[data-copy]').onclick = copyPrompt;
  if (get('[data-match-copy]')) get('[data-match-copy]').onclick = copyPrompt;
  get('[data-add]').onclick = () => { show('edit'); name.focus(); };
  get('[data-back]').onclick = () => show('edit');
  get('[data-cancel]').onclick = () => show('start');
  get('[data-reload]').onclick = () => location.reload();

  function error(message) {
    notice.textContent = message;
    notice.hidden = false;
    notice.scrollIntoView({block: 'nearest'});
  }
  form.onsubmit = event => {
    event.preventDefault();
    const items = list.value.split(/\r?\n/).map(line =>
      line.trim().replace(/^(?:[-*•]|\d+[.)])\s+/, '').replace(/\t/g, ' ')
    ).filter(Boolean);
    if (!name.value.trim()) return error('Enter your name.');
    if (!items.length || items.length > 100 || items.some(s => s.length > 1000))
      return error('Include 1–100 lines with up to 1,000 characters each.');
    draft = {name: name.value.trim(), items, mode};
    get('[data-review] p').textContent = items.length + (items.length === 1 ? ' item' : ' items') + ' under ' + draft.name +
      ' · Anyone with the link can read these. Check for private details before publishing.';
    get('ol').replaceChildren(...items.map(text => {
      const li = document.createElement('li');
      li.textContent = text;
      return li;
    }));
    show('review');
  };
  post.onclick = async () => {
    post.disabled = get('[data-back]').disabled = true;
    notice.hidden = true;
    try {
      const response = await fetch(panel.dataset.url, {
        method: 'POST', headers: {'Content-Type': 'application/json',
          'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content},
        body: JSON.stringify(draft)
      });
      const result = await response.json();
      if (!response.ok || !result.published)
        return error(result.message || 'Could not publish. Your draft is still here.');
      show('done');
    } catch {
      error('Could not confirm publication. Check the page before retrying. Your draft is still here.');
    } finally {
      post.disabled = get('[data-back]').disabled = false;
    }
  };

  // Fragments stay client-side. Opening a link never sends a contribution.
  function prefill() {
    if (location.hash.startsWith('#contribute?')) {
      const params = new URLSearchParams(location.hash.slice('#contribute?'.length));
      name.value = params.get('name') || '';
      list.value = params.get('asks') || params.get('items') || '';
      history.replaceState(history.state, '', location.pathname + location.search);
      show('edit');
    } else if (location.hash === '#contribute') show('edit');
  }
  window.addEventListener('hashchange', prefill);
  prefill();
})();
