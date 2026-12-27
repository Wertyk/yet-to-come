import test from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync } from 'node:fs';
import { scene, cues } from '../../packages/keeper/src/keeper/adapters/web/static/scene.mjs';

const working = {status: 'dreaming', ghosts: {}, letters_sent: 0};
const ready = {...working, status: 'ready'};
const writing = {...ready, commit: {phase: 'writing'}};
const verified = (...results) => ({
  ...writing, commit: {phase: 'verified', items: results.map(came_true => ({came_true}))}
});

test('the run, choice and visible stamps determine the time of day', () => {
  assert.equal(scene(null), 'evening');
  assert.equal(scene({...working, status: 'failed'}), 'evening');
  assert.equal(scene(working), 'dreaming');
  assert.equal(scene(ready), 'choosing');
  for (const phase of ['claimed', 'writing', 'verifying', 'unreadable'])
    assert.equal(scene({...ready, commit: {phase}}, true), 'happening');
  assert.equal(scene(verified(true, true), false), 'happening');
  assert.equal(scene(verified(true, true), 1), 'happening');
  assert.equal(scene(verified(true, true), 2), 'morning');
  assert.equal(scene(verified(true), true), 'morning');
  assert.equal(scene(verified(false, true), true), 'happening');
  assert.equal(scene(verified(), true), 'happening');
});

test('only live changes call for sounds, once each', () => {
  const reading = {...working, ghosts: {
    past: {lines: ['one']}, present: {lines: ['first']}, future: {lines: ['one', 'two']}
  }};
  const closed = {...reading, status: 'ready', ghosts: {
    ...reading.ghosts, present: {lines: ['first', 'second'], tombstone: ['A', 'B']}
  }};
  const sent = {...writing, letters_sent: 2};
  for (const state of [working, reading, closed, writing, sent, {...verified(true), revealed: 1}]) {
    assert.deepEqual(cues(null, state), []);
    assert.deepEqual(cues(state, structuredClone(state)), []);
  }
  assert.deepEqual(cues({}, working), ['midnight']);
  assert.deepEqual(cues(working, reading), ['ghost-wakes-low', 'ghost-wakes-middle', 'ghost-wakes-high']);
  assert.deepEqual(cues(reading, closed), ['tombstone']);
  assert.deepEqual(cues(ready, {...ready, believer: {lines: ['Read it']}}), ['ghost-wakes-middle']);
  assert.deepEqual(cues(ready, writing), ['shutter-closes', 'shutter-closes']);
  assert.deepEqual(cues(writing, sent), ['letter-leaves', 'letter-leaves']);
  assert.deepEqual(cues(sent, writing), []);
  assert.deepEqual(cues(sent, null), []);
});

test('misses have no note, do not advance the scale, and keep the night', () => {
  const result = verified(false, true, true);
  assert.deepEqual(cues(writing, {...result, revealed: 0}), []);
  assert.deepEqual(cues({...result, revealed: 0}, {...result, revealed: 1}), []);
  assert.deepEqual(cues({...result, revealed: 1}, {...result, revealed: 3}),
    ['promise-kept-01', 'promise-kept-02']);
});

test('the eighth note repeats, then morning sounds once on the final stamp', () => {
  const result = verified(...Array(10).fill(true));
  const penultimate = {...result, revealed: 9};
  const all = {...result, revealed: 10};
  assert.deepEqual(cues(writing, penultimate), [
    'promise-kept-01', 'promise-kept-02', 'promise-kept-03', 'promise-kept-04',
    'promise-kept-05', 'promise-kept-06', 'promise-kept-07', 'promise-kept-08', 'promise-kept-08'
  ]);
  assert.deepEqual(cues(penultimate, all), ['promise-kept-08', 'morning']);
  assert.deepEqual(cues(all, structuredClone(all)), []);
});

test('the complete cue sequence uses exactly the sound files in the house', () => {
  const awake = {...ready, ghosts: Object.fromEntries(['past', 'present', 'future'].map(
    ghost => [ghost, {lines: ['Reading'], tombstone: ghost === 'past' ? ['Closed'] : []}]
  ))};
  const sequence = [{}, working, awake, writing, {...verified(...Array(9).fill(true)), revealed: 9, letters_sent: 1}];
  const names = sequence.flatMap((next, i) => cues(sequence[i - 1], next));
  const files = readdirSync(new URL('../../packages/keeper/src/keeper/adapters/web/static/sound/', import.meta.url));
  assert.deepEqual(new Set(names.map(name => name + '.mp3')), new Set(files));
});
