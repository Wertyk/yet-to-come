import { merge, plate, identity, eventTime, isReal, slipState, letterInput, letterPreview, examples } from './render.mjs';
import { el, details } from './elements.mjs';
import { showComparison } from './comparison.mjs';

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
const reassurance = el('p', 'Even this ghost gave nothing away.', 'reassurance');
believer.querySelector('.resident-room').append(instructions, reassurance);
$('#rehearsal').prepend(believer);
const panels = [...windows, believer];
const start = $('#start');
const message = $('#message');
const stop = $('#stop');
let view = null;
let stream;
let generation = 0;
let starting = false;
let choosing = false;
let believing = false;
let beliefRetry;
let retry;
let world;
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
  const only = el('small', 'Only here');
  only.hidden = !item.only_here;
  node.append(only, el('p', undefined, 'step-state'));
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
    for (const file of item.attachments) node.append(el('p', file.name + ' · ' + file.size + ' bytes'));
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

function gravestone(panel, ghost) {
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
    for (const reason of ghost.tombstone) stone.querySelector('.inscription').append(el('p', reason));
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
    panel.querySelector('.resident-room').after(result, flags);
    tail.prepend(consequences, history);
    tail.querySelector('.review').remove();
  }
}

function renderPanel(panel, g, old) {
  const working = g?.status === 'working';
  const shut = panel !== believer && !!view?.commit && view.commit.ghost !== panel.id;
  panel.classList.toggle('chosen', view?.commit?.ghost === panel.id);
  panel.classList.toggle('shut', shut);
  panel.classList.toggle('inhabited', !!g);
  panel.classList.toggle('working', working);
  panel.classList.toggle('finished', !!g && !working);
  panel.querySelector('.room').toggleAttribute('hidden', !!g && !working);
  panel.classList.toggle('lit', !!g && g.activity !== 'Waking up');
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
    const summary = panel.querySelector('.summary');
    if (summary.textContent !== (g?.summary || '')) summary.textContent = g?.summary || '';
    rows(panel.querySelector('.slips'), g?.slips || [], slip);
    const flags = panel.querySelector('.flags');
    if (g && flags.childElementCount > g.flags.length) {
      const waiting = flags.querySelector('details');
      sharedWasOpen ||= !!waiting?.open;
      sharedHadFocus ||= !!waiting?.contains(document.activeElement);
    }
    rows(flags, g?.flags || [], flag);
  }
  for (const [i, node] of [...panel.querySelectorAll('.slip')].entries()) {
    const item = g.slips[i];
    node.querySelector('small').hidden = !item.only_here;
    const state = slipState(item, view.commit, panel.id);
    const status = node.querySelector('.step-state');
    const label = state && state[0].toUpperCase() + state.slice(1);
    if (status.textContent !== label) status.textContent = label;
    const real = isReal(item, view.commit, panel.id);
    node.classList.toggle('real', real);
    node.classList.toggle('dream', !real);
  }
  const button = panel.querySelector('.choose');
  if (button) {
    button.hidden = !g || g.closed || working || view?.status !== 'ready' || !!view?.commit;
    button.disabled = choosing;
  }
  activity(panel, g);
}

function render(next) {
  const previous = view;
  view = next;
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
  reassurance.hidden = !extra?.gave_nothing_away;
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
  if (!next || (!next.can_believe && believing)) {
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
  $('#another').hidden = !next?.notice;
  const shared = $('#shared-flags');
  rows(shared, next?.shared_flags || [], flag);
  shared.hidden = !shared.childElementCount;
  if (shared.firstElementChild) {
    if (sharedWasOpen) shared.firstElementChild.open = true;
    if (sharedHadFocus && document.activeElement === document.body) shared.querySelector('summary').focus();
  }
  if (!next || shared.firstElementChild) sharedWasOpen = sharedHadFocus = false;
  if (previous?.notice && !next?.notice && message.textContent === previous.notice) message.textContent = '';
  const count = plate(next?.letters_sent || 0);
  if ($('.plate').textContent !== count) $('.plate').textContent = count;
  $('.stoop').classList.toggle('open', !!next?.commit);
  if (next?.notice) message.textContent = next.notice;
  showComparison(previous, next);
  if (next?.status === 'failed') message.textContent = 'The ghosts could not finish this errand. Press Show me three futures to try again.';
}

async function api(url, data) {
  const response = await fetch(url, data === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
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

function listen(id, token) {
  let lastId = 0;
  const connection = new EventSource('/api/runs/' + encodeURIComponent(id) + '/events');
  stream = connection;
  for (const kind of ['snapshot', 'ghost', 'run']) {
    connection.addEventListener(kind, event => {
      if (token !== generation || connection !== stream) return;
      const number = Number(event.lastEventId);
      if (kind !== 'snapshot' && number !== lastId + 1) {
        connection.close();
        listen(id, token);
        return;
      }
      lastId = number;
      render(merge(view, kind, JSON.parse(event.data)));
      if (kind === 'snapshot' && message.textContent.startsWith('Connection lost')) message.textContent = '';
      if (view.commit?.phase === 'verified' && view.believer?.status !== 'working') stream.close();
    });
  }
  connection.onerror = () => {
    if (token !== generation || connection !== stream) return;
    message.textContent = connection.readyState === EventSource.CLOSED
      ? 'The live stream is unavailable. Close an extra tab and reload this run.'
      : 'Connection lost. Reload now or wait to reconnect.';
  };
}

function cancelWait() {
  clearTimeout(retry);
  stop.hidden = true;
  starting = false;
  start.disabled = false;
  errand.readOnly = letter.readOnly = false;
  $('#retry').disabled = false;
  $('#believe').disabled = false;
  for (const button of document.querySelectorAll('.suggestions button')) button.disabled = false;
}

async function locationChanged() {
  const token = ++generation;
  stream?.close();
  cancelWait();
  choosing = believing = false;
  $('#again').disabled = false;
  letter.value = '';
  updateLetter();
  $('#visitor').open = false;
  render(null);
  message.textContent = '';
  const id = location.pathname.split('/')[2];
  errand.value = '';
  if (!id) return;
  try {
    const run = await api('/api/runs/' + id);
    if (token !== generation) return;
    errand.value = run.errand;
    render(run);
    listen(id, token);
  } catch (error) {
    if (token === generation) message.textContent = explain(error);
  }
}

async function commission(payload, token) {
  stop.hidden = true;
  try {
    const result = await api('/api/runs', payload);
    if (generation !== token || !starting) return;
    history.pushState(null, '', '/r/' + result.run_id);
    await locationChanged();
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
}

letter.addEventListener('input', event => { if (!event.isComposing) updateLetter(); });
letter.addEventListener('compositionend', updateLetter);
for (const button of $('#visitor').querySelectorAll('button')) {
  button.onclick = () => {
    letter.value = examples[button.dataset.example];
    updateLetter();
    letter.setSelectionRange(0, 0);
    letter.focus();
    letter.scrollTop = 0;
  };
}

function begin(payload) {
  if (starting) return;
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
stop.onclick = () => { cancelWait(); message.textContent = $('#turn-message').textContent = ''; start.focus(); };
for (const button of document.querySelectorAll('#commission > .suggestions button'))
  button.onclick = () => { errand.value = button.textContent; errand.focus(); };

function stopBelief() {
  clearTimeout(beliefRetry);
  believing = false;
  $('#stop-belief').hidden = true;
  $('#believe').disabled = starting;
  $('#turn-message').textContent = '';
}

async function rehearse(token) {
  $('#stop-belief').hidden = true;
  $('#turn-message').textContent = 'Waking up';
  try {
    await api('/api/runs/' + view.run_id + '/believe', {});
  } catch (error) {
    if (token !== generation || !believing) return;
    if (error.status === 409 && error.retryAfter) {
      $('#stop-belief').hidden = false;
      beliefRetry = setTimeout(() => rehearse(token), 1000 * error.retryAfter);
    } else stopBelief();
    $('#turn-message').textContent = explain(error);
  }
}

$('#believe').onclick = () => {
  if (!view?.can_believe || believing || starting) return;
  believing = true;
  $('#believe').disabled = true;
  rehearse(generation);
};
$('#stop-belief').onclick = () => { stopBelief(); $('#believe').focus(); };

$('#again').onclick = async () => {
  if (view?.commit?.phase !== 'unreadable') return;
  const token = generation;
  $('#outcome').focus({preventScroll: true});
  $('#again').disabled = true;
  $('#read-error').textContent = '';
  try {
    await api('/api/runs/' + view.run_id + '/look-again', {});
  } catch (error) {
    if (token === generation) $('#read-error').textContent = explain(error);
  } finally {
    if (token === generation) $('#again').disabled = false;
  }
};

for (const panel of windows) panel.querySelector('.choose').onclick = async () => {
  if (choosing || !view) return;
  const token = generation;
  choosing = true;
  panel.querySelector('h2').focus({preventScroll: true});
  render(view);
  try {
    await api('/api/runs/' + view.run_id + '/choose', {ghost: panel.id});
  } catch (error) {
    if (generation === token) message.textContent = explain(error);
  } finally {
    if (generation === token) { choosing = false; render(view); }
  }
};

async function loadWorld() {
  const data = await api('/api/world');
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

function inbox() {
  $('#world').textContent = 'Opening the inbox…';
  return loadWorld().catch(error => {
    world = null;
    $('#world').textContent = explain(error);
  });
}
$('#inbox').onclick = () => { $('dialog').showModal(); world ||= inbox(); };
$('#close').onclick = () => $('dialog').close();
world = inbox();
window.addEventListener('popstate', locationChanged);
locationChanged();
setInterval(() => {
  for (const panel of panels) activity(panel, panel === believer ? view?.believer : view?.ghosts[panel.id]);
}, 1000);
