'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const { createServer } = require('../server');

const sha256 = value => crypto.createHash('sha256').update(value).digest('hex');

async function startServer(articleService, options = {}) {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'daily-seven-server-'));
  const authFile = path.join(temp, 'auth.json');
  await fs.writeFile(authFile, JSON.stringify({ sessionSecret: 'test-session-secret-with-enough-length', users: { Charlie: sha256('pass'), Daisy: sha256('other') } }));
  const server = createServer({ dataDir: temp, authFile, newsArticleService: articleService, ...options });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  return { base: `http://127.0.0.1:${server.address().port}`, temp, close: () => new Promise(resolve => server.close(resolve)) };
}

async function login(base) {
  const response = await fetch(`${base}/api/login`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ person: 'Charlie', passcode: 'pass' }) });
  return response.headers.get('set-cookie').split(';')[0];
}

async function waitForRefreshState(base, cookie, expected) {
  let status;
  for (let attempt = 0; attempt < 100; attempt += 1) {
    status = await fetch(`${base}/api/news/refresh/status`, { headers: { cookie } }).then(response => response.json());
    if (status.state === expected) return status;
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  assert.fail(`refresh remained ${status?.state || 'unknown'} instead of ${expected}`);
}

test('news landing has a public summary while private assets and article API require a session', async () => {
  const app = await startServer({ extract: async () => { throw new Error('must not run'); } });
  try {
    const publicSummary = await fetch(`${app.base}/news/`, { redirect: 'manual' });
    assert.equal(publicSummary.status, 200);
    assert.match(await publicSummary.text(), /Public summary/);

    for (const page of ['/news/index.html', '/news/assets/news.js', '/news/assets/news.css', '/news/assets/editorial.css', '/news/data/news.json']) {
      const response = await fetch(`${app.base}${page}`, { redirect: 'manual' });
      assert.equal(response.status, 302, page);
      assert.equal(response.headers.get('location'), `/login?next=${encodeURIComponent(page)}`);
    }
    const nested = '/news/archive/today?edition=uk&view=compact';
    const nestedResponse = await fetch(`${app.base}${nested}`, { redirect: 'manual' });
    assert.equal(nestedResponse.status, 302);
    assert.equal(nestedResponse.headers.get('location'), `/login?next=${encodeURIComponent(nested)}`);

    const api = await fetch(`${app.base}/api/news/article`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ url: 'https://www.bbc.com/story' }) });
    assert.equal(api.status, 401);
    assert.equal(api.headers.get('location'), null);
    assert.deepEqual(await api.json(), { error: 'login required' });
    for (const [route, options] of [
      ['/api/news/edition', {}],
      ['/api/news/refresh/status', {}],
      ['/api/news/refresh', { method: 'POST', headers: { 'x-daily-seven-action': 'refresh' } }]
    ]) {
      const protectedResponse = await fetch(`${app.base}${route}`, options);
      assert.equal(protectedResponse.status, 401, route);
      assert.deepEqual(await protectedResponse.json(), { error: 'login required' });
    }
    const preflight = await fetch(`${app.base}/api/news/article`, { method: 'OPTIONS' });
    assert.equal(preflight.status, 401);
    assert.equal(preflight.headers.get('location'), null);

    const publicAssets = [
      ['/news/manifest.webmanifest', 'application/manifest+json'],
      ['/news/daily-seven-icon.svg', 'image/svg+xml'],
      ['/news/daily-seven-apple-touch-icon.png', 'image/png'],
      ['/news/daily-seven-icon-192.png', 'image/png'],
      ['/news/daily-seven-icon-512.png', 'image/png']
    ];
    for (const [assetPath, contentType] of publicAssets) {
      const response = await fetch(`${app.base}${assetPath}`, { redirect: 'manual' });
      assert.equal(response.status, 200, `${assetPath} is available before authentication`);
      assert.match(response.headers.get('content-type'), new RegExp(`^${contentType.replace('+', '\\+')}`));
    }
  } finally { await app.close(); }
});

test('authenticated news shell, assets and article endpoint work without exposing cache files', async () => {
  let receivedUrl;
  const articleService = { extract: async url => { receivedUrl = url; return { ok: true, cache: 'miss', article: { title: 'Extracted', byline: 'Fixture Writer', siteName: 'BBC', excerpt: 'Excerpt', paragraphs: ['First full paragraph.', 'Second full paragraph.'] } }; } };
  const app = await startServer(articleService);
  try {
    const cookie = await login(app.base);
    for (const asset of ['/news/', '/news/assets/news.js', '/news/assets/news.css', '/news/assets/editorial.css']) {
      const response = await fetch(`${app.base}${asset}`, { headers: { cookie } });
      assert.equal(response.status, 200, asset);
    }
    const shell = await fetch(`${app.base}/news/`, { headers: { cookie } }).then(result => result.text());
    assert.match(shell, /data-filter="Editorial"/);
    assert.match(shell, /assets\/editorial\.css/);

    const dataResponse = await fetch(`${app.base}/news/data/news.json`, { headers: { cookie } });
    assert.equal(dataResponse.status, 403, 'private server does not expose repository data directories');
    const response = await fetch(`${app.base}/api/news/article`, { method: 'POST', headers: { cookie, 'content-type': 'application/json' }, body: JSON.stringify({ url: 'https://www.bbc.com/story' }) });
    assert.equal(response.status, 200);
    assert.equal(receivedUrl, 'https://www.bbc.com/story');
    assert.equal((await response.json()).article.paragraphs.length, 2);

    const cacheFile = await fetch(`${app.base}/data/news-cache/anything.json`, { headers: { cookie } });
    assert.equal(cacheFile.status, 403);
  } finally { await app.close(); }
});

test('article extraction errors return structured fallback without target URL', async () => {
  const error = Object.assign(new Error('The article did not contain enough readable text'), { code: 'extraction_too_short', status: 422 });
  const app = await startServer({ extract: async () => { throw error; } });
  try {
    const cookie = await login(app.base);
    const target = 'https://www.bbc.com/private-url-must-not-be-echoed';
    const response = await fetch(`${app.base}/api/news/article`, { method: 'POST', headers: { cookie, 'content-type': 'application/json' }, body: JSON.stringify({ url: target }) });
    assert.equal(response.status, 422);
    const text = await response.text();
    assert.doesNotMatch(text, /private-url-must-not-be-echoed/);
    assert.deepEqual(JSON.parse(text), { ok: false, fallback: true, code: 'extraction_too_short', error: 'Full article unavailable; showing the feed summary.' });
  } finally { await app.close(); }
});

function freshEdition(suffix = 'one', generatedAt = '2026-12-03T03:00:00Z') {
  const categories = ['Politics', 'Tech', 'Economics', 'Politics', 'Tech', 'Economics', 'Politics'];
  const stories = categories.map((category, index) => ({
    id: `${suffix}-${index}`, title: `Story ${suffix} ${index}`, summary: 'A substantial feed summary.',
    url: `https://publisher.test/${suffix}/${index}`, published: generatedAt, category, region: 'World',
    source: `Publisher ${index}`, publisher: `Publisher ${index}`, labels: [category],
    imageUrl: `https://images.test/${suffix}/${index}.jpg`, imageWidth: 1200, imageHeight: 675,
    wordCount: 200, readingMinutes: 1
  }));
  const topStoryIds = stories.map(story => story.id);
  stories.push({ id: `${suffix}-sport`, title: 'Sports story', summary: 'Sports summary',
    url: 'https://publisher.test/sport', published: generatedAt, category: 'Sports', region: 'UK',
    source: 'Sports publisher', labels: ['Sports'], wordCount: 200, readingMinutes: 1 });
  stories.push({ id: `${suffix}-editorial`, title: 'Editorial story', summary: 'Editorial summary',
    url: 'https://publisher.test/editorial', published: generatedAt, category: 'Editorial', region: 'World',
    source: 'Editorial publisher', labels: ['Editorial'], wordCount: 900, readingMinutes: 5, body: 'Long read' });
  return { schemaVersion: 2, generatedAt, topStoryIds,
    sectionStoryIds: { Politics: [], Tech: [], Economics: [], Sports: [`${suffix}-sport`], Editorial: [`${suffix}-editorial`] },
    bbcTopStories: [{ title: 'BBC headline', url: 'https://www.bbc.com/news/articles/test' }], stories };
}

test('authenticated refresh coalesces jobs, guards CSRF and retains the last good edition on failure', async () => {
  let release;
  let runs = 0;
  let markRunnerStarted;
  const runnerStarted = new Promise(resolve => { markRunnerStarted = resolve; });
  const first = freshEdition('first');
  const runner = async () => {
    runs += 1;
    markRunnerStarted();
    if (runs === 1) return new Promise(resolve => { release = () => resolve(first); });
    throw new Error('private detail must not escape');
  };
  const app = await startServer({ extract: async () => ({}) }, {
    newsRefreshRunner: runner,
    newsPublicEdition: freshEdition('public', '2026-12-03T02:00:00Z'),
    newsRefreshCooldownMs: 0
  });
  try {
    const cookie = await login(app.base);
    const headers = { cookie, 'x-daily-seven-action': 'refresh' };
    const rejected = await fetch(`${app.base}/api/news/refresh`, {
      method: 'POST', headers: { ...headers, origin: 'https://evil.test' }
    });
    assert.equal(rejected.status, 403);
    const started = await fetch(`${app.base}/api/news/refresh`, { method: 'POST', headers }).then(response => response.json());
    const coalesced = await fetch(`${app.base}/api/news/refresh`, { method: 'POST', headers }).then(response => response.json());
    assert.equal(started.jobId, coalesced.jobId);
    assert.equal(coalesced.coalesced, true);
    await runnerStarted;
    assert.equal(runs, 1);
    release();
    const status = await waitForRefreshState(app.base, cookie, 'completed');
    assert.equal(status.state, 'completed');
    const edition = await fetch(`${app.base}/api/news/edition`, { headers: { cookie } }).then(response => response.json());
    assert.equal(edition.generatedAt, first.generatedAt);

    await fetch(`${app.base}/api/news/refresh`, { method: 'POST', headers });
    const failed = await waitForRefreshState(app.base, cookie, 'failed');
    assert.equal(failed.state, 'failed');
    assert.doesNotMatch(JSON.stringify(failed), /private detail/);
    const retained = await fetch(`${app.base}/api/news/edition`, { headers: { cookie } }).then(response => response.json());
    assert.equal(retained.generatedAt, first.generatedAt);
  } finally { await app.close(); }
});

test('refresh cooldown is global and returns a bounded retry interval', async () => {
  let now = 1_000_000;
  const app = await startServer({ extract: async () => ({}) }, {
    newsRefreshRunner: async () => freshEdition('manual'),
    newsPublicEdition: freshEdition('public', '2026-12-03T02:00:00Z'),
    newsRefreshCooldownMs: 60_000,
    newsRefreshNow: () => now
  });
  try {
    const cookie = await login(app.base);
    const headers = { cookie, 'x-daily-seven-action': 'refresh' };
    assert.equal((await fetch(`${app.base}/api/news/refresh`, { method: 'POST', headers })).status, 202);
    await waitForRefreshState(app.base, cookie, 'completed');
    const limited = await fetch(`${app.base}/api/news/refresh`, { method: 'POST', headers });
    assert.equal(limited.status, 429);
    assert.equal((await limited.json()).retryAfterSeconds, 60);
    now += 60_000;
    assert.equal((await fetch(`${app.base}/api/news/refresh`, { method: 'POST', headers })).status, 202);
  } finally { await app.close(); }
});
