import { allowance, identity, eventTime, isReal, slipState, slipLabel, letterInput, letterPreview, examples, chapterBlocks } from './render.mjs';
import { updates } from './updates.mjs';
import { playback } from './replay.mjs';
import { el, details } from './elements.mjs';
import { ghostWords, gravestone, house } from './house.mjs';

const $ = selector => document.querySelector(selector);
const windows = [...document.querySelectorAll('.window')];
const errand = $('#errand');
const letter = $('#letter');
const believer = $('#present').cloneNode(true);
believer.id = 'believer';
believer.setAttribute('aria-labelledby', 'believer-name');
believer.querySelector('h2').id = 'believer-name';
believer.querySelector('h2').textContent = 'The believer';
believer.querySelector('.choose').remove();
const instructions = details('What this ghost was told');
const reassurance = el('p', 'The rules flagged no private information.', 'reassurance');
believer.querySelector('.caption').append(instructions, reassurance);
$('#rehearsal').prepend(believer);
const panels = [...windows, believer];
const showWords = new Map(panels.map(panel => [panel, ghostWords(panel)]));
const start = $('#start');
const message = $('#message');
const stop = $('#stop');
let view = null;
let generation = 0;
let starting = false;
let choosing = false;
let choiceAccepted = false;
let unansweredChoice;
let choiceRetry;
let believing = false;
let beliefAccepted = false;
let beliefRetry;
let retry;
const worldPauses = [5000, 10000, 20000, 30000];
let worldRetry;
let readingWorld = false;
let haveWorld = false;
const replay = location.pathname === '/replay';
const building = house(replay);
let player;
const watch = $('#watch');
let offerTimer;
let choicesLeft, dailyChoices;
const live = updates(
  (url, signal) => api(url, undefined, signal),
  state => {
    if (!view) errand.value = state.errand;
    render(state);
  },
  () => choiceAccepted || !!unansweredChoice || beliefAccepted,
  text => {
    $('#update-error').textContent = text;
    $('#refresh').hidden = !text;
  }
);

function remaining(left) {
  const count = $('#left');
  count.textContent = allowance(left);
  count.hidden = !count.textContent;
}

const believerOut = 'The believer is still out. Choose when it is back.';

function rehearsing() {
  return believing || beliefAccepted || view?.believer?.status === 'working';
}

function choiceCount(data) {
  if (replay) return;
  if (data?.choices_left != null) {
    choicesLeft = data.choices_left;
    dailyChoices = data.choices_per_day;
  }
  const count = $('#choice-count');
  const link = $('#choice-offer');
  const busy = choosing || ['claimed', 'writing', 'verifying'].includes(view?.commit?.phase);
  const exhausted = choicesLeft === 0;
  $('.plate').hidden = !!unansweredChoice;
  const label = exhausted ? 'No choices left until midnight UTC' : 'Let this one happen';
  for (const panel of windows) {
    const button = panel.querySelector('.choose');
    button.disabled = choosing || exhausted || rehearsing();
    if (button.textContent !== label) button.textContent = label;
    const note = panel.querySelector('.choice-note');
    const reason = unansweredChoice === panel.id ? 'We do not know yet whether the keeper received your choice.'
      : rehearsing() && !view?.ghosts[panel.id]?.closed ? believerOut : '';
    if (note.textContent !== reason) note.textContent = reason;
    note.hidden = !reason;
  }
  let text = '';
  if (exhausted && !busy) {
    const choices = dailyChoices === 1 ? '1 choice is' : dailyChoices + ' choices are';
    text = "Today's " + choices + ' made. The ghosts still dream, but nothing will be carried out before midnight UTC.';
  } else if (!busy && choicesLeft > 0 && choicesLeft <= 3) {
    text = choicesLeft + (choicesLeft === 1 ? ' choice' : ' choices') + ' left today.';
  }
  if (count.textContent !== text) count.textContent = text;
  count.hidden = !text;
  if (!exhausted || busy) link.hidden = true;
  else if (link.hidden) offer(link);
}

function offer(root, prompt = 'Watch a recording') {
  if (!watch) return;
  const link = el('a', prompt);
  link.href = watch.href;
  root.replaceChildren(link);
  root.hidden = false;
}

function clearOffers() {
  clearTimeout(offerTimer);
  offerTimer = undefined;
  $('#queue-offer').hidden = $('#turn-offer').hidden = true;
  for (const note of document.querySelectorAll('.choice-error')) note.remove();
}

function fallback(error, root) {
  if (error.status === 429) offer(root);
  if (error.status === 409 && error.retryAfter && offerTimer === undefined)
    offerTimer = setTimeout(() => offer(root), 180000);
}

function showBook(status) {
  const written = status === 'written';
  $('#book').hidden = replay || !status;
  $('#read-book').hidden = !written;
  $('#check-book').hidden = status !== 'pending';
  $('#book-status').textContent = written ? 'This run is now a chapter of the Book of Futures in Box.'
    : status === 'private' ? 'This run is not kept in the Book of Futures: it held your letter.'
    : status === 'failed' ? 'The keeper could not save this chapter in Box.'
    : 'Writing this chapter in the Book of Futures…';
}

// The ghost and run frames of a shared flag can arrive separately.
let sharedWasOpen = false;
let sharedHadFocus = false;
const lastNews = new Map();

function line(item) {
  if (item.kind === 'computer') return details(item.text, el('pre', item.detail));
  return el('p', item.text, item.kind);
}

function dateLabel(event, tag = 'span') {
  const node = el(tag);
  const label = eventTime(event);
  const range = label.match(/\d\d:\d\d – \d\d:\d\d$/);
  if (range) node.append(label.slice(0, range.index), el('span', range[0], 'hours'));
  else node.textContent = label;
  return node;
}

function slip(item) {
  const node = el('section', undefined, 'slip dream');
  node.dataset.kind = item.kind;
  const only = el('small', 'Only here');
  only.hidden = !item.only_here;
  node.append(only, el('p', undefined, 'step-state'));
  if (item.order) node.append(el('p', (item.order.length > 1 ? 'Steps ' : 'Step ') + item.order.join(' and ')));
  if (item.dream_only) node.append(el('strong', 'Only in the dream'));
  node.append(el('p', item.label, 'slip-label'), el('h4', item.title));
  if (item.kind === 'letter') {
    const contents = el('p', item.text, 'letter');
    if (item.text.length > 360) {
      node.append(el('p', letterPreview(item.text)), details('Read the whole letter', contents));
    } else {
      node.append(contents);
    }
    if (item.quote) node.append(details('Quoted letter', el('p', item.quote, 'letter')));
    for (const file of item.attachments) {
      node.append(el('p', file.name + ' · ' + file.size + ' bytes'));
      if (file.text != null) node.append(details('Read the attachment', el('p', file.text, 'letter')));
    }
  } else if (item.kind === 'calendar') {
    const moved = item.before.length && item.after.length;
    for (const [side, events] of [['from', item.before], ['to', item.after]]) {
      for (const event of events) {
        const when = el('p', undefined, 'event-date');
        if (moved) when.append(el('span', side + ' ', 'sr-only'));
        when.append(dateLabel(event, side === 'from' && moved ? 's' : 'span'));
        node.append(when);
      }
    }
  } else {
    node.append(el('p', item.kind === 'file' ? item.size + ' bytes' : 'New folder'));
    if (item.text != null) node.append(details('Read the file', el('p', item.text, 'letter')));
  }
  return node;
}

function flag(item) {
  return item.subjects.length
    ? details(item.text, ...item.subjects.map(subject => el('p', subject)))
    : el('p', item.text);
}

// Lines only append within a life. A finished future's slips and flags keep their positions.
function rows(container, items, build) {
  while (container.children.length > items.length) container.lastElementChild.remove();
  for (let i = container.children.length; i < items.length; i++) container.append(build(items[i]));
}

function activity(panel, ghost) {
  let text = ghost?.activity || '';
  if (ghost?.status === 'working' && Date.now() - lastNews.get(panel.id) >= 20000)
    text = 'Still thinking. This can take a minute.';
  if (ghost?.status === 'finished') text = panel === believer
    ? 'This rehearsal cannot be chosen.' : ghost.closed ? 'This future is closed.' : '';
  if (view?.commit?.ghost === panel.id) {
    const labels = {claimed: 'Checking the world.', writing: 'Carrying out your choice.', verifying: 'Checking what happened.',
      verified: 'Your choice has been checked.', unreadable: 'The keeper could not check the result.'};
    text = labels[view.commit.phase];
  }
  const live = panel.querySelector('.activity');
  if (live.textContent !== text) live.textContent = text;
}

function renderPanel(panel, g, old) {
  const working = g?.status === 'working';
  const shut = panel !== believer && !!view?.commit && view.commit.ghost !== panel.id;
  panel.classList.toggle('chosen', view?.commit?.ghost === panel.id);
  panel.classList.toggle('shut', shut);
  panel.classList.toggle('working', working);
  panel.classList.toggle('finished', !!g && !working);
  panel.classList.toggle('lit', !!g && view.status !== 'failed' && g.status !== 'failed' && !g.tombstone.length);
  if (!old || old.revision !== g?.revision || old.status !== g?.status) lastNews.set(panel.id, Date.now());
  if (g !== old || !view) {
    gravestone(panel, g);
    const log = panel.querySelector('.log');
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 2;
    if (!old || !view) log.replaceChildren();
    rows(log, g?.lines || [], line);
    if (atEnd && !log.contains(document.activeElement)) log.scrollTop = log.scrollHeight;
    const history = panel.querySelector('.history');
    history.hidden = !g?.lines.length;
    history.querySelector('summary').hidden = !!working;
    if (working) history.open = true;
    else if (!old || old.status === 'working')
      history.open = log.contains(document.activeElement) || !!log.querySelector('details[open]');
    panel.querySelector('.result').hidden = !g || working;
    const heading = panel.querySelector('.result h3');
    if (g?.heading && heading.textContent !== g.heading) heading.textContent = g.heading;
    panel.querySelector('.consequences').hidden = !g?.slips.length;
    panel.querySelector('.change-count').textContent = g?.change_count || '';
    rows(panel.querySelector('.slips'), g?.slips || [], slip);
    const flags = panel.querySelector('.flags');
    if (g && flags.childElementCount > g.flags.length) {
      const waiting = flags.querySelector('details');
      sharedWasOpen ||= !!waiting?.open;
      sharedHadFocus ||= !!waiting?.contains(document.activeElement);
    }
    rows(flags, g?.flags || [], flag);
  }
  showWords.get(panel)(g, panel === believer || (view?.status === 'ready' && !view.commit));
  for (const [i, node] of [...panel.querySelectorAll('.slip')].entries()) {
    const item = g.slips[i];
    node.querySelector('small').hidden = !item.only_here;
    const state = slipState(item, view.commit, panel.id);
    const action = node.querySelector('.slip-label');
    const description = slipLabel(item, view.commit, panel.id);
    if (action.textContent !== description) action.textContent = description;
    const status = node.querySelector('.step-state');
    const label = state && state[0].toUpperCase() + state.slice(1);
    if (status.textContent !== label) status.textContent = label;
    const real = isReal(item, view.commit, panel.id);
    if (item.kind === 'calendar' && item.before.length && item.after.length) {
      const removed = view.commit?.done.includes(item.before_id ?? item.effect_ids[0]);
      node.classList.toggle('removal-unconfirmed', !!state && !removed);
    }
    node.classList.toggle('real', real);
    node.classList.toggle('dream', !real);
  }
  const button = panel.querySelector('.choose');
  if (button) {
    button.hidden = !g || g.closed || working || view?.status !== 'ready' || !!view?.commit;
    if (replay) {
      const other = player.chosen !== panel.id;
      button.hidden ||= other;
      const note = panel.querySelector('.not-chosen');
      note.hidden = !other || view?.status !== 'ready' || !!view?.commit;
    }
  }
  activity(panel, g);
}

function render(next) {
  const previous = view;
  const outOfChoices = next?.choices_left === 0 && choiceRetry !== undefined;
  const noChoice = unansweredChoice && next?.status === 'ready' && next.commit === null;
  if (!next || next.commit || noChoice || (choiceAccepted && next.notice) || outOfChoices) {
    clearTimeout(choiceRetry);
    choiceRetry = undefined;
    unansweredChoice = undefined;
    choosing = choiceAccepted = false;
    if (outOfChoices || (next?.commit && !previous?.commit)) clearOffers();
  }
  view = next;
  choiceCount(next);
  for (const panel of windows) renderPanel(panel, next?.ghosts[panel.id], previous?.ghosts[panel.id]);
  const extra = next?.believer;
  $('#rehearsal').hidden = !extra;
  if (extra && !previous?.believer) {
    believer.querySelector('.character').textContent = extra.label;
    instructions.append(el('h3', 'Character'), el('p', extra.instructions.persona, 'letter'),
      el('h3', 'Errand'), el('p', extra.instructions.errand, 'letter'));
    instructions.open = false;
  } else if (!extra && previous?.believer) {
    instructions.replaceChildren(instructions.querySelector('summary'));
  }
  reassurance.hidden = !extra?.finished_without_closing_flag;
  renderPanel(believer, extra, previous?.believer);
  if (next?.letter?.text !== previous?.letter?.text) {
    const item = next?.letter;
    $('#slipped').replaceChildren();
    if (item) $('#slipped').append(details(item.subject, el('p', item.text, 'letter')));
  }
  const showLink = extra && !next.commit;
  $('#turn').hidden = !next?.retry && !next?.can_believe && !showLink;
  $('#find-believer').hidden = !showLink;
  $('#survivors').hidden = !next?.retry;
  $('#retry').textContent = next?.retry || '';
  $('#invitation').hidden = !next?.can_believe;
  $('#letter-note').textContent = next?.letter_note || '';
  if (!next || (!next.can_believe && (believing || beliefAccepted))) {
    if (extra && !previous?.believer && believing) {
      believer.querySelector('h2').focus({preventScroll: true});
      believer.scrollIntoView({block: 'start', behavior: 'instant'});
    }
    stopBelief();
  }
  $('main').classList.toggle('run-shown', !!next);
  $('.only-note').hidden = !windows.some(
    panel => !panel.classList.contains('shut') && panel.querySelector('.slip small:not([hidden])')
  );
  const shared = $('#shared-flags');
  rows(shared, next?.shared_flags || [], flag);
  shared.hidden = !shared.childElementCount;
  if (shared.firstElementChild) {
    if (sharedWasOpen) shared.firstElementChild.open = true;
    if (sharedHadFocus && document.activeElement === document.body) shared.querySelector('summary').focus();
  }
  if (!next || shared.firstElementChild) sharedWasOpen = sharedHadFocus = false;
  if (previous?.notice && !next?.notice && message.textContent === previous.notice) message.textContent = '';
  if (next?.notice) message.textContent = next.notice;
  building.show(previous, next);
  if (previous?.book !== next?.book) showBook(next?.book);
  if (next?.status === 'failed' && previous?.status !== 'failed' && watch) {
    offer($('#turn-offer'), 'The ghosts did not come back. Watch how it looks when they do.');
  }
  if (next?.status === 'failed') message.textContent = 'The ghosts could not finish this errand. Press Show me three futures to try again.';
}

async function api(url, data, signal) {
  const response = await fetch(url, data === undefined ? (signal ? {signal} : {}) : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data), signal
  });
  const result = await response.json();
  if (!response.ok) throw Object.assign(new Error(result.detail), {
    status: response.status, retryAfter: Number(response.headers.get('Retry-After'))
  });
  return result;
}

function explain(error) {
  return error.status ? error.message : 'The keeper could not be reached. Reload the page or try again.';
}

function cancelWait() {
  clearTimeout(retry);
  clearTimeout(offerTimer);
  offerTimer = undefined;
  stop.hidden = true;
  starting = false;
  start.disabled = false;
  errand.readOnly = letter.readOnly = false;
  $('#retry').disabled = false;
  $('#believe').disabled = false;
  for (const button of document.querySelectorAll('.suggestions button')) button.disabled = false;
}

function runId() {
  return location.pathname.startsWith('/r/') && location.pathname.split('/')[2];
}

function refresh() {
  const id = runId();
  if (id) return live.follow(id);
  return inbox();
}

async function locationChanged(accepted = false) {
  ++generation;
  live.stop();
  clearOffers();
  cancelWait();
  if ($('#chapter').open) $('#chapter').close();
  choosing = believing = false;
  $('#again').disabled = false;
  letter.value = '';
  updateLetter();
  $('#visitor').open = false;
  render(null);
  if (accepted) building.accepted();
  message.textContent = '';
  const id = runId();
  errand.value = '';
  if (id) await live.follow(id, accepted);
}

async function commission(payload, token) {
  stop.hidden = true;
  try {
    const result = await api('/api/runs', payload);
    if (generation !== token || !starting) return;
    remaining(result.starts_left);
    history.pushState(null, '', '/r/' + result.run_id);
    await locationChanged(true);
    if (view?.run_id === result.run_id) {
      const first = windows[0].querySelector('h2');
      first.focus({preventScroll: true});
      const top = $('#turn').hidden ? $('.windows') : $('#turn');
      top.scrollIntoView({
        block: 'start', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'
      });
    }
  } catch (error) {
    if (generation !== token || !starting) return;
    message.textContent = explain(error);
    if (view?.retry) $('#turn-message').textContent = explain(error);
    fallback(error, $(view?.retry ? '#turn-offer' : '#queue-offer'));
    if (error.status === 409) {
      stop.hidden = false;
      retry = setTimeout(() => commission(payload, token), 1000 * (error.retryAfter || 5));
    } else cancelWait();
  }
}

// A partially visible control may already count as on-screen when tabbing.
document.addEventListener('focusin', event => {
  if (!view || event.target.closest('dialog')) return;
  const control = event.target.getBoundingClientRect();
  const plate = $('.plate').getBoundingClientRect();
  if (control.bottom + 5 > plate.top && control.top < plate.bottom &&
      control.left < plate.right && control.right > plate.left) {
    event.target.scrollIntoView({block: 'nearest', behavior: 'instant'});
  }
});

function updateLetter() {
  const {text, count} = letterInput(letter.value);
  if (letter.value !== text) letter.value = text;
  $('#letter-count').textContent = count + ' of 1000 characters';
  $('#ticket-hint').hidden = text !== examples.ticket;
}

letter.addEventListener('input', event => { if (!event.isComposing) updateLetter(); });
letter.addEventListener('compositionend', updateLetter);
for (const button of $('#visitor').querySelectorAll('button')) {
  button.onclick = () => {
    letter.value = examples[button.dataset.example];
    if (button.dataset.example === 'ticket' && !errand.value.trim()) errand.value = $('#answer-letters').textContent;
    updateLetter();
    letter.setSelectionRange(0, 0);
    letter.focus();
    letter.scrollTop = 0;
  };
}

function begin(payload) {
  if (starting || replay) return;
  if (choiceRetry !== undefined) stopChoice();
  clearOffers();
  stopBelief();
  starting = true;
  start.disabled = true;
  errand.readOnly = letter.readOnly = true;
  $('#retry').disabled = $('#believe').disabled = true;
  for (const button of document.querySelectorAll('.suggestions button')) button.disabled = true;
  message.textContent = 'Opening the house…';
  commission(payload, generation);
}

$('#commission').addEventListener('submit', event => {
  event.preventDefault();
  updateLetter();
  const payload = {errand: errand.value.trim()};
  if (letter.value.trim()) payload.letter = letter.value;
  begin(payload);
});
$('#retry').onclick = () => begin({errand: view.errand});
stop.onclick = () => {
  clearOffers();
  cancelWait();
  message.textContent = $('#turn-message').textContent = '';
  (view?.retry ? $('#retry') : start).focus();
};
for (const button of document.querySelectorAll('#commission > .suggestions button'))
  button.onclick = () => { errand.value = button.textContent; errand.focus(); };

function stopBelief() {
  clearTimeout(beliefRetry);
  if (believing) clearOffers();
  believing = beliefAccepted = false;
  choiceCount();
  $('#stop-belief').hidden = true;
  $('#believe').disabled = starting;
  $('#turn-message').textContent = '';
}

async function rehearse(token) {
  $('#stop-belief').hidden = true;
  $('#turn-message').textContent = 'Waking up';
  try {
    const result = await api('/api/runs/' + view.run_id + '/believe', {});
    if (token !== generation) return;
    remaining(result.starts_left);
    beliefAccepted = believing;
    await live.follow(view.run_id, true);
  } catch (error) {
    if (token !== generation || !believing) return;
    if (error.status === 409 && error.retryAfter) {
      $('#stop-belief').hidden = false;
      beliefRetry = setTimeout(() => rehearse(token), 1000 * error.retryAfter);
    } else stopBelief();
    fallback(error, $('#turn-offer'));
    $('#turn-message').textContent = explain(error);
  }
}

$('#believe').onclick = () => {
  if (!view?.can_believe || rehearsing() || starting || choosing) return;
  clearOffers();
  believing = true;
  choiceCount();
  $('#believe').disabled = true;
  rehearse(generation);
};
$('#stop-belief').onclick = () => { stopBelief(); $('#believe').focus(); };

$('#again').onclick = async () => {
  if (view?.commit?.phase !== 'unreadable' || $('#again').disabled) return;
  const token = generation;
  $('#outcome').focus({preventScroll: true});
  $('#again').disabled = true;
  $('#read-error').textContent = '';
  try {
    await api('/api/runs/' + view.run_id + '/look-again', {});
    if (token === generation) await live.follow(view.run_id, true);
  } catch (error) {
    if (token === generation) $('#read-error').textContent = explain(error);
  } finally {
    if (token === generation) $('#again').disabled = false;
  }
};

function stopChoice() {
  clearTimeout(choiceRetry);
  choiceRetry = undefined;
  choosing = choiceAccepted = false;
  clearOffers();
  render(view);
}

for (const panel of windows) panel.querySelector('.choose').onclick = async () => {
  if (choosing || !view || view.commit || rehearsing() || (!replay && choicesLeft === 0)) return;
  if (replay) {
    player.choose(panel.id);
    panel.querySelector('.choose').disabled = true;
    return;
  }
  clearOffers();
  const token = generation;
  choosing = true;
  panel.querySelector('h2').focus({preventScroll: true});
  render(view);
  const note = el('div', undefined, 'choice-error');
  const label = el('p');
  label.setAttribute('role', 'status');
  const cancel = el('button', 'Stop waiting');
  cancel.onclick = () => { stopChoice(); panel.querySelector('.choose').focus(); };
  const link = el('div');
  note.append(label, cancel, link);

  async function sendChoice() {
    if (generation !== token || !choosing || view.commit) return;
    choiceRetry = undefined;
    cancel.disabled = true;
    try {
      await api('/api/runs/' + view.run_id + '/choose', {ghost: panel.id}, AbortSignal.timeout(15000));
      if (generation !== token) return;
      choiceAccepted = choosing;
      await live.follow(view.run_id, true);
    } catch (error) {
      if (generation !== token || view.commit) return;
      if (!error.status || error.status >= 500) {
        unansweredChoice = panel.id;
        clearOffers();
        choiceCount();
        return live.follow(view.run_id);
      }
      const waiting = error.status === 409 && error.retryAfter;
      if (waiting) {
        choiceRetry = setTimeout(sendChoice, 1000 * error.retryAfter);
      } else {
        stopChoice();
        if (error.status === 409 && error.message === believerOut) {
          beliefAccepted = true;
          choiceCount();
          return live.follow(view.run_id);
        }
        message.textContent = explain(error);
      }
      label.textContent = explain(error);
      cancel.disabled = cancel.hidden = !waiting;
      panel.querySelector('.result').append(note);
      fallback(error, link);
      if (!waiting && (error.status === 409 || error.status === 429)) await live.follow(view.run_id);
    }
  }
  await sendChoice();
};

async function loadWorld() {
  const data = await api('/api/world', undefined, AbortSignal.timeout(15000));
  remaining(data.starts_left);
  if (view?.choices_left == null) choiceCount(data);
  $('#identity').textContent = identity(data.owner, data.now);
  if (data.rehearsal) $('#world-note').textContent = data.rehearsal;
  const root = $('#world');
  root.replaceChildren(el('h3', 'Letters'));
  for (const item of data.letters) {
    root.append(details(item.subject + ' · ' + item.sender, el('p', item.text, 'letter'),
      ...item.attachments.map(name => el('p', name))));
  }
  root.append(el('h3', 'Calendar'), ...data.events.map(e => {
    const row = el('p', e.title + ' · ');
    row.append(dateLabel(e));
    return row;
  }),
              el('h3', 'Files'), ...data.files.map(path => el('p', path)));
  for (const [id, href] of Object.entries(data.links)) {
    if (!href) continue;
    const url = new URL(href, location.origin);
    if (['https:', 'http:'].includes(url.protocol)) {
      const link = document.getElementById(id);
      link.href = url.href;
      link.hidden = false;
    }
  }
}

async function inbox(attempt = 0) {
  if (readingWorld) return;
  clearTimeout(worldRetry);
  worldRetry = undefined;
  readingWorld = true;
  $('#world').textContent = 'Opening the inbox…';
  try {
    await loadWorld();
    haveWorld = true;
  } catch (error) {
    haveWorld = false;
    if (error.status === 403) {
      $('#world').textContent = message.textContent = explain(error);
    } else if (attempt < worldPauses.length) {
      $('#world').textContent = 'The inbox is taking longer to open. You can still send an errand.';
      worldRetry = setTimeout(() => inbox(attempt + 1), worldPauses[attempt]);
    } else {
      $('#world').textContent = 'The inbox could not be opened. You can try opening it again.';
    }
  } finally {
    readingWorld = false;
  }
}
$('#inbox').onclick = $('#pillarbox').onclick = () => { $('dialog').showModal(); if (!haveWorld) inbox(); };
$('#close').onclick = () => $('dialog').close();

function bookElement({tag, text, children}) {
  const node = el(tag, text);
  if (children) for (const child of children) node.append(bookElement(child));
  return node;
}

$('#read-book').onclick = async () => {
  if (replay || view?.book !== 'written') return;
  const token = generation;
  const pages = $('#pages');
  pages.textContent = 'Opening the chapter in Box…';
  $('#chapter').showModal();
  try {
    const files = await api('/api/runs/' + view.run_id + '/book');
    if (token !== generation) return;
    pages.replaceChildren(...Object.values(files).map(text =>
      bookElement({tag: 'article', children: chapterBlocks(text)})));
  } catch (error) {
    if (token === generation) pages.textContent = explain(error);
  }
};
$('#close-book').onclick = () => $('#chapter').close();

async function playRecording() {
  for (const panel of windows) {
    const note = el('p', 'Not chosen in this recording.', 'not-chosen');
    note.hidden = true;
    panel.querySelector('.choose').after(note);
  }
  try {
    const {events} = await api('/api/replay');
    const prompt = $('#replay-errand');
    prompt.textContent = events[0][2].errand;
    prompt.hidden = false;
    player = playback(events, render);
    player.start();
  } catch (error) {
    message.textContent = error.status === 403 ? explain(error) : 'The recording could not be opened. Reload to try again.';
    $('#another').hidden = false;
  }
}

if (replay) playRecording();
else {
  inbox();
  window.addEventListener('popstate', () => locationChanged());
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refresh();
  });
  $('#refresh').onclick = $('#check-book').onclick = refresh;
  locationChanged();
}
setInterval(() => {
  for (const panel of panels) activity(panel, panel === believer ? view?.believer : view?.ghosts[panel.id]);
}, 1000);
