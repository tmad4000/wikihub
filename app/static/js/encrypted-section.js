/*
 * Page side of encrypted sections (wikihub-vha, docs/encrypted-sections.md).
 *
 * Passphrases and decrypted text live only inside the sandboxed frame
 * /static/encrypted-section.html. This script sizes and themes those frames
 * and, in the editor, moves CIPHERTEXT between the frame and the Markdown.
 */
(function () {
  'use strict';
  var FRAME = '/static/encrypted-section.html?v=1';
  var SANDBOX = 'allow-scripts allow-popups allow-popups-to-escape-sandbox';
  var BLOCK_RE = /^```wikihub-encrypted[ \t]*\r?\n(\{.*\})[ \t]*\r?\n```[ \t]*$/gm;
  var dialog = null, compose = null;

  function theme() {
    var t = document.documentElement.getAttribute('data-theme');
    if (t === 'light' || t === 'dark') return t;
    return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  }
  function frames() { return Array.prototype.slice.call(document.querySelectorAll('iframe.encrypted-section-frame')); }
  function tell(frame, msg) {
    msg.wikihubEncrypted = 1;
    // '*' because a sandboxed frame has an opaque origin; only theme and
    // ciphertext are ever sent.
    if (frame.contentWindow) frame.contentWindow.postMessage(msg, '*');
  }
  function retheme() { frames().forEach(function (f) { tell(f, { theme: theme() }); }); }
  new MutationObserver(retheme).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', retheme);

  window.addEventListener('message', function (event) {
    var d = event.data;
    if (!d || d.wikihubEncrypted !== 1) return;
    var frame = frames().filter(function (f) { return f.contentWindow === event.source; })[0];
    if (!frame) return;
    if (d.type === 'ready') {
      tell(frame, { theme: theme() });
      if (compose && compose.frame === frame) tell(frame, { type: 'compose', blocks: compose.blocks, selected: compose.selected });
    } else if (d.type === 'height' && d.height > 0) {
      frame.style.height = Math.min(d.height, 20000) + 'px';
    } else if (compose && compose.frame === frame) {
      if (d.type === 'save') save(d.index, d.block);
      else if (d.type === 'cancel') close();
    }
  });
  retheme();

  // ---- editor ----------------------------------------------------------------
  var ta = document.getElementById('editor-textarea');
  // The owner's button is "Private section" (private-section.js), whose dialog
  // offers the passphrase option; other editors get the direct button.
  var button = document.getElementById('encrypt-section-btn') || document.getElementById('private-section-btn');
  if (!ta || !button) return;

  function findBlocks(text) {
    var out = [], m;
    BLOCK_RE.lastIndex = 0;
    while ((m = BLOCK_RE.exec(text))) {
      try { out.push({ start: m.index, end: BLOCK_RE.lastIndex, block: JSON.parse(m[1]) }); } catch (_e) {}
    }
    return out;
  }
  function fence(block) { return '```wikihub-encrypted\n' + JSON.stringify(block) + '\n```'; }

  // Insert at the first blank line at or after `pos` that is outside the
  // frontmatter, any code fence and any private section, so a list, table or
  // paragraph is not cut and one private section never ends another early.
  // `avoid`: section ranges from the server, when the caller has them.
  function insertAfter(text, pos, block, avoid) {
    var fm = window.WikihubEditorSurface.splitFrontmatter(text).fm.length;
    var at = fm, open = null, band = false, lines = text.slice(fm).split('\n');
    pos = Math.max(pos, fm);
    for (var i = 0; i < lines.length; i++) {
      var end = at + lines[i].length, m = lines[i].match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
      if (m && !open) open = m[1];
      else if (m && m[1][0] === open[0] && m[1].length >= open.length && !m[2].trim()) open = null;
      else if (!open) {
        (lines[i].match(/<!--\s*\/?private\b/gi) || []).forEach(function (t) { band = t.indexOf('/') === -1; });
        if (!band && end >= pos && !lines[i].trim()
          && !(avoid || []).some(function (s) { return at > s.start && at < s.end; })) break;
      }
      at = end + 1;
    }
    at = Math.min(at, text.length);
    var before = text.slice(0, at).replace(/\n+$/, ''), after = text.slice(at).replace(/^\n+/, '');
    return (before ? before + '\n\n' : '') + block + '\n' + (after ? '\n' + after : '');
  }

  function open() {
    var surface = window.WikihubEditorSurface;
    if (!surface || dialog) return;
    surface.flush();
    var found = findBlocks(ta.value), selected = -1;
    if (surface.mode() === 'markdown') {
      found.forEach(function (f, i) { if (ta.selectionStart >= f.start && ta.selectionStart <= f.end) selected = i; });
    }
    dialog = document.createElement('dialog');
    dialog.className = 'encrypted-section-dialog';
    dialog.setAttribute('aria-label', 'Encrypted section');
    var frame = document.createElement('iframe');
    frame.className = 'encrypted-section-frame';
    frame.title = 'Encrypted section';
    frame.setAttribute('sandbox', SANDBOX);
    frame.src = FRAME;
    compose = { frame: frame, blocks: found.map(function (f) { return f.block; }), selected: selected, text: ta.value, caret: ta.selectionEnd };
    dialog.appendChild(frame);
    dialog.addEventListener('close', close);
    document.body.appendChild(dialog);
    dialog.showModal();
    frame.focus();
  }

  function close() {
    var d = dialog;
    dialog = null; compose = null;
    if (d) { d.remove(); button.focus(); }
  }

  function apply(next) {
    var surface = window.WikihubEditorSurface;
    return Promise.resolve(surface.setContent(next)).then(function () {
      ta.dispatchEvent(new Event('input', { bubbles: true }));
      if (surface.mode() === 'preview') surface.switchMode('preview');
    });
  }

  function save(index, block) {
    var surface = window.WikihubEditorSurface, c = compose, text = ta.value, next;
    if (index >= 0) {
      var target = findBlocks(text)[index];
      if (!target || JSON.stringify(target.block) !== JSON.stringify(c.blocks[index])) {
        window.alert('This page changed while the section was open. Close this and try again.');
        return;
      }
      next = text.slice(0, target.start) + fence(block) + text.slice(target.end);
    } else {
      var pos = surface.mode() === 'markdown' ? c.caret : surface.caretOffset();
      next = insertAfter(ta.value, pos, fence(block));
    }
    close();
    apply(next);
  }

  window.WikihubEncryptedSection = { open: open, insertAfter: insertAfter, apply: apply };
  if (button.id === 'encrypt-section-btn') button.addEventListener('click', open);
})();
