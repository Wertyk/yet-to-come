import test from 'node:test';
import assert from 'node:assert/strict';
import { sound } from '../../packages/keeper/src/keeper/adapters/web/static/sound.mjs';

function room() {
  const storage = new Map(), reads = [], played = [], stopped = [], contexts = [], handlers = {};
  const button = {};
  const page = {
    hidden: false,
    addEventListener(type, fn) { handlers[type] = fn; }
  };
  let locked = false;
  const env = {
    localStorage: {
      getItem: key => storage.get(key),
      setItem: (key, value) => storage.set(key, value)
    },
    async fetch(path) {
      reads.push(path);
      return {ok: !path.includes('missing'), arrayBuffer: async () => path};
    },
    AudioContext: class {
      state = 'suspended';
      currentTime = 5;
      constructor() { contexts.push(this); }
      async resume() {
        if (locked) throw new Error('Gesture needed');
        this.state = 'running';
      }
      createGain() { return this.output = {gain: {}, connect() {}}; }
      async decodeAudioData(bytes) {
        if (bytes.includes('broken')) throw new Error('Invalid audio');
        return bytes;
      }
      createBufferSource() {
        return {
          connect(output) { this.output = output; },
          start(at) { played.push([this.buffer, at, this.output.gain.value]); },
          stop() { stopped.push(this.buffer); }
        };
      }
    }
  };
  return {env, button, page, reads, contexts, played, stopped, handlers, storage,
    lock(value) { locked = value; }, start: () => sound(button, page, env)};
}

test('nothing is loaded or played until enabled and the visitor can change their mind', async () => {
  const r = room();
  const { play } = r.start();
  assert.equal(r.button.textContent, 'Turn on the sound');
  await play(['midnight']);
  assert.deepEqual(r.reads, []);
  assert.equal(r.contexts.length, 0);
  r.button.onclick();
  assert.equal(r.button.textContent, 'Turn off the sound');
  await play(['shutter-closes', 'shutter-closes']);
  const path = '/static/sound/shutter-closes.mp3';
  assert.deepEqual(r.reads, [path]);
  assert.deepEqual(r.played, [[path, 5, 0.5], [path, 5.15, 0.5]]);
  assert.equal(r.contexts.length, 1);
  r.button.onclick();
  await play(['letter-leaves']);
  assert.deepEqual(r.reads, [path]);
  assert.equal(r.stopped.length, 2);
  r.start();
  assert.equal(r.button.textContent, 'Turn on the sound');
});

test('a remembered preference resumes on a gesture, hidden tabs stop and drop cues', async () => {
  const r = room();
  r.start();
  r.button.onclick();
  r.lock(true);
  const { play } = r.start();
  assert.equal(r.button.textContent, 'Turn off the sound');
  await play(['midnight']);
  assert.deepEqual(r.played, []);
  r.lock(false);
  await r.handlers.keydown();
  await play(['letter-leaves']);
  assert.equal(r.played.length, 1);
  r.page.hidden = true;
  r.handlers.visibilitychange();
  await play(['morning']);
  assert.equal(r.played.length, 1);
  assert.equal(r.stopped.length, 1);
});

test('switching off during a download cancels old notes even after switching back on', async () => {
  const r = room();
  const { play, stop } = r.start();
  r.button.onclick();
  const download = Promise.withResolvers();
  r.env.fetch = () => download.promise;
  const first = play(['promise-kept-01']);
  r.button.onclick();
  r.button.onclick();
  download.resolve({ok: true, arrayBuffer: async () => 'note'});
  await first;
  assert.equal(r.played.length, 0);
  await play(['promise-kept-01', 'promise-kept-02', 'morning']);
  assert.deepEqual(r.played.map(([, at]) => at.toFixed(2)), ['5.00', '5.35', '5.70']);
  assert.equal(r.contexts.length, 1);
  stop();
  assert.equal(r.stopped.length, 3);
  assert.equal(r.button.textContent, 'Turn off the sound');
});

test('denied storage, unavailable audio, missing files and invalid data never interrupt the run', async () => {
  const r = room();
  Object.defineProperty(r.env, 'localStorage', {get() { throw new Error('Denied'); }});
  const { play } = r.start();
  r.button.onclick();
  await play(['missing', 'broken']);
  await play(['midnight']);
  assert.deepEqual(r.played.map(([file]) => file), ['/static/sound/midnight.mp3']);
  delete r.env.AudioContext;
  const withoutAudio = r.start();
  r.button.onclick();
  await withoutAudio.play(['morning']);
  assert.equal(r.played.length, 1);
});
