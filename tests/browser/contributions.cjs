// Run only against a disposable local WikiHub. See README.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function run() {
  const base = new URL(process.env.BASE_URL);
  assert(['127.0.0.1', 'localhost'].includes(base.hostname));
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({
      viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true
    });
    page.setDefaultTimeout(10000);
    const owner = 'circle' + Date.now();
    const account = await page.request.post(base.origin + '/api/v1/accounts', {
      data: { username: owner }
    });
    assert.equal(account.status(), 201);
    const created = await page.request.post(base.origin + '/api/v1/wikis/' + owner + '/' + owner + '/pages', {
      headers: { Authorization: 'Bearer ' + (await account.json()).api_key },
      data: {
        path: 'circle.md', visibility: 'unlisted-edit',
        content: '---\nvisibility: unlisted-edit\ncontributions: asks\n---\n\n# Community asks\n\nOriginal text.'
      }
    });
    assert.equal(created.status(), 201);
    const url = base.origin + '/@' + owner + '/' + owner + '/circle';
    const posts = [];
    page.on('request', req => {
      if (req.method() === 'POST' && req.url().includes('/-/contribute/')) posts.push(req);
    });
    await page.goto(url + '#contribute?name=Sam&items=One%0ATwo', {waitUntil: 'domcontentloaded'});
    assert.equal(await page.inputValue('#contrib-items'), 'One\nTwo');
    assert.equal(page.url(), url + '#contribute');
    await page.click('#contribute [data-cancel]');
    assert.equal(page.url(), url);
    await page.click('[data-match] summary');
    await page.waitForURL(url + '#contribute-match');
    await page.goBack();
    await page.click('[data-add]');
    assert.equal(page.url(), url + '#contribute');
    await page.fill('#contrib-name', 'Sam');
    await page.fill('#contrib-items', 'Keep this draft');
    await page.getByRole('button', {name: 'Draft with ChatGPT'}).click();
    assert.equal(page.url(), url + '#contribute-guide');
    assert(await page.locator('[data-guide]').isVisible());
    await page.getByRole('button', {name: 'Hide ChatGPT prompt'}).click();
    assert.equal(page.url(), url + '#contribute');
    assert.equal(await page.inputValue('#contrib-name'), 'Sam');
    assert.equal(await page.inputValue('#contrib-items'), 'Keep this draft');
    await page.goBack();
    await page.waitForSelector('[data-add]');
    assert.equal(page.url(), url);
    await page.goForward();
    await page.click('[data-return]');
    await page.waitForURL(url);
    await page.click('[data-help]');
    assert.equal(page.url(), url + '#contribute-guide');
    assert((await page.locator('[data-return]').boundingBox()).y < 200);
    assert.match(await page.inputValue('[data-guide] textarea'), /50 specific/);
    await page.fill('#contrib-name', 'Lee');
    await page.fill('#contrib-items', Array.from({length: 50}, (_, i) =>
      (i + 1) + '. Introduce me to community ' + (i + 1)).join('\n'));
    await page.click('#contribute form button.submit');
    assert.equal(await page.locator('#contribute li').count(), 50);
    assert.equal(page.url(), url + '#contribute-review');
    await page.click('[data-return]');
    await page.waitForSelector('[data-add]');
    await page.goForward();
    await page.click('[data-back]');
    await page.click('#contribute form button.submit');
    assert.equal(posts.length, 0);
    await page.click('[data-post]');
    await page.waitForSelector('[data-done]');
    assert.equal(posts.length, 1);
    await page.reload({ waitUntil: 'domcontentloaded' });
    const article = await page.locator('article').innerText();
    assert.match(article, /Original text\.[\s\S]*Lee’s asks[\s\S]*community 50/);
    assert.equal((article.match(/Introduce me/g) || []).length, 50);
    console.log('PASS mobile contributions');
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
