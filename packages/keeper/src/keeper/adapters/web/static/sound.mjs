const preference = 'yet-to-come-sound';

export function sound(button, page = document, env = globalThis) {
  let enabled = false;
  try { enabled = env.localStorage.getItem(preference) === 'on'; } catch {}
  const buffers = new Map();
  const sources = new Set();
  let context, output;
  let generation = 0;
  let queue = Promise.resolve();
  let nextTime = 0;

  function unlock() {
    if (!enabled || page.hidden) return;
    try {
      context ??= new env.AudioContext();
      if (!output) {
        output = context.createGain();
        output.gain.value = 0.5;
        output.connect(context.destination);
      }
      // Some browsers leave resume pending until a user gesture. Never queue
      // earlier events to play when the visitor eventually touches the page.
      if (context.state !== 'running') context.resume().catch(() => {});
    } catch {}
  }

  function silence() {
    generation++;
    queue = Promise.resolve();
    nextTime = 0;
    for (const source of sources) {
      try { source.stop(); } catch {}
    }
    sources.clear();
  }

  function update() {
    button.textContent = enabled ? 'Turn off the sound' : 'Turn on the sound';
    if (enabled) unlock();
    else silence();
  }

  button.onclick = () => {
    enabled = !enabled;
    try { env.localStorage.setItem(preference, enabled ? 'on' : 'off'); } catch {}
    update();
  };
  for (const gesture of ['pointerdown', 'pointerup', 'keydown']) page.addEventListener(gesture, unlock);
  page.addEventListener('visibilitychange', () => page.hidden ? silence() : unlock());
  update();

  async function load(name) {
    try {
      const response = await env.fetch('/static/sound/' + name + '.mp3');
      if (response.ok) return await context.decodeAudioData(await response.arrayBuffer());
    } catch {}
  }

  function play(names) {
    if (!enabled || page.hidden || !names.length || context?.state !== 'running') return;
    const token = generation;
    const sounds = Promise.all(names.map(name => {
      if (!buffers.has(name)) buffers.set(name, load(name));
      return buffers.get(name);
    }));
    // Fetch concurrently, but keep the score in stamp order even on a slow link.
    queue = queue.then(async () => {
      const decoded = await sounds;
      if (token !== generation || page.hidden || context.state !== 'running') return;
      for (const [i, buffer] of decoded.entries()) {
        if (!buffer) continue;
        try {
          const source = context.createBufferSource();
          source.buffer = buffer;
          source.connect(output);
          source.onended = () => sources.delete(source);
          const when = Math.max(context.currentTime, nextTime);
          source.start(when);
          sources.add(source);
          nextTime = when + (names[i].startsWith('promise-kept') ? 0.35 : 0.15);
        } catch {}
      }
    });
    return queue;
  }
  return {play, stop: silence};
}
