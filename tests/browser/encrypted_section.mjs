// Browser regression for encrypted sections (wikihub-vha).
//
//   BASE_URL=http://127.0.0.1:PORT node tests/browser/encrypted_section.mjs [--out DIR]
//
// Drives a REAL running WikiHub: write a section in the editor, save, unlock as
// an anonymous reader, edit it, and decrypt it independently in Node from the
// documented format. Every request the browser makes is searched for the
// plaintext and passphrases. Needs Playwright (PLAYWRIGHT_PATH or global).

import { existsSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { execSync } from 'node:child_process';
import { pbkdf2Sync, createDecipheriv } from 'node:crypto';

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

const SECRET = 'ZEBRAPLAINTEXT', PASS = 'correct horse battery', PASS2 = 'a different long passphrase';
const user = 'enc' + Math.random().toString(36).slice(2, 8);
const acct = await api('POST', '/api/v1/accounts', { username: user, password: 'encryptpass12345' });
if (acct.status !== 201) { console.error('seed account failed', acct); process.exit(1); }
const KEY = acct.data.api_key;
await api('POST', '/api/v1/wikis', { slug: 'guide', title: 'Guide' }, KEY);
const seed = await api('POST', `/api/v1/wikis/${user}/guide/pages`, { path: 'Plan.md', visibility: 'public', content: '---\ntitle: Plan\nvisibility: public\n---\n\n# Plan\n\nFirst paragraph.\n\nLast paragraph.\n' }, KEY);
if (seed.status !== 201) { console.error('seed page failed', seed); process.exit(1); }
const stored = async () => (await api('GET', `/api/v1/wikis/${user}/guide/pages/Plan.md`, null, KEY)).data.content;
const W = `${BASE}/@${user}/guide`;

const browser = await chromium.launch({ headless: true, channel: process.env.PW_CHANNEL || undefined });
const sent = [], consoleText = [], errors = [];
async function newPage(opts) {
  const ctx = await browser.newContext({ viewport: { width: 1200, height: 850 }, ...opts });
  ctx.on('request', (r) => sent.push(r.url() + '\n' + JSON.stringify(r.headers()) + '\n' + (r.postData() || '')));
  const p = await ctx.newPage();
  p.on('console', (m) => consoleText.push(m.text()));
  p.on('pageerror', (e) => errors.push(e.message));
  p.on('dialog', (d) => d.accept().catch(() => {}));
  return p;
}
const shot = async (p, name) => { if (OUT) await p.screenshot({ path: join(OUT, name + '.png') }); };
const fence = (md) => { const m = md.match(/```wikihub-encrypted\n(\{.*\})\n```/); return m && JSON.parse(m[1]); };
function nodeDecrypt(b, pass) {
  const key = pbkdf2Sync(pass.normalize('NFKC'), Buffer.from(b.salt, 'base64url'), b.iter, 32, 'sha256');
  const ct = Buffer.from(b.ct, 'base64url');
  const d = createDecipheriv('aes-256-gcm', key, Buffer.from(b.iv, 'base64url'));
  d.setAAD(Buffer.from(`wikihub-encrypted:v1:PBKDF2-SHA256:${b.iter}:A256GCM`));
  d.setAuthTag(ct.subarray(-16));
  return Buffer.concat([d.update(ct.subarray(0, -16)), d.final()]).toString();
}
const openCompose = async (p) => { // the owner reaches it through "Private section"
  await p.click('#private-section-btn');
  await p.getByLabel('Anyone with a passphrase (encrypted)').check();
  await p.getByRole('button', { name: 'Continue' }).click();
};
const saveForm = async (p) => {
  await p.click('.btn-save');
  await p.waitForURL((u) => !u.pathname.endsWith('/edit'), { timeout: 15000 });
};

try {
  const page = await newPage();
  await page.goto(`${BASE}/auth/login?api_key=${KEY}&next=/`);
  const dlg = page.frameLocator('dialog .encrypted-section-frame');

  // 1. create from Visual, caret in the first paragraph
  await page.goto(`${W}/Plan/edit?mode=visual`);
  await page.click('#milkdown-editor .ProseMirror p');
  await openCompose(page);
  const text = `# Numbers\n\n- ${SECRET} **bold**\n- see https://example.com/a\n\n<img src=x onerror=alert(1)>`;
  await dlg.locator('#c-text').fill(text);
  await dlg.locator('#c-hint').fill('Budget');
  await dlg.locator('#c-pass').fill('short');
  await dlg.locator('#c-again').fill('short');
  await dlg.locator('#c-save').click();
  check('short passphrase refused', (await dlg.locator('#c-msg').textContent()).includes('at least 12'));
  await dlg.locator('#c-pass').fill(PASS);
  await dlg.locator('#c-again').fill(PASS + 'x');
  await dlg.locator('#c-save').click();
  check('mismatched passphrases refused', (await dlg.locator('#c-msg').textContent()).includes('do not match'));
  await dlg.locator('#c-again').fill(PASS);
  await page.waitForTimeout(200);
  await shot(page, 'editor-dialog');
  await dlg.locator('#c-save').click();
  await page.waitForSelector('dialog.encrypted-section-dialog', { state: 'detached', timeout: 20000 });
  await page.waitForTimeout(500);
  const md = await page.$eval('#editor-textarea', (el) => el.value);
  check('caret marker removed', !md.includes('caret-'));
  check('block goes in at the Visual caret', md.indexOf('First paragraph.') < md.indexOf('```wikihub-encrypted') && md.indexOf('```wikihub-encrypted') < md.indexOf('Last paragraph.'), md);
  check('page text reads ciphertext only', !(await page.content()).includes(SECRET) && !md.includes(SECRET));

  // 2. server preview stays locked
  await page.click('.editor-tab[data-mode="preview"]');
  await page.waitForSelector('#preview-article .encrypted-section-frame');
  await page.click('.editor-tab[data-mode="visual"]');
  await page.waitForTimeout(500);
  await saveForm(page);
  const first = await stored(), b1 = fence(first);
  check('saved page holds a valid block and no plaintext', b1 && !first.includes(SECRET) && b1.hint === 'Budget', first);
  check('Node decrypts it from the documented format', b1 && nodeDecrypt(b1, PASS) === text);

  // 3. anonymous reader
  const anon = await newPage();
  await anon.goto(`${W}/Plan`);
  const box = anon.frameLocator('.article .encrypted-section-frame');
  await box.locator('#r-pass').waitFor();
  await anon.waitForTimeout(300);
  await shot(anon, 'reader-locked');
  await box.locator('#r-pass').fill('not the passphrase');
  await box.locator('#r-open').click();
  await box.locator('#r-msg', { hasText: 'does not open' }).waitFor({ timeout: 15000 });
  check('wrong passphrase refused', !(await box.locator('#text').textContent()).includes(SECRET));
  await box.locator('#r-pass').fill(PASS);
  await box.locator('#r-pass').press('Enter');
  await box.locator('#text li').first().waitFor({ timeout: 15000 });
  check('right passphrase shows the text', (await box.locator('#text').innerText()).includes(SECRET));
  check('decrypted HTML stays inert text', (await box.locator('#text img').count()) === 0 && (await box.locator('#text').innerText()).includes('<img src=x'));
  await anon.waitForTimeout(300);
  await shot(anon, 'reader-unlocked');
  const frameEl = await anon.$('.article .encrypted-section-frame');
  const inner = await (await frameEl.contentFrame()).evaluate(() => document.getElementById('box').getBoundingClientRect().height);
  check('frame grows to fit', Math.abs((await frameEl.boundingBox()).height - inner) <= 2);
  check('other page scripts cannot read the frame', await anon.evaluate(() => {
    const f = document.querySelector('.encrypted-section-frame');
    try { return f.contentDocument === null && !f.contentWindow.document; } catch { return true; }
  }));
  const blocked = await (await frameEl.contentFrame()).evaluate((u) => fetch(u).then(() => false, () => true), BASE + '/llms.txt?probe');
  check('frame has no network access', blocked);
  await box.locator('#r-lock').click();
  check('Lock clears the text', (await box.locator('#text').textContent()) === '');

  // 4. edit the section and change its passphrase, from Markdown
  await page.goto(`${W}/Plan/edit?mode=markdown`);
  await page.$eval('#editor-textarea', (el) => { const i = el.value.indexOf('"ct"'); el.focus(); el.setSelectionRange(i, i); });
  await openCompose(page);
  await dlg.locator('#c-old').fill(PASS);
  await dlg.locator('#c-open').click();
  await dlg.locator('#c-text').waitFor({ timeout: 15000 });
  check('caret in a block opens that block', (await dlg.locator('#c-text').inputValue()) === text);
  await dlg.locator('#c-text').fill(text + '\nEDITED ünïcode 🔒');
  await dlg.locator('#c-pass').fill(PASS2);
  await dlg.locator('#c-again').fill(PASS2);
  await dlg.locator('#c-save').click();
  await page.waitForSelector('dialog.encrypted-section-dialog', { state: 'detached', timeout: 20000 });
  await saveForm(page);
  const second = await stored(), b2 = fence(second);
  check('edit replaces the one block', second.match(/```wikihub-encrypted/g).length === 1 && b2.ct !== b1.ct && b2.salt !== b1.salt && b2.iv !== b1.iv);
  check('new passphrase opens the edit', nodeDecrypt(b2, PASS2) === text + '\nEDITED ünïcode 🔒');
  let old = false; try { nodeDecrypt(b2, PASS); old = true; } catch {}
  check('old passphrase no longer opens it', !old);
  check('surrounding text unchanged', second.replace(/```wikihub-encrypted[\s\S]*?```/, '') === first.replace(/```wikihub-encrypted[\s\S]*?```/, ''));

  // 5. phone, light theme
  const phone = await newPage({ viewport: { width: 375, height: 740 }, colorScheme: 'light' });
  await phone.goto(`${W}/Plan`);
  await phone.frameLocator('.article .encrypted-section-frame').locator('#r-pass').waitFor();
  await phone.waitForTimeout(300);
  await shot(phone, 'phone-light');
  check('no sideways scroll on a phone', await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth));

  // 6. leaks
  const needles = [SECRET, PASS, PASS2, encodeURIComponent(PASS), encodeURIComponent(PASS2), Buffer.from(SECRET).toString('base64').slice(0, 16)];
  const leak = [...sent, ...consoleText].filter((t) => needles.some((n) => t.includes(n)));
  check(`no plaintext or passphrase in ${sent.length} requests or the console`, sent.length > 20 && leak.length === 0, leak[0]);
  check('no script errors', errors.length === 0, errors.join(' | '));
} catch (e) {
  check('run completed', false, e.stack);
} finally {
  await browser.close();
}
console.log(failed ? `\n${failed} failed` : '\nall passed');
process.exit(failed ? 1 : 0);
