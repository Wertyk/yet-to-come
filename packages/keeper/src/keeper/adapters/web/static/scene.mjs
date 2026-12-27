// The keeper can return the entire comparison before the first stamp is visible.
export function scene(view, revealed) {
  if (!view || view.status === 'failed') return 'evening';
  const commit = view.commit;
  if (!commit) return view.status === 'ready' ? 'choosing' : 'dreaming';
  const items = commit.items;
  if (commit.phase === 'verified' && items?.length &&
      (revealed === true || revealed === items.length) && items.every(item => item.came_true))
    return 'morning';
  return 'happening';
}

const voices = {
  past: 'ghost-wakes-low', present: 'ghost-wakes-middle', future: 'ghost-wakes-high', believer: 'ghost-wakes-middle'
};

function kept(view) {
  if (view.commit?.phase !== 'verified') return 0;
  const items = view.commit.items;
  const count = view.revealed === true ? items.length : view.revealed || 0;
  return items.slice(0, count).filter(item => item.came_true).length;
}

// A null previous view means a page load. An empty view marks a new commission.
export function cues(previous, next) {
  if (!previous || !next) return [];
  const names = [];
  if (!previous.status && next.status === 'dreaming') names.push('midnight');
  for (const [id, voice] of Object.entries(voices)) {
    const before = id === 'believer' ? previous.believer : previous.ghosts?.[id];
    const after = id === 'believer' ? next.believer : next.ghosts?.[id];
    if (!before?.lines?.length && after?.lines?.length) names.push(voice);
    if (!before?.tombstone?.length && after?.tombstone?.length) names.push('tombstone');
  }
  if (!previous.commit && next.commit) names.push('shutter-closes', 'shutter-closes');
  for (let i = previous.letters_sent || 0; i < next.letters_sent; i++) names.push('letter-leaves');
  const total = kept(next);
  for (let i = kept(previous); i < total; i++) names.push('promise-kept-0' + Math.min(i + 1, 8));
  if (scene(next, next.revealed) === 'morning' && scene(previous, previous.revealed) !== 'morning')
    names.push('morning');
  return names;
}
