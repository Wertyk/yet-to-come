import { el } from './elements.mjs';
import { beginsComparison } from './render.mjs';

const comparison = document.getElementById('comparison');
const outcome = document.getElementById('outcome');
const items = document.getElementById('items');
const evidence = document.getElementById('evidence');
const ending = document.getElementById('ending');
const again = document.getElementById('again');
const remaining = document.getElementById('remaining');
const stopped = document.getElementById('stopped');
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
let timer;
let scrolled = false;

function check(item) {
  const row = el('li');
  const stamp = document.getElementById('stamp').content.firstElementChild.cloneNode(true);
  stamp.classList.add(item.came_true ? 'matched' : 'missed');
  stamp.querySelector('span').textContent = item.came_true ? 'Came true' : 'Did not come true';
  row.append(el('strong', item.title), el('span', item.finding, item.came_true ? '' : 'mismatch'), stamp);
  items.append(row);
  const proof = el('section');
  proof.append(el('h4', item.title));
  for (const [label, body] of [['Promised', item.promise], ['Read back', item.seen]]) {
    const column = el('div');
    column.append(el('strong', label), el('p', body, 'letter'));
    proof.append(column);
  }
  evidence.append(proof);
}

function headline(text) {
  const score = /\d+ of \d+$/.exec(text);
  if (score) outcome.replaceChildren(text.slice(0, score.index), el('span', score[0], 'score'));
  else outcome.textContent = text;
}

function reveal(commit, instant, stamped) {
  let index = 0;
  function tick() {
    show();
    stamped();
  }
  function show() {
    do {
      check(commit.items[index++]);
    } while (index < commit.items.length && (instant || reduced.matches));
    if (index < commit.items.length) timer = setTimeout(tick, 350);
    else {
      headline(commit.headline);
      ending.hidden = false;
    }
  }
  if (instant || reduced.matches) show();
  else timer = setTimeout(tick, 350);
}

const headlines = {
  claimed: 'Checking the world before making changes',
  writing: 'Carrying out your choice',
  verifying: 'Reading the real world again',
  verified: 'Reading the real world again',
  unreadable: 'The keeper could not read the world. The comparison is unfinished.'
};

export function showComparison(previous, next, stamped = () => {}) {
  const commit = next?.commit;
  const before = previous?.commit;
  comparison.hidden = !commit;
  if (!commit) {
    scrolled = false;
    clearTimeout(timer);
    items.replaceChildren();
    evidence.replaceChildren();
    document.getElementById('proof').open = false;
    document.getElementById('read-error').textContent = '';
    ending.hidden = true;
    return;
  }
  if (!before) {
    document.getElementById(commit.ghost).querySelector('.tail').prepend(comparison);
    // Opening a saved comparison should never move the reader.
    if (!previous && beginsComparison({}, next)) scrolled = true;
  }
  const statuses = Object.values(commit.steps);
  const reason = statuses.includes('unknown')
    ? 'A service did not confirm a change. It may have happened. The keeper stopped here. Nothing is sent twice.'
    : statuses.includes('refused') ? 'A service refused a change. The keeper stopped there.' : '';
  if (stopped.textContent !== reason) stopped.textContent = reason;
  stopped.hidden = !reason;
  if (before?.phase === commit.phase && commit.phase !== 'unreadable') return;
  again.hidden = commit.phase !== 'unreadable';
  again.textContent = commit.needs_writes ? 'Finish my choice' : 'Look again';
  remaining.hidden = again.hidden || !commit.needs_writes;
  remaining.textContent = remaining.hidden ? '' : commit.remaining;
  document.getElementById('read-error').textContent = '';
  outcome.textContent = commit.phase === 'unreadable' && commit.headline ? commit.headline : headlines[commit.phase];
  if (commit.phase === 'verified' && commit.items.length) reveal(commit, !previous, stamped);

  const phone = matchMedia('(width < 900px)').matches;
  if (previous && !scrolled && (phone ? beginsComparison(previous, next) : !before)) {
    scrolled = true;
    const target = phone ? comparison : document.getElementById('windows');
    target.scrollIntoView({block: 'start', behavior: 'instant'});
  }
}
