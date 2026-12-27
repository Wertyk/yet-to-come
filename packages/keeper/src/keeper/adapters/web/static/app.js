import { merge, plate, identity, eventTime, isReal } from './render.mjs';

const $ = selector => document.querySelector(selector);
const windows = [...document.querySelectorAll('.window')];
const errand = $('#errand');
const start = $('#start');
const message = $('#message');
const stop = $('#stop');
let view = null;
let stream;
let generation = 0;
let starting = false;
let choosing = false;
let retry;
let world;
// The ghost and run frames of a shared flag can arrive separately.
let sharedWasOpen = false;
let sharedHadFocus = false;
const lastNews = new Map();

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.dir = 'auto';
    node.textContent = text;
  }
  if (cls) node.className = cls;
  return node;
}

function details(label, ...children) {
  const node = el('details');
  node.append(el('summary', label), ...children);
  return node;
}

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
  node.append(only, el('p', item.label, 'slip-label'), el('h4', item.title));
  if (item.kind === 'letter') {
    const contents = el('p', item.text, 'letter');
    if (item.text.length > 360) {
      node.append(el('p', item.text.slice(0, 160) + '…'), details('Read the whole letter', contents));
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
  if (ghost?.status === 'finished') text = ghost.closed ? 'This future is closed.' : '';
  if (view?.commit?.ghost === panel.id) {
    const labels = {claimed: 'Checking the world.', writing: 'Carrying out your choice.', verifying: 'Checking what happened.',
      verified: 'Your choice has been checked.', unreadable: 'The keeper could not check the result.'};
    text = labels[view.commit.phase];
  }
  const live = panel.querySelector('.activity');
  if (live.textContent !== text) live.textContent = text;
}

function render(next) {
  const previous = view;
  view = next;
  for (const panel of windows) {
    const g = next?.ghosts[panel.id];
    const old = previous?.ghosts[panel.id];
    const working = g?.status === 'working';
    const shut = !!next?.commit && next.commit.ghost !== panel.id;
    panel.classList.toggle('shut', shut);
    panel.classList.toggle('inhabited', !!g);
    panel.classList.toggle('working', working);
    panel.classList.toggle('finished', !!g && !working);
    panel.querySelector('.room').toggleAttribute('hidden', !!g && !working);
    panel.classList.toggle('lit', !!g && g.activity !== 'Waking up');
    if (!old || old.revision !== g?.revision || old.status !== g?.status) lastNews.set(panel.id, Date.now());
    if (g !== old || !next) {
      const log = panel.querySelector('.log');
      const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 2;
      if (!old || !next) log.replaceChildren();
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
      const real = isReal(item, next.commit, panel.id);
      node.classList.toggle('real', real);
      node.classList.toggle('dream', !real);
    }
    const button = panel.querySelector('.choose');
    button.hidden = !g || g.closed || working || next?.status !== 'ready' || !!next?.commit;
    button.disabled = choosing;
    activity(panel, g);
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
  if (next?.status === 'failed') message.textContent = 'The ghosts could not finish this errand. Press Show me three futures to try again.';
}

async function api(url, data) {
  const response = await fetch(url, data === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) throw Object.assign(new Error(result.detail), {status: response.status});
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
      if (view.commit?.phase === 'verified') stream.close();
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
  errand.readOnly = false;
  for (const button of document.querySelectorAll('.suggestions button')) button.disabled = false;
}

async function locationChanged() {
  const token = ++generation;
  stream?.close();
  cancelWait();
  choosing = false;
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

async function commission(text, token) {
  stop.hidden = true;
  try {
    const result = await api('/api/runs', {errand: text});
    if (generation !== token || !starting) return;
    history.pushState(null, '', '/r/' + result.run_id);
    await locationChanged();
    if (view?.run_id === result.run_id) {
      const first = windows[0].querySelector('h2');
      first.focus({preventScroll: true});
      $('.windows').scrollIntoView({
        block: 'start', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'
      });
    }
  } catch (error) {
    if (generation !== token || !starting) return;
    message.textContent = explain(error);
    if (error.status === 409) {
      stop.hidden = false;
      retry = setTimeout(() => commission(text, token), 5000);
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

$('#commission').addEventListener('submit', event => {
  event.preventDefault();
  if (starting) return;
  starting = true;
  start.disabled = true;
  errand.readOnly = true;
  for (const button of document.querySelectorAll('.suggestions button')) button.disabled = true;
  message.textContent = 'Opening the house…';
  commission(errand.value.trim(), generation);
});
stop.onclick = () => { cancelWait(); message.textContent = ''; start.focus(); };
for (const button of document.querySelectorAll('.suggestions button'))
  button.onclick = () => { errand.value = button.textContent; errand.focus(); };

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
  for (const panel of windows) activity(panel, view?.ghosts[panel.id]);
}, 1000);
