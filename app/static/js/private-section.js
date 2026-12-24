/*
 * "Private section" dialog for the wiki owner (wikihub-td1): add a section, or
 * change an existing one, that is visible to only the owner, to named accounts,
 * or (handed over to encrypted-section.js) to anyone with a passphrase.
 *
 * The section is stored as <!-- private @alice @bob --> ... <!-- /private -->.
 * The server decides who sees it (app/content_utils.py); this only writes text.
 */
(function () {
  'use strict';
  var ta = document.getElementById('editor-textarea');
  var button = document.getElementById('private-section-btn');
  if (!ta || !button) return;
  var MARKER = /<!--\s*(\/?)private\b([\s\S]*?)-->/gi;
  var NAMES = /^(?:[\s,]+@[\w-]+)+\s*$/;

  function el(tag, props, children) {
    var node = document.createElement(tag);
    Object.keys(props || {}).forEach(function (k) { node[k] = props[k]; });
    (children || []).forEach(function (c) { node.append(c); });
    return node;
  }

  // Character ranges of fenced code, where markers are literal text.
  function fences(text) {
    var out = [], open = null, at = 0;
    text.split('\n').forEach(function (line) {
      var m = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
      if (m && !open) open = { mark: m[1], start: at };
      else if (m && m[1][0] === open.mark[0] && m[1].length >= open.mark.length && !m[2].trim()) { out.push([open.start, at + line.length]); open = null; }
      at += line.length + 1;
    });
    if (open) out.push([open.start, text.length]);
    return out;
  }

  function findSections(text) {
    var code = fences(text), out = [], open = null, m;
    MARKER.lastIndex = 0;
    while ((m = MARKER.exec(text))) {
      var at = m.index;
      if (code.some(function (c) { return at >= c[0] && at < c[1]; })) continue;
      if (!m[1] && !open) open = { start: at, inner: MARKER.lastIndex, names: NAMES.test(m[2]) ? m[2].match(/[\w-]+/g) : [] };
      else if (m[1] && open) {
        open.end = MARKER.lastIndex;
        open.raw = text.slice(open.start, open.end);
        open.text = text.slice(open.inner, at).replace(/^\n+|\s+$/g, '');
        out.push(open);
        open = null;
      }
    }
    return out;
  }

  function problem(text) {
    if (!text.trim()) return 'Write the text for this section.';
    MARKER.lastIndex = 0;
    if (MARKER.test(text)) return 'Remove the <!-- private --> markers from the text. This dialog adds them.';
    var last = fences(text + '\n').pop();
    if (last && last[1] > text.length) return 'Close the ``` code block in the text first.';
    return '';
  }

  function openDialog() {
    // Read at click time: base.html loads encrypted-section.js after this file.
    var surface = window.WikihubEditorSurface, encrypted = window.WikihubEncryptedSection;
    if (!surface || !encrypted || document.querySelector('dialog.encrypted-section-dialog')) return;
    surface.flush();
    var original = ta.value, sections = findSections(original);
    var markdown = surface.mode() === 'markdown';
    var selStart = ta.selectionStart, selEnd = ta.selectionEnd;
    var people = [], timer = null, asked = 0;

    var pick = el('select');
    pick.append(el('option', { value: '-1', textContent: 'New section' }));
    sections.forEach(function (s, i) {
      pick.append(el('option', { value: String(i), textContent: (s.text.split('\n')[0] || 'Empty section').slice(0, 60) }));
    });
    var pickLabel = el('label', { className: 'block', hidden: !sections.length }, ['Section', pick]);
    var text = el('textarea');
    var textLabel = el('label', { className: 'block' }, ['Text', text]);
    var radios = {};
    var choices = [['me', 'Only me'], ['people', 'Me and people I choose'], ['pass', 'Anyone with a passphrase (encrypted)']].map(function (c) {
      radios[c[0]] = el('input', { type: 'radio', name: 'private-section-who', value: c[0] });
      return el('label', { className: 'choice' }, [radios[c[0]], c[1]]);
    });
    var chips = el('div', { className: 'private-section-people' });
    var search = el('input', { type: 'text', placeholder: 'Name, username or full email', autocomplete: 'off', spellcheck: false });
    var results = el('div', { className: 'private-section-suggestions' });
    var peopleBox = el('div', { className: 'private-section-form', style: 'padding:0' }, [
      chips, el('label', { className: 'block' }, ['Add a WikiHub account', search]), results,
      el('p', { className: 'note', textContent: 'They must also be able to open this page. If it is private, share the page with them too.' }),
    ]);
    var note = el('p', { className: 'note' });
    var msg = el('p', { className: 'msg' });
    msg.setAttribute('role', 'alert');
    var saveBtn = el('button', { type: 'submit', className: 'primary' });
    var cancel = el('button', { type: 'button', textContent: 'Cancel' });
    var form = el('form', { className: 'private-section-form', noValidate: true }, [
      el('h2', { textContent: 'Private section' }), pickLabel, textLabel,
      el('fieldset', {}, [el('legend', { textContent: 'Who can see it' })].concat(choices)),
      peopleBox, note, msg, el('div', { className: 'actions' }, [saveBtn, cancel]),
    ]);
    var dialog = el('dialog', { className: 'encrypted-section-dialog' }, [form]);
    dialog.setAttribute('aria-label', 'Private section');

    function who() { return Object.keys(radios).filter(function (k) { return radios[k].checked; })[0]; }
    function refresh() {
      var w = who(), index = Number(pick.value);
      textLabel.hidden = w === 'pass';
      peopleBox.hidden = w !== 'people';
      radios.pass.parentNode.hidden = index >= 0;
      note.textContent = w === 'pass'
        ? 'Not even WikiHub can read it, and a lost passphrase cannot be recovered.'
        : 'WikiHub stores this text and hides it from everyone else. For passwords, use a passphrase instead.';
      saveBtn.textContent = w === 'pass' ? 'Continue' : index >= 0 ? 'Update section' : 'Insert section';
      msg.textContent = '';
    }
    function drawPeople() {
      chips.replaceChildren.apply(chips, people.map(function (name) {
        var chip = el('button', { type: 'button', textContent: '@' + name + ' ×', title: 'Remove @' + name });
        chip.setAttribute('aria-label', 'Remove @' + name);
        chip.addEventListener('click', function () { people = people.filter(function (p) { return p !== name; }); drawPeople(); search.focus(); });
        return chip;
      }));
    }
    function load() {
      var s = sections[Number(pick.value)];
      text.value = s ? s.text : (markdown ? original.slice(selStart, selEnd) : '');
      people = s ? s.names.slice() : [];
      radios[people.length ? 'people' : 'me'].checked = true;
      drawPeople();
      refresh();
    }
    function add(name) {
      if (people.indexOf(name) === -1) people.push(name);
      search.value = '';
      results.replaceChildren();
      msg.textContent = '';
      drawPeople();
      search.focus();
    }
    function lookup() {
      var q = search.value.trim(), mine = ++asked;
      results.replaceChildren();
      if (q.replace(/^@/, '').length < 2) return;
      fetch('/api/v1/users/search?q=' + encodeURIComponent(q)).then(function (r) {
        if (!r.ok) throw new Error('search');
        return r.json();
      }).then(function (d) {
        if (mine !== asked) return;
        if (!d.users.length) { results.append(el('p', { className: 'note', textContent: 'No WikiHub account matches.' })); return; }
        d.users.forEach(function (u) {
          var b = el('button', { type: 'button', textContent: '@' + u.username + (u.display_name ? ' · ' + u.display_name : '') });
          b.addEventListener('click', function () { add(u.username); });
          results.append(b);
        });
      }).catch(function () {
        if (mine === asked) results.append(el('p', { className: 'note', textContent: 'Search failed. Try again.' }));
      });
    }
    function close() { clearTimeout(timer); dialog.remove(); button.focus(); }

    search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(lookup, 200); });
    search.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      var first = results.querySelector('button');
      if (first) first.click();
    });
    form.addEventListener('change', function (e) { if (e.target === pick) load(); else if (e.target.type === 'radio') refresh(); });
    cancel.addEventListener('click', close);
    dialog.addEventListener('close', close);
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (who() === 'pass') { close(); encrypted.open(); return; }
      var bad = problem(text.value);
      if (!bad && who() === 'people' && !people.length) bad = 'Choose at least one person from the search results.';
      if (!bad && who() === 'people' && search.value.trim()) bad = 'Pick a person from the search results, or clear the search box.';
      if (bad) { msg.textContent = bad; return; }
      surface.flush();
      if (ta.value !== original) { msg.textContent = 'This page changed while the dialog was open. Close it and try again.'; return; }
      var names = who() === 'people' ? people.map(function (p) { return ' @' + p; }).join('') : '';
      var block = '<!-- private' + names + ' -->\n' + text.value.replace(/\s+$/, '') + '\n<!-- /private -->';
      var s = sections[Number(pick.value)], next;
      if (s) next = original.slice(0, s.start) + block + original.slice(s.end);
      else {
        // Moving selected text into the section: take it out of the public page.
        var moved = markdown && selEnd > selStart;
        var pos = markdown ? selStart : surface.caretOffset();
        next = encrypted.insertAfter(moved ? ta.value.slice(0, selStart) + ta.value.slice(selEnd) : ta.value, pos, block);
      }
      close();
      encrypted.apply(next);
    });

    // Preselect the section the Markdown caret is in.
    sections.forEach(function (s, i) { if (markdown && selStart >= s.start && selEnd <= s.end) pick.value = String(i); });
    load();
    document.body.append(dialog);
    dialog.showModal();
    text.focus();
  }

  button.addEventListener('click', openDialog);
})();
