import { details, el } from './elements.mjs';
import { plate } from './render.mjs';
import { cues, scene } from './scene.mjs';
import { sound } from './sound.mjs';
import { showComparison } from './comparison.mjs';

const $ = selector => document.querySelector(selector);
const root = document.documentElement;
const bulbs = $('#bulbs');
const letters = $('#letters');
const reduced = matchMedia('(prefers-reduced-motion: reduce)');

function lights(view, revealed) {
  const commit = view?.commit;
  const items = commit?.phase === 'verified' ? commit.items : [];
  const reading = ['verifying', 'verified', 'unreadable'].includes(commit?.phase);
  const count = reading ? items.length || view.ghosts[commit.ghost]?.promises?.length || 8 : 8;
  if (bulbs.children.length !== count) {
    const bulb = $('#bulb').content.firstElementChild;
    bulbs.replaceChildren(...Array.from({length: count}, () => bulb.cloneNode(true)));
  }
  for (let i = 0; i < count; i++) {
    const on = root.dataset.scene === 'evening' || (i < revealed && items[i].came_true);
    bulbs.children[i].dataset.lit = String(on);
  }
}

let waiting = 0;
let path = 0;
function sendLetters(count) {
  if (reduced.matches || document.hidden) {
    waiting = 0;
    return;
  }
  waiting += count;
  while (waiting && letters.children.length < 5) {
    waiting--;
    const letter = el('span', undefined, 'flying');
    letter.dataset.path = String(path++ % 5);
    letter.addEventListener('animationend', () => {
      letter.remove();
      sendLetters(0);
    });
    letter.addEventListener('animationcancel', () => {
      waiting = 0;
      letter.remove();
    });
    letters.append(letter);
  }
}

function desk(view) {
  const compact = !!view && view.status !== 'failed';
  $('#commission').hidden = $('.premise').hidden = $('#inbox').hidden = compact;
  const prompt = $('#replay-errand');
  prompt.hidden = !compact;
  $('#another').hidden = !compact && !view?.notice;
  if (compact && prompt.textContent !== view.errand) prompt.textContent = view.errand;
}

export function house(replay) {
  const audio = replay ? null : sound($('#sound'), document, window);
  let last = null;
  let current = null;

  function paint() {
    const revealed = $('#items').children.length;
    const next = current && {...current, revealed};
    root.dataset.scene = scene(next, revealed);
    lights(next, revealed);
    audio?.play(cues(last, next));
    if (last && next && next.letters_sent > last.letters_sent)
      sendLetters(next.letters_sent - last.letters_sent);
    last = next;
  }

  return {
    accepted() {
      last = {status: 'dreaming', letters_sent: 0};
      audio?.play(cues({}, last));
    },
    show(previous, next) {
      current = next;
      if (!next) {
        audio?.stop();
        waiting = path = 0;
        letters.replaceChildren();
      }
      if (!previous || previous.status === 'dreaming' || previous.commit?.phase !== next?.commit?.phase)
        root.dataset.live = String(!!next && (replay || !!last));
      // Reading a saved choice again can add stamps, but never closes its shutters twice.
      if (!previous?.commit || !next?.commit) root.dataset.swing = String(!!previous && !!next?.commit);
      desk(next);
      const count = next?.letters_sent || 0;
      if (!previous || previous.letters_sent !== count)
        $('.plate').replaceChildren(el('span', String(count)), plate(count).slice(String(count).length));
      showComparison(previous, next, paint);
      paint();
    }
  };
}

export function ghostWords(panel) {
  const words = panel.querySelector('.words');
  const summary = panel.querySelector('.summary');
  const button = panel.querySelector('.read-more');
  summary.id = panel.id + '-summary';
  button.setAttribute('aria-controls', summary.id);
  let expanded = false;
  let preview = false;
  let long = false;

  function show() {
    button.hidden = !preview || !long;
    words.classList.toggle('folded', !button.hidden && !expanded);
    button.setAttribute('aria-expanded', String(expanded));
    const label = expanded ? 'Show less' : 'Read it all';
    if (button.textContent !== label) button.textContent = label;
  }
  button.onclick = () => {
    expanded = !expanded;
    show();
  };
  // Measure the full paragraph. Only its wrapper ever changes height when folded.
  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(([entry]) => {
      const lineHeight = parseFloat(getComputedStyle(summary).lineHeight);
      long = Math.round(entry.contentRect.height / lineHeight) > 4;
      show();
    }).observe(summary);
  }

  return (ghost, comparing) => {
    const text = ghost?.summary || '';
    if (summary.textContent !== text) summary.textContent = text;
    words.hidden = !text;
    if (!ghost) expanded = false;
    preview = comparing && ghost?.status === 'finished' && !ghost.tombstone.length;
    show();
  };
}

function inscribe(node, text) {
  // Keep the sentence's full stop with the last part of the address.
  for (const word of text.split(/(\s+)/u)) {
    const breaks = word.includes('@') ? /(?<=[/@])|(?=\.[^.,])/u : /(?<=\/)/u;
    const [first, ...parts] = word.split(breaks);
    node.append(first);
    for (const part of parts) node.append(el('wbr'), part);
  }
}

function inscription(reason) {
  const title = /^Here lies .+?\.(?= (?:A ghost |This demo |You do not ))/u.exec(reason);
  const paragraph = el('p');
  paragraph.dir = 'auto';
  if (title) {
    const heading = el('strong');
    if (title[0].includes('@')) heading.className = 'address';
    inscribe(heading, title[0]);
    paragraph.append(heading);
  }
  inscribe(paragraph, reason.slice(title ? title[0].length : 0));
  return paragraph;
}

export function gravestone(panel, ghost) {
  const buried = !!ghost?.tombstone.length;
  if (buried === panel.classList.contains('buried')) return;
  panel.classList.toggle('buried', buried);
  const pane = panel.querySelector('.pane');
  const tail = panel.querySelector('.tail');
  const result = panel.querySelector('.result');
  const flags = panel.querySelector('.flags');
  const words = panel.querySelector('.words');
  const consequences = panel.querySelector('.consequences');
  const history = panel.querySelector('.history');
  if (buried) {
    const stone = $('#grave').content.firstElementChild.cloneNode(true);
    for (const reason of ghost.tombstone) stone.querySelector('.inscription').append(inscription(reason));
    const review = details('See what it did');
    review.className = 'review';
    const focus = document.activeElement;
    review.open = history.contains(focus) || !!history.querySelector('details[open]');
    pane.append(stone);
    tail.prepend(review);
    review.append(result, flags, words, consequences, history);
    if (review.contains(focus)) focus.focus({preventScroll: true});
  } else {
    pane.querySelector('.stone').remove();
    panel.querySelector('.caption').after(result, flags, words);
    tail.prepend(consequences, history);
    tail.querySelector('.review').remove();
  }
}
