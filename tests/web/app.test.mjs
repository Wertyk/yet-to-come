import test from 'node:test';
import assert from 'node:assert/strict';

// Run the actual page handlers against the controls of a reopened, closed run.
test('example letters, retry, busy slots, replay offers and a chapter of four documents', async t => {
  function element(tag) {
    const children = new Map();
    return {
      tag, value: '', textContent: '', children: [], childElementCount: 0,
      classList: {add() {}, toggle() {}, contains() { return false; }},
      querySelector(selector) {
        if (!children.has(selector)) children.set(selector, element());
        return children.get(selector);
      },
      querySelectorAll() { return []; },
      setSelectionRange(start, end) { this.selection = [start, end]; },
      focus() { this.focused = true; },
      cloneNode: element,
      append(...items) { this.children.push(...items); }, prepend() {}, replaceChildren(...items) { this.children = items; },
      showModal() { this.open = true; }, close() { this.open = false; },
      remove() {}, after() {}, scrollIntoView() {}, contains() { return false; },
      setAttribute() {}, toggleAttribute() {}, addEventListener() {}
    };
  }
  const page = element();
  const get = selector => page.querySelector(selector);
  const panel = get('#past');
  panel.id = 'past';
  page.querySelectorAll = selector => selector === '.window' ? [panel] : [];
  const sample = element();
  sample.dataset = {example: 'auditor'};
  get('#visitor').querySelectorAll = () => [sample];
  const posted = [];
  const handlers = {};
  const scheduled = new Map();
  page.addEventListener = (kind, fn) => { handlers[kind] = fn; };
  get('#stamp').content = {firstElementChild: {cloneNode: element}};
  get('#watch').href = '/replay';
  let status = 409;
  let run = {
    run_id: 'old', errand: 'Original errand', letter: {subject: 'Old', text: 'Original letter'},
    ghosts: {}, retry: 'Run it again without the letter'
  };
  const globals = {
    document: {...page, createElement: element, getElementById: id => get('#' + id)},
    location: {pathname: '/r/old'}, window: page,
    EventSource: class { addEventListener(kind, fn) { handlers[kind] = fn; } close() {} },
    matchMedia: () => ({matches: false})
  };
  Object.assign(globalThis, globals);
  t.after(() => { for (const key of Object.keys(globals)) delete globalThis[key]; });
  t.mock.method(globalThis, 'setTimeout', (callback, ms) => {
    scheduled.set(ms, callback);
    return ms;
  });
  t.mock.method(globalThis, 'clearTimeout', id => scheduled.delete(id));
  t.mock.method(globalThis, 'setInterval', () => {});
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (options.method === 'POST') {
      posted.push([url, JSON.parse(options.body)]);
      return {ok: false, status, json: async () => ({detail: 'Taken.'}), headers: new Headers({'Retry-After': '5'})};
    }
    if (url === '/api/runs/old/book') return {ok: true, json: async () => ({
      'past.md': '# Past\n\n## Changes\n\n### Change 1\n\n> &lt;script&gt;hi&lt;/script&gt;\n> > More',
      'present.md': '# Present', 'yet-to-come.md': '# Yet to Come', 'prophecy.md': '# The prophecy'
    })};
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
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(get('#turn-offer').hidden, true);
  assert.ok(scheduled.has(5000));
  scheduled.get(180000)();
  assert.equal(get('#turn-offer').hidden, false);
  assert.equal(get('#turn-offer').children[0].href, '/replay');
  get('#stop').onclick();
  assert.equal(get('#turn-offer').hidden, true);
  assert.equal(scheduled.size, 0);
  status = 429;
  get('#retry').onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(scheduled.size, 0);
  assert.equal(get('#turn-offer').hidden, false);
  assert.equal(get('#turn-offer').children[0].textContent, 'Watch a recording');
  handlers.snapshot({lastEventId: '1', data: JSON.stringify({...run, status: 'failed'})});
  assert.equal(get('#turn-offer').children[0].textContent,
    'The ghosts did not come back. Watch how it looks when they do.');
  function checkNotice() {
    assert.equal(get('#comparison').hidden, false);
    assert.equal(get('#book').hidden, false);
    assert.equal(get('#book-status').textContent, 'This run is not kept in the Book of Futures: it held your letter.');
    assert.equal(get('#read-book').hidden, true);
  }
  const commit = {ghost: 'past', steps: {}, phase: 'unreadable'};
  handlers.run({lastEventId: '2', data: JSON.stringify({status: 'ready', retry: null, commit, book: 'private'})});
  assert.equal(get('#again').hidden, false);
  checkNotice();
  run = {...run, status: 'ready', retry: null, book: 'private',
    commit: {...commit, phase: 'verified', headline: '1 of 1 came true', items: [{came_true: true}]}};
  await handlers.popstate();
  assert.equal(get('#ending').hidden, false);
  checkNotice();

  handlers.snapshot({lastEventId: '3', data: JSON.stringify({...run, letter: null, commit: null, book: 'failed'})});
  assert.equal(get('#read-book').hidden, true);
  handlers.run({lastEventId: '4', data: JSON.stringify({book: 'written'})});
  assert.equal(get('#read-book').hidden, false);
  assert.equal(get('#book-status').textContent, 'This run is now a chapter of the Book of Futures in Box.');
  await get('#read-book').onclick();
  assert.equal(get('#chapter').open, true);
  const pages = get('#pages').children;
  assert.deepEqual(pages.map(page => page.tag), Array(4).fill('article'));
  assert.deepEqual(pages.map(page => page.children[0].textContent), ['Past', 'Present', 'Yet to Come', 'The prophecy']);
  assert.deepEqual(pages[0].children.map(block => block.tag), ['h3', 'h4', 'h5', 'blockquote']);
  const quote = pages[0].children.at(-1);
  assert.equal(quote.children[0].tag, 'p');
  assert.equal(quote.children[0].textContent, '<script>hi</script>');
  assert.equal(quote.children[1].tag, 'blockquote');
  get('#close-book').onclick();
  assert.equal(get('#chapter').open, false);

  status = 409;
  const choose = panel.querySelector('.choose');
  await choose.onclick();
  assert.equal(choose.disabled, true);
  assert.ok(scheduled.has(5000));
  scheduled.get(180000)();
  const [, cancel, offer] = panel.querySelector('.result').children.at(-1).children;
  assert.equal(offer.children[0].href, '/replay');
  cancel.onclick();
  assert.equal(choose.disabled, false);
  assert.equal(scheduled.size, 0);
  status = 429;
  await choose.onclick();
  assert.deepEqual(posted.at(-1), ['/api/runs/old/choose', {ghost: 'past'}]);
  assert.equal(panel.querySelector('.result').children.at(-1).children.at(-1).children[0].href, '/replay');
});
