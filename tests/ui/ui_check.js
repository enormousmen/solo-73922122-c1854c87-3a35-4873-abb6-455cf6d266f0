/**
 * Browser-level check of the investigation page, driven through jsdom.
 *
 * Requires jsdom (network install once):
 *   mkdir -p /tmp/uitest && cd /tmp/uitest && npm install jsdom@26
 *   JSDOM_PATH=/tmp/uitest/node_modules/jsdom \
 *   BASE=http://127.0.0.1:8000/ node tests/ui/ui_check.js
 *
 * The page is loaded from the running server, its real scripts run, and the
 * run asserts on what a user would see: badges, warnings, result tables.
 *
 * Needs a *fresh* instance (empty CONFIG_ROOT): it asserts the initial
 * generation is 1 and walks the full sequence from there.
 */
const path = require('path');

const jsdomPath = process.env.JSDOM_PATH || '/tmp/jsd/package';
const { JSDOM, VirtualConsole } = require(jsdomPath);

const BASE = process.env.BASE || 'http://127.0.0.1:8012/';

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function waitFor(fn, label, timeout = 5000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    try { const v = fn(); if (v) return v; } catch (_) {}
    await sleep(50);
  }
  throw new Error('timeout waiting for ' + label);
}

(async () => {
  const vc = new VirtualConsole();
  vc.on('jsdomError', e => console.error('JSDOM ERROR:', e.message));
  vc.on('error', (...a) => console.error('PAGE ERROR:', ...a));
  const dom = await JSDOM.fromURL(BASE, {
    runScripts: 'dangerously',
    resources: 'usable',
    pretendToBeVisual: true,
    virtualConsole: vc,
    beforeParse(window) {
      window.fetch = (input, init) => fetch(new URL(input, window.location.href), init);
    },
  });
  const { window } = dom;
  const doc = window.document;
  const $ = id => doc.getElementById(id);
  const results = [];
  const check = (name, cond, extra = '') => {
    results.push({ name, ok: !!cond, extra });
    console.log(`${cond ? 'PASS' : 'FAIL'} ${name}${extra ? ' :: ' + extra : ''}`);
  };

  await waitFor(() => window.__configmapPage, 'page script');
  await waitFor(() => $('vol-gen').textContent !== '—', 'initial state');
  check('initial volume generation shown', $('vol-gen').textContent === '第 1 代', $('vol-gen').textContent);
  check('initial pinned generation shown', $('pin-gen').textContent === '第 1 代', $('pin-gen').textContent);

  // 1. begin read -> paused
  $('read-begin').click();
  await waitFor(() => $('dir-status').textContent === '已暂停', 'paused badge');
  check('pause badge set', $('dir-status').textContent === '已暂停');
  check('pause hint shows generation', $('pause-gen').textContent === '1', $('pause-gen').textContent);
  check('continue enabled', $('read-continue').disabled === false);
  check('pause block visible', !$('dir-pause').classList.contains('hidden'));

  // 2. publish while paused
  $('publish').click();
  await waitFor(() => $('publish-result').textContent.includes('第 2 代'), 'publish result');
  check('publish reported gen 2', $('publish-result').textContent.includes('第 2 代'), $('publish-result').textContent);
  await waitFor(() => $('vol-gen').textContent === '第 2 代', 'volume gen refresh');
  check('volume gen refreshed to 2', $('vol-gen').textContent === '第 2 代');
  check('pin stale warning visible', !$('pin-stale').classList.contains('hidden'), $('pin-stale').textContent);

  // 3. continue -> 409 mixed generation, retry message
  $('read-continue').click();
  await waitFor(() => $('dir-status').textContent === '被迫重试', 'retry badge');
  check('mixed read rejected', $('dir-status').textContent === '被迫重试');
  check('retry message mentions generation', $('dir-message').textContent.includes('第 1 代') && $('dir-message').textContent.includes('第 2 代'), $('dir-message').textContent);
  check('read result hidden on failure', $('dir-result').classList.contains('hidden'));
  check('begin re-enabled after failure', $('read-begin').disabled === false);

  // 4. clean read now
  $('read-begin').click();
  await waitFor(() => $('dir-status').textContent === '已暂停', 'paused again');
  $('read-continue').click();
  await waitFor(() => $('dir-status').textContent === '同代读取成功', 'same-gen success');
  check('clean read succeeds', $('dir-status').textContent === '同代读取成功');
  check('result table visible', !$('dir-result').classList.contains('hidden'));
  const rows = Array.from($('dir-result-body').querySelectorAll('tr')).map(tr => tr.textContent);
  check('result has both tables', rows.length === 2, JSON.stringify(rows));
  check('result gen chip shows gen 2', $('dir-result-gen').textContent.includes('第 2 代'), $('dir-result-gen').textContent);

  // 5. subPath read -> stale
  $('subpath-read').click();
  await waitFor(() => $('subpath-result').textContent.includes('落后'), 'stale subpath');
  check('subpath stale reported', $('subpath-result').textContent.includes('落后'), $('subpath-result').textContent);
  check('subpath warning visible', !$('subpath-warning').classList.contains('hidden'));
  check('subpath table shows pinned gen 1', $('subpath-body').textContent.includes('第 1 代'), $('subpath-body').textContent);

  // 6. rebuild -> new file
  $('rebuild').click();
  await waitFor(() => $('subpath-result').textContent.includes('与卷一致'), 'rebuild consistent');
  check('rebuild reads new file', $('subpath-result').textContent.includes('第 2 代') && $('subpath-result').textContent.includes('与卷一致'), $('subpath-result').textContent);
  check('subpath warning cleared', $('subpath-warning').classList.contains('hidden'));
  check('subpath table shows gen 2', $('subpath-body').textContent.includes('第 2 代'), $('subpath-body').textContent);

  // 7. fault injection truncated -> retry message
  $('inject-truncated').click();
  await waitFor(() => $('inject-result').textContent.includes('已注入'), 'inject');
  $('read-begin').click();
  await waitFor(() => $('dir-status').textContent === '已暂停', 'paused with torn');
  $('read-continue').click();
  await waitFor(() => $('dir-status').textContent !== '已暂停', 'torn continue');
  check('torn read says retry', $('dir-message').textContent.includes('重试'), $('dir-message').textContent);
  check('torn read badge is error', $('dir-status').className.includes('err'), $('dir-status').className);
  $('inject-clear').click();
  await waitFor(() => $('inject-result').textContent.includes('已清除'), 'clear');

  // 8. after clear, in-page reset then fresh read works
  $('read-reset').click();
  check('reset restores idle badge', $('dir-status').textContent === '未开始');
  $('read-begin').click();
  await waitFor(() => $('dir-status').textContent === '已暂停', 'paused post-clear');
  $('read-continue').click();
  await waitFor(() => $('dir-status').textContent === '同代读取成功', 'post-clear success');
  check('post-clear read succeeds', $('dir-status').textContent === '同代读取成功');


  // 9. atomic quick read
  $('read-atomic').click();
  await waitFor(() => $('dir-message').textContent.includes('同属第'), 'atomic read message');
  check('atomic read succeeds', $('dir-status').textContent === '同代读取成功');
  check('atomic message mentions generation', $('dir-message').textContent.includes('同属第'), $('dir-message').textContent);

  const failed = results.filter(r => !r.ok);
  console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
  window.close();
  process.exit(failed.length ? 1 : 0);
})().catch(e => { console.error('FATAL', e); process.exit(2); });
