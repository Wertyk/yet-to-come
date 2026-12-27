import { merge } from './render.mjs';

// A dropped stream (including a full reader pool) switches to a finite series of
// reads. A new action, navigation or visibility change supersedes the whole series.
const pauses = [1, 2, 4, 8, 15, 20, 25, 30, 35, 40];

export function updates(read, show, awaitingResult, report) {
  let current;

  function stop() {
    current?.abort();
    report('');
  }

  async function follow(id, accepted = false) {
    stop();
    current = new AbortController();
    const {signal} = current;
    const url = '/api/runs/' + encodeURIComponent(id);
    let timer, stream, state;
    let attempts = 0;

    function close() {
      stream?.close();
      stream = null;
    }
    signal.addEventListener('abort', () => {
      clearTimeout(timer);
      close();
    }, {once: true});

    function retry() {
      if (attempts === pauses.length) {
        report('Live updates stopped. Check for the latest result.');
        return;
      }
      timer = setTimeout(load, 1000 * pauses[attempts++]);
    }

    function receive(next) {
      // A claim can disappear only with the keeper's release notice.
      if (state?.commit && !next.commit && !next.notice) {
        close();
        retry();
        return false;
      }
      state = next;
      show(state);
      return true;
    }

    function listen() {
      let lastId = 0;
      let source;
      try {
        source = new EventSource(url + '/events');
      } catch {
        if (state.running || awaitingResult()) retry();
        return;
      }
      stream = source;
      function interrupted() {
        if (source !== stream) return;
        close(); // Turn off EventSource's unbounded automatic reconnects.
        if (state.running || awaitingResult()) retry();
      }
      source.onerror = interrupted;
      for (const kind of ['snapshot', 'ghost', 'run']) {
        source.addEventListener(kind, event => {
          if (source !== stream) return;
          const number = Number(event.lastEventId);
          if (number !== lastId + 1 || (lastId === 0) !== (kind === 'snapshot')) return interrupted();
          lastId = number;
          let data;
          try { data = JSON.parse(event.data); } catch { return interrupted(); }
          if (receive(merge(state, kind, data)) && !state.running) {
            close();
            if (awaitingResult()) retry();
          }
        });
      }
    }

    async function load() {
      if (signal.aborted) return;
      const first = !state;
      let next;
      try {
        next = await read(url, AbortSignal.any([signal, AbortSignal.timeout(15000)]));
      } catch (error) {
        if (signal.aborted) return;
        if (error.status === 403 || error.status === 404) report(error.message);
        else retry();
        return;
      }
      if (signal.aborted || !receive(next)) return;
      if (first && (accepted || state.running)) listen();
      else if (state.running || awaitingResult()) retry();
    }

    await load();
  }

  return {follow, stop};
}
