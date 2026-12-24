// Browser regression for private sections shared with accounts (wikihub-td1).
//
//   BASE_URL=http://127.0.0.1:PORT node tests/browser/private_section.mjs [--out DIR]
//
// Drives a REAL running WikiHub as the owner, two other accounts and a
// signed-out reader. Needs Playwright (PLAYWRIGHT_PATH or global).

import { existsSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { execSync } from 'node:child_process';

const outIdx = process.argv.indexOf('--out');
const OUT = outIdx !== -1 ? process.argv[outIdx + 1] : null;
const BASE = (process.env.BASE_URL || '').replace(/\/$/, '');
if (!BASE) { console.error('BASE_URL is required'); process.exit(2); }
if (OUT) mkdirSync(OUT, { recursive: true });
const pwPath = process.env.PLAYWRIGHT_PATH || join(execSync('npm root -g', { encoding: 'utf8' }).trim(), 'playwright');
if (!existsSync(join(pwPath, 'index.mjs'))) { console.log('SKIP: playwright not installed'); process.exit(0); }
const { chromium } = await import(pathToFileURL(join(pwPath, 'index.mjs')).href);

let failed = 0;
function check(name, ok, detail) {
  if (!ok) failed++;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${!ok && detail ? ' — ' + detail : ''}`);
}
async function api(method, path, body, key) {
  const res = await fetch(BASE + path, { method, headers: { 'Content-Type': 'application/json', ...(key ? { Authorization: 'Bearer ' + key } : {}) }, body: body && JSON.stringify(body) });
  const text = await res.text();
  try { return { status: res.status, data: JSON.parse(text) }; } catch { return { status: res.status, data: text }; }
}

const tag = Math.random().toString(36).slice(2, 7);
const names = { owner: 'own' + tag, friend: 'fri' + tag, other: 'oth' + tag }, keys = {};
for (const who of Object.keys(names)) {
  const r = await api('POST', '/api/v1/accounts', { username: names[who], password: 'sectionpass12345' });
  if (r.status !== 201) { console.error('seed account failed', r); process.exit(1); }
  keys[who] = r.data.api_key;
}
const O = names.owner;
await api('POST', '/api/v1/wikis', { slug: 'guide', title: 'Guide' }, keys.owner);
const md = '---\ntitle: Plan\nvisibility: public\n---\n\n# Plan\n\nFirst paragraph.\n\nMOVEME line.\n\nLast paragraph.\n';
const seed = await api('POST', `/api/v1/wikis/${O}/guide/pages`, { path: 'Plan.md', visibility: 'public', content: md }, keys.owner);
if (seed.status !== 201) { console.error('seed page failed', seed); process.exit(1); }
const stored = async () => (await api('GET', `/api/v1/wikis/${O}/guide/pages/Plan.md`, null, keys.owner)).data.content;
const url = `${BASE}/@${O}/guide/Plan`;

const browser = await chromium.launch({ headless: true, channel: process.env.PW_CHANNEL || undefined });
const errors = [];
async function newPage(key, opts) {
  const p = await (await browser.newContext({ viewport: { width: 1200, height: 850 }, ...opts })).newPage();
  p.setDefaultTimeout(8000);
  p.on('pageerror', (e) => errors.push(e.message));
  p.on('dialog', (d) => d.accept().catch(() => {}));
  if (key) await p.goto(`${BASE}/auth/login?api_key=${key}&next=/`);
  return p;
}
const shot = async (p, name) => { if (OUT) await p.screenshot({ path: join(OUT, name + '.png') }); };
const saveForm = async (p) => {
  await p.click('.btn-save');
  await p.waitForURL((u) => !u.pathname.endsWith('/edit'), { timeout: 15000 });
};

try {
  const owner = await newPage(keys.owner), friend = await newPage(keys.friend), other = await newPage(keys.other), anon = await newPage(null);
  const dlg = owner.locator('dialog.encrypted-section-dialog');
  const sees = async (p, text) => { await p.goto(url); return (await p.content()).includes(text); };

  // 1. Visual: share a new section with one account
  await owner.goto(`${url}/edit?mode=visual`);
  await owner.click('#milkdown-editor .ProseMirror p');
  await owner.click('#private-section-btn');
  await dlg.locator('textarea').fill('SHAREDTEXT for a friend');
  await dlg.getByLabel('Me and people I choose').check();
  await dlg.getByRole('button', { name: 'Insert section' }).click();
  check('sharing with nobody is refused', /Choose at least one/.test(await dlg.locator('.msg').textContent()));
  await dlg.locator('input[type=text]').fill(names.friend.slice(0, 5));
  await dlg.getByRole('button', { name: '@' + names.friend }).click();
  await shot(owner, 'ps-dialog');
  await dlg.getByRole('button', { name: 'Insert section' }).click();
  await dlg.waitFor({ state: 'detached' });
  await saveForm(owner);
  let text = await stored();
  check('stored with the named account', text.includes(`<!-- private @${names.friend} -->\nSHAREDTEXT for a friend\n<!-- /private -->`), text);
  check('placed after the caret paragraph', text.indexOf('First') < text.indexOf('SHARED') && text.indexOf('SHARED') < text.indexOf('MOVEME'), text);
  check('owner sees who it is shared with', (await owner.locator('.private-band-label').textContent()).includes('@' + names.friend));
  await shot(owner, 'ps-owner');
  check('named account sees it', await sees(friend, 'SHAREDTEXT'));
  check('named account sees the label', /shared with you/.test(await friend.locator('.private-band-label').textContent()));
  await shot(friend, 'ps-friend');
  check('another account does not', !(await sees(other, 'SHAREDTEXT')));
  check('signed-out reader does not', !(await sees(anon, 'SHAREDTEXT')) && !(await anon.content()).includes('private-band"'));
  await shot(anon, 'ps-anon');

  // 2. Visual editing keeps the section intact
  await owner.goto(`${url}/edit?mode=visual`);
  await owner.waitForSelector('#milkdown-editor .ProseMirror p, .editor-surface[data-mode="markdown"]');
  await owner.waitForTimeout(500);
  if (await owner.locator('#editor-surface').getAttribute('data-mode') === 'visual') {
    await owner.locator('#milkdown-editor .ProseMirror p', { hasText: 'Last paragraph' }).click();
    await owner.keyboard.type('EDITED ');
    await saveForm(owner);
    text = await stored();
    check('Visual edit keeps the section', text.includes('EDITED') && text.includes(`<!-- private @${names.friend} -->`) && text.includes('<!-- /private -->'), text);
    check('still hidden after a Visual edit', !(await sees(anon, 'SHAREDTEXT')) && await sees(friend, 'SHAREDTEXT'));
  }

  // 3. Markdown: move selected text into an owner-only section
  await owner.goto(`${url}/edit?mode=markdown`);
  await owner.evaluate(() => { const t = document.getElementById('editor-textarea'); const i = t.value.indexOf('MOVEME line.'); t.focus(); t.setSelectionRange(i, i + 12); });
  await owner.click('#private-section-btn');
  check('selection is prefilled', (await dlg.locator('textarea').inputValue()) === 'MOVEME line.');
  await dlg.getByRole('button', { name: 'Insert section' }).click();
  await dlg.waitFor({ state: 'detached' });
  await saveForm(owner);
  text = await stored();
  check('selection moved, not copied', text.split('MOVEME').length === 2 && /<!-- private -->\nMOVEME line\.\n<!-- \/private -->/.test(text), text);
  check('owner-only text hidden from the named account', !(await sees(friend, 'MOVEME')) && await sees(friend, 'SHAREDTEXT'));

  // 4. change who sees an existing section
  await owner.goto(`${url}/edit?mode=markdown`);
  await owner.click('#private-section-btn');
  await dlg.locator('select').selectOption({ label: 'SHAREDTEXT for a friend' });
  check('existing people are loaded', (await dlg.locator('.private-section-people').textContent()).includes('@' + names.friend));
  await dlg.getByLabel('Only me').check();
  await dlg.getByRole('button', { name: 'Update section' }).click();
  await dlg.waitFor({ state: 'detached' });
  await saveForm(owner);
  check('removing the person revokes access', !(await sees(friend, 'SHAREDTEXT')) && await sees(owner, 'SHAREDTEXT'));

  // 5. the passphrase option opens the encrypted editor; others keep their button
  await owner.goto(`${url}/edit?mode=markdown`);
  await owner.click('#private-section-btn');
  await dlg.getByLabel('Anyone with a passphrase (encrypted)').check();
  await dlg.getByRole('button', { name: 'Continue' }).click();
  await owner.frameLocator('dialog .encrypted-section-frame').getByRole('button', { name: 'Encrypt and insert' }).waitFor();
  check('passphrase option opens the encrypted editor', true);

  // 5b. awkward pages: the dialog must never publish part of a section
  const setPage = async (body) => { await api('PUT', `/api/v1/wikis/${O}/guide/pages/Plan.md`, { content: '---\ntitle: Plan\nvisibility: public\n---\n' + body }, keys.owner); await owner.goto(`${url}/edit?mode=markdown`); };
  const select = (from, to) => owner.evaluate(([a, b]) => { const t = document.getElementById('editor-textarea'); t.focus(); t.setSelectionRange(t.value.indexOf(a), t.value.indexOf(b) + b.length); }, [from, to]);
  const band = '<!-- private -->\nExample:\n\n    <!-- /private -->\n\nDEEPSECRET\n<!-- /private -->';
  await setPage(`intro\n\n${band}\n\noutro\n`);
  await select('intro', 'intro');
  await owner.click('#private-section-btn');
  await dlg.locator('textarea').fill('NEWSECRET');
  await dlg.getByRole('button', { name: 'Insert section' }).click();
  await dlg.waitFor({ state: 'detached' });
  await saveForm(owner);
  text = await stored();
  check('a marker inside code does not end the section', text.includes(band) && text.includes('<!-- private -->\nNEWSECRET\n<!-- /private -->') && !(await sees(anon, 'SECRET')), text);
  await setPage('intro\n\n<!-- private -->\nONESECRET\nTWOSECRET\n<!-- /private -->\n\noutro\n');
  await select('<!-- private -->', 'ONESECRET');
  await owner.click('#private-section-btn');
  await dlg.locator('select').selectOption('-1');
  check('a selection that cuts a section is not moved', (await dlg.locator('textarea').inputValue()) === '');
  await dlg.locator('textarea').fill('THREESECRET');
  await dlg.getByRole('button', { name: 'Insert section' }).click();
  await dlg.waitFor({ state: 'detached' });
  await saveForm(owner);
  check('the cut section stays whole', (await stored()).includes('<!-- private -->\nONESECRET\nTWOSECRET\n<!-- /private -->') && !(await sees(anon, 'SECRET')));
  await setPage('intro\n\n```\nopen fence\n');
  await select('open fence', 'open fence');
  await owner.click('#private-section-btn');
  await dlg.locator('textarea').fill('FENCESECRET');
  await dlg.getByRole('button', { name: 'Insert section' }).click();
  check('a section that would land in code is refused', /nothing was inserted/.test(await dlg.locator('.msg', { hasText: 'nothing' }).textContent()));
  await setPage(`intro\n\n<!-- private @${names.other} -->\nplanted\n\n<!-- private -->\nmine\n<!-- /private -->\n`);
  await owner.click('#private-section-btn');
  check('nested markers block the dialog', await dlg.getByRole('button', { name: /section$/ }).isDisabled() && /not closed/.test(await dlg.locator('.msg').textContent()));

  // 6. phone width, light theme
  const phone = await newPage(keys.owner, { viewport: { width: 375, height: 740 }, colorScheme: 'light' });
  await phone.goto(`${url}/edit?mode=markdown`);
  await phone.click('#private-section-btn');
  await phone.locator('dialog').getByLabel('Me and people I choose').check();
  const box = await phone.locator('dialog').boundingBox();
  check('dialog fits a phone', box.x >= 0 && box.x + box.width <= 375 && await phone.evaluate(() => { const d = document.querySelector('dialog'); return d.scrollWidth <= d.clientWidth; }), JSON.stringify(box));
  await shot(phone, 'ps-phone');
  check('no page errors', !errors.length, errors.join('; '));
} catch (e) {
  check('completed', false, e.stack);
} finally {
  await browser.close();
}
console.log(failed ? `${failed} FAILED` : 'ALL PASSED');
process.exit(failed ? 1 : 0);
