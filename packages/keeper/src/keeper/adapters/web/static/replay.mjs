import { merge } from './render.mjs';

export function playback(events, render, schedule = setTimeout) {
  const chosen = events.at(-1)[2].commit.ghost;
  let index = 0;
  let view = null;
  let waiting = false;

  function next() {
    if (index >= events.length) return;
    const [ms, kind, data] = events[index];
    const previous = index ? events[index - 1][0] : 0;
    schedule(() => {
      index++;
      view = merge(view, kind, data);
      waiting = view.status === 'ready' && !view.commit;
      render(view);
      if (!waiting) next();
    }, Math.min(2500, ms - previous));
  }

  return {
    chosen,
    start: next,
    choose(ghost) {
      if (!waiting || ghost !== chosen) return;
      waiting = false;
      next();
    }
  };
}
