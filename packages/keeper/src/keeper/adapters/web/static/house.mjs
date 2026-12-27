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

function inscription(reason) {
  const title = /^Here lies .+?\.(?= (?:A ghost |This demo |You do not ))/u.exec(reason);
  if (!title) return el('p', reason);
  const [first, ...parts] = title[0].split('/');
  const heading = el('strong', first);
  for (const part of parts) heading.append('/', el('wbr'), part);
  const paragraph = el('p');
  paragraph.append(heading, reason.slice(title[0].length));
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
    review.append(result, flags, consequences, history);
    if (review.contains(focus)) focus.focus({preventScroll: true});
  } else {
    pane.querySelector('.stone').remove();
    panel.querySelector('.caption').after(result, flags);
    tail.prepend(consequences, history);
    tail.querySelector('.review').remove();
  }
}
