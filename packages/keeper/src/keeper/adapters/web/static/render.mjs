export function merge(previous, kind, data) {
  if (kind === 'snapshot') return data;
  if (kind === 'ghost') return {...previous, ghosts: {...previous.ghosts, [data.ghost]: data}};
  return {...previous, ...data};
}

export function plate(count) {
  return `${count} ${count === 1 ? 'letter' : 'letters'} left the building`;
}

function day(stamp, year = false) {
  const date = new Date(stamp.slice(0, 10) + 'T12:00:00Z');
  const weekday = date.toLocaleDateString('en-GB', {weekday: 'long', timeZone: 'UTC'});
  const dateLabel = date.toLocaleDateString('en-GB', {
    month: 'long', day: 'numeric', year: year ? 'numeric' : undefined, timeZone: 'UTC'
  });
  return weekday + ', ' + dateLabel;
}

export function eventTime(event) {
  const first = day(event.start);
  if (event.all_day) return first + ' (all day)';
  const start = event.start.slice(11, 16);
  const end = event.end.slice(11, 16);
  if (event.start.slice(0, 10) !== event.end.slice(0, 10))
    return first + ', ' + start + ' – ' + day(event.end) + ', ' + end;
  return first + ', ' + start + '\u00a0–\u00a0' + end;
}

export function identity(owner, stamp) {
  const clock = stamp.slice(11, 16);
  return `You are ${owner}. It is ${day(stamp, true)}, ${clock === '09:00' ? 'nine in the morning' : clock}.`;
}

export function isReal(slip, commit, ghost) {
  return commit?.ghost === ghost && slip.effect_ids.every(id => commit.done.includes(id));
}
