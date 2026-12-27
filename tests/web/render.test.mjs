import test from 'node:test';
import assert from 'node:assert/strict';
import { merge, plate, eventTime, identity } from '../../packages/keeper/src/keeper/adapters/web/static/render.mjs';

test('a complete ghost replaces its old log and duplicate frames do nothing', () => {
  const view = { run_id: 'a', ghosts: { past: { lines: [] }, present: { lines: [] } } };
  const ghost = { ghost: 'past', lines: ['one', 'two'] };
  const next = merge(view, 'ghost', ghost);
  assert.equal(next.ghosts.present, view.ghosts.present);
  assert.deepEqual(next, merge(next, 'ghost', ghost));
  assert.deepEqual(merge(next, 'run', {letters_sent: 2}).ghosts.past.lines, ghost.lines);
});
test('dates keep the time on the household calendar in every viewer timezone', () => {
  assert.match(eventTime({title:'Dinner',start:'2026-12-30T19:00:00-05:00',end:'2026-12-30T20:00:00-05:00'}),
    /Wednesday, 30 December.*19:00.*20:00/);
  assert.equal(identity('Noa Berg','2026-12-28T09:00:00-05:00'), 'You are Noa Berg. It is Monday, 28 December 2026, nine in the morning.');
  assert.equal(plate(1), '1 letter left the building');
  assert.equal(plate(0), '0 letters left the building');
});

test('a calendar move becomes paper only after both changes in the chosen future', async () => {
  const { isReal } = await import('../../packages/keeper/src/keeper/adapters/web/static/render.mjs');
  const move = {effect_ids: ['remove', 'add']};
  for (const done of [[], ['remove'], ['add']])
    assert.equal(isReal(move, {ghost: 'future', done}, 'future'), false);
  assert.equal(isReal(move, {ghost: 'future', done: move.effect_ids}, 'future'), true);
  assert.equal(isReal(move, {ghost: 'past', done: move.effect_ids}, 'future'), false);
});

test('the calendar slip gives the day once and keeps the hours together', () => {
  const event = {title:'Year-end call with Sam',start:'2026-12-30T18:30:00-05:00',end:'2026-12-30T19:30:00-05:00'};
  assert.equal(eventTime(event), 'Wednesday, 30 December, 18:30\u00a0–\u00a019:30');
});
