/*
 * "Private section" dialog for the wiki owner (wikihub-td1): add a section, or
 * change an existing one, that is visible to only the owner, to named accounts,
 * or (handed over to encrypted-section.js) to anyone with a passphrase.
 *
 * The section is stored as <!-- private @alice @bob --> ... <!-- /private -->.
 * The server decides who sees it (app/content_utils.py) and also tells this
 * dialog where the sections are; this only writes text.
 */
(function () {
  'use strict';
  var ta = document.getElementById('editor-textarea');
  var button = document.getElementById('private-section-btn');
  if (!ta || !button) return;
  var MARKER = /<!--\s*\/?private\b/i;

  function el(tag, props, children) {
    var node = document.createElement(tag);
    Object.keys(props || {}).forEach(function (k) { node[k] = props[k]; });
    (children || []).forEach(function (c) { node.append(c); });
    return node;
  }

  // The server's own parser finds the sections, so the two can never disagree
  // about where private text starts and ends.
  function findSections(text) {
    var cfg = JSON.parse(document.getElementById('editor-config').textContent);
    return fetch('/@' + cfg.owner + '/' + cfg.slug + '/-/private-sections', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content: text }),
    }).then(function (r) {
      if (!r.ok) throw new Error('sections');
      return r.json();
    }).then(function (d) {
      d.sections.forEach(function (s) { s.text = text.slice(s.inner_start, s.inner_end).replace(/^\n+|\s+$/g, ''); });
      return d.sections;
    });
  }
  function fingerprint(sections) {
    return JSON.stringify(sections.map(function (s) { return s.people.slice().sort().join() + '\n' + s.text.trim(); }).sort());
  }

  function problem(text) {
    if (!text.trim()) return 'Write the text for this section.';
    if (MARKER.test(text)) return 'This text contains a private section marker. Edit it in the Markdown tab instead.';
    return '';
  }

  var opening = false;
  function start() {
    var surface = window.WikihubEditorSurface;
    if (!surface || opening) return;
    surface.flush();
    var text = ta.value;
    opening = true;
    findSections(text).then(function (sections) { openDialog(text, sections); }, function () {
      window.alert('Could not read this page\u2019s private sections. Try again.');
    }).finally(function () { opening = false; });
  }

  function openDialog(original, sections) {
    // Read at click time: base.html loads encrypted-section.js after this file.
    var surface = window.WikihubEditorSurface, encrypted = window.WikihubEncryptedSection;
    if (!surface || !encrypted || document.querySelector('dialog.encrypted-section-dialog')) return;
    surface.flush();
    if (ta.value !== original) { window.alert('The page changed. Press Private section again.'); return; }
    var damaged = sections.some(function (s) { return s.damaged; });
    var markdown = surface.mode() === 'markdown';
    var selStart = ta.selectionStart, selEnd = ta.selectionEnd;
    // Selected text moves into the new section, unless that would cut through
    // an existing one.
    var movable = markdown && selEnd > selStart && !MARKER.test(original.slice(selStart, selEnd))
      && !sections.some(function (s) { return selStart < s.end && selEnd > s.start; });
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
      msg.textContent = damaged && w !== 'pass'
        ? 'This page has a private section that is not closed, or one inside another. Fix its markers in the Markdown tab first.' : '';
      saveBtn.disabled = damaged && w !== 'pass';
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
      text.value = s ? s.text : (movable ? original.slice(selStart, selEnd) : '');
      people = s ? s.people.slice() : [];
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
      var s = sections[Number(pick.value)], next, base = original;
      if (s) next = original.slice(0, s.start) + block + original.slice(s.end);
      else {
        var pos = markdown ? selStart : surface.caretOffset();
        base = ta.value; // finding the Visual caret can tidy whitespace
        var cut = movable ? selEnd - selStart : 0;
        next = encrypted.insertAfter(cut ? base.slice(0, selStart) + base.slice(selEnd) : base, pos, block,
          sections.map(function (o) { return o.start < selStart ? o : { start: o.start - cut, end: o.end - cut }; }));
      }
      // Ask the server to read the result: every other section must be
      // unchanged and this one must hold exactly this text and these people.
      var expected = sections.filter(function (o) { return o !== s; }).concat([{ people: names ? people : [], text: text.value }]);
      saveBtn.disabled = true;
      findSections(next).then(function (now) {
        saveBtn.disabled = false;
        if (!dialog.isConnected) return;
        if (fingerprint(now) !== fingerprint(expected) || now.some(function (o) { return o.damaged; })) {
          msg.textContent = 'This would change what is private on the page, so nothing was inserted. Check for an unclosed code block, or edit in the Markdown tab.';
          return;
        }
        if (ta.value !== base) { msg.textContent = 'This page changed while the dialog was open. Close it and try again.'; return; }
        close();
        encrypted.apply(next);
      }, function () { saveBtn.disabled = false; msg.textContent = 'Could not check the section. Try again.'; });
    });

    // Preselect the section the Markdown caret is in.
    sections.forEach(function (s, i) { if (markdown && selStart >= s.start && selEnd <= s.end) pick.value = String(i); });
    load();
    document.body.append(dialog);
    dialog.showModal();
    text.focus();
  }

  button.addEventListener('click', start);
})();
