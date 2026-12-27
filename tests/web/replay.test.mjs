import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

// Just the controls touched by the live renderer. No browser, timers or network.
test('the replay page lets only the original ghost through and never posts a choice', async t => {
  function element() {
    const controls = new Map();
    const classes = new Set();
    return {
      classList: {
        add: name => classes.add(name), contains: name => classes.has(name),
        toggle(name, on) { if (on) classes.add(name); else classes.delete(name); }
      },
      dataset: {}, children: [], textContent: '', hidden: false,
      querySelector(selector) {
        if (!controls.has(selector)) {
          const child = element();
          child.after = other => controls.set('.' + other.className, other);
          child.remove = () => controls.set(selector, null);
          controls.set(selector, child);
        }
        return controls.get(selector);
      },
      querySelectorAll: () => [], contains: () => false, cloneNode: element,
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) {
        this.children = children;
        this.textContent = children.map(node => node.textContent ?? node).join('');
      },
      get lastElementChild() { return {remove: () => this.children.pop()}; },
      prepend() {}, toggleAttribute() {}, setAttribute() {}, addEventListener() {}, scrollIntoView() {}
    };
  }
  const page = element();
  const get = selector => page.querySelector(selector);
  const panels = ['past', 'present', 'future'].map(id => Object.assign(get('#' + id), {id}));
  const calls = [], queue = [];
  const tape = JSON.parse(await readFile(new URL('../fixtures/replay.json', import.meta.url)));
  get('#stamp').content = {firstElementChild: {cloneNode: element}};
  get('#bulb').content = {firstElementChild: {cloneNode: element}};
  const globals = {
    document: {...page, documentElement: element(), getElementById: id => get('#' + id), createElement: element,
      querySelectorAll: selector => selector === '.window' ? panels : []},
    location: {pathname: '/replay'}, window: page,
    matchMedia: () => ({matches: false})
  };
  Object.assign(globalThis, globals);
  t.after(() => { for (const key of Object.keys(globals)) delete globalThis[key]; });
  t.mock.method(globalThis, 'setInterval', () => {});
  t.mock.method(globalThis, 'setTimeout', step => { queue.push(step); });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push([url, options]);
    return {ok: true, json: async () => tape};
  });
  await import('../../packages/keeper/src/keeper/adapters/web/static/app.js');
  await new Promise(resolve => setImmediate(resolve));
  const drain = () => { while (queue.length) queue.shift()(); };
  queue.shift()();
  assert.equal(document.documentElement.dataset.scene, 'dreaming');
  drain();
  assert.equal(document.documentElement.dataset.scene, 'choosing');
  assert.equal(get('#replay-errand').textContent, 'Sort out dinner on the 30th.');
  for (const panel of panels) {
    assert.equal(panel.querySelector('.choose').hidden, panel.id !== 'future');
    const note = panel.querySelector('.not-chosen');
    assert.equal(note.hidden, panel.id === 'future');
    assert.equal(note.textContent, 'Not chosen in this recording.');
  }
  assert.equal(get('#comparison').hidden, true);
  await get('#future').querySelector('.choose').onclick();
  drain();
  assert.equal(get('#outcome').textContent, 'The prophecy came true: 7 of 7');
  assert.equal(get('#outcome').children.at(-1).textContent, '7 of 7');
  assert.equal(document.documentElement.dataset.scene, 'morning');
  assert.equal(get('#bulbs').children.length, 7);
  assert.equal(get('#letters').children.length, 2);
  assert.equal(get('#ending').hidden, false);
  assert.equal(get('#book').hidden, true);
  assert.deepEqual(calls, [['/api/replay', {}]]);

  const detail = 'This house opens by invitation, so use the link you were given.';
  t.mock.method(globalThis, 'fetch', async () => ({
    ok: false, status: 403, headers: new Headers(), json: async () => ({detail})
  }));
  await import('../../packages/keeper/src/keeper/adapters/web/static/app.js?expired');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(get('#message').textContent, detail);
  assert.equal(queue.length, 0);
});
