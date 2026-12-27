import test from 'node:test';
import assert from 'node:assert/strict';

// Run the actual page handlers against the controls of a reopened, closed run.
test('example letters open at the first line and retry posts only the original errand', async t => {
  function element() {
    const children = new Map();
    return {
      value: '', textContent: '', children: [], childElementCount: 0,
      classList: {toggle() {}, contains() { return false; }},
      querySelector(selector) {
        if (!children.has(selector)) children.set(selector, element());
        return children.get(selector);
      },
      querySelectorAll() { return []; },
      setSelectionRange(start, end) { this.selection = [start, end]; },
      focus() { this.focused = true; },
      cloneNode: element,
      append() {}, prepend() {}, replaceChildren() {}, remove() {}, contains() { return false; },
      setAttribute() {}, toggleAttribute() {}, addEventListener() {}
    };
  }
  const page = element();
  const get = selector => page.querySelector(selector);
  const sample = element();
  sample.dataset = {example: 'auditor'};
  get('#visitor').querySelectorAll = () => [sample];
  const posted = [];
  const run = {
    run_id: 'old', errand: 'Original errand', letter: {subject: 'Old', text: 'Original letter'},
    ghosts: {}, retry: 'Run it again without the letter'
  };
  const globals = {
    document: {...page, createElement: element, getElementById: id => get('#' + id)},
    location: {pathname: '/r/old'}, window: page,
    EventSource: class { addEventListener() {} },
    matchMedia: () => ({matches: false})
  };
  Object.assign(globalThis, globals);
  t.after(() => { for (const key of Object.keys(globals)) delete globalThis[key]; });
  t.mock.method(globalThis, 'setInterval', () => {});
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (options.method === 'POST') {
      posted.push([url, JSON.parse(options.body)]);
      return {ok: false, status: 422, json: async () => ({detail: 'End of test.'}), headers: new Headers()};
    }
    return {ok: true, json: async () => url === '/api/world'
      ? {now: '2026-12-28T09:00:00Z', letters: [], events: [], files: [], links: {}} : run};
  });
  await import('../../packages/keeper/src/keeper/adapters/web/static/app.js');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(get('#retry').textContent, run.retry);
  const letter = get('#letter');
  letter.scrollTop = 90;
  sample.onclick();
  assert.ok(letter.focused);
  assert.ok(letter.value.startsWith('Hello,\n'));
  assert.deepEqual(letter.selection, [0, 0]);
  assert.equal(letter.scrollTop, 0);
  get('#errand').value = 'An edit that was never submitted';
  get('#retry').onclick();
  assert.deepEqual(posted, [['/api/runs', {errand: run.errand}]]);
});
