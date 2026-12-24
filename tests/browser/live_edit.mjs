// Run against an isolated test instance with BASE_URL and PLAYWRIGHT_PATH.
import assert from 'node:assert/strict';
import {join} from 'node:path';
import {execSync} from 'node:child_process';

const base = new URL(process.env.BASE_URL);
assert(['127.0.0.1', 'localhost'].includes(base.hostname));
const path = process.env.PLAYWRIGHT_PATH || join(execSync('npm root -g').toString().trim(), 'playwright');
const {chromium} = await import(join(path, 'index.mjs'));
const browser = await chromium.launch({chromiumSandbox: true});
try {
  const a = await browser.newPage(), b = await browser.newPage();
  const errors = [];
  for (const tab of [a,b]) tab.on('pageerror', e => errors.push(e.message));
  const user = 'live' + Date.now().toString(36);
  async function create(path, data, key) {
    const response = await fetch(new URL('/api/v1/' + path, base), {
      method:'POST', headers:{'Content-Type':'application/json', ...(key ? {Authorization:'Bearer '+key} : {})},
      body:JSON.stringify(data),
    });
    assert.equal(response.status, 201);
    return response.json();
  }
  const {api_key} = await create('accounts', {username:user});
  await create('wikis', {slug:'demo', title:'Demo'}, api_key);
  await create('wikis/'+user+'/demo/pages', {
    path:'notes.md', visibility:'public-edit',
    content:'---\nvisibility: public-edit\n---\nabcdefgh\n\n[[Ref]] $x$ 🐈\n',
  }, api_key);
  const url = new URL('/@'+user+'/demo/notes/edit?mode=live', base).href;
  await Promise.all([a,b].map(async tab => {
    await tab.goto(url);
    await tab.waitForSelector('#live-body:read-write');
    await tab.locator('#live-body').focus();
  }));
  await a.waitForSelector('#live-layer i', {state:'attached'});
  await b.context().setOffline(true);
  async function replace(tab, start, end, text) {
    await tab.locator('#live-body').evaluate((el,[i,j]) => el.setSelectionRange(i,j), [start,end]);
    await tab.keyboard.insertText(text);
  }
  await replace(b, 3, 6, 'RIGHT');
  await replace(a, 1, 5, 'LEFT');
  await a.waitForFunction(() => document.querySelector('output#live-status').textContent === 'Draft saved on server');
  await b.context().setOffline(false);
  for (const tab of [a,b]) {
    await tab.waitForFunction(() => {
      const text = document.querySelector('#live-body').value;
      return text.includes('LEFT') && text.includes('RIGHT') &&
        document.querySelector('#live-status').textContent === 'Draft saved on server';
    });
  }
  const saved = await a.locator('#live-body').inputValue();
  assert.equal(saved, await b.locator('#live-body').inputValue());
  assert(saved.includes('[[Ref]] $x$ 🐈'));
  await a.reload();
  await a.waitForSelector('#live-body:read-write');
  assert.equal(await a.locator('#live-body').inputValue(), saved);
  await a.locator('#live-checkpoint').click();
  for (const tab of [a,b]) {
    await tab.waitForFunction(() => document.querySelector('output#live-status').textContent === 'Saved to Git');
  }
  assert.equal(await b.locator('#live-body').inputValue(), saved);
  if (process.env.SCREENSHOT) await a.screenshot({path:process.env.SCREENSHOT});
  assert.deepEqual(errors, []);
  console.log('Live editing, presence, offline overlap and reload passed');
} finally {
  await browser.close();
}
