// Hearing the computer: what's playing on it (a video, a call, a podcast), not the mic. Linux only for now: PipeWire
// and PulseAudio show every output as a "monitor" source, recorded here with parec for a few seconds, then
// transcribed on this computer by the voice helper (jarvis-voice --transcribe, the same Parakeet model as the mic).
// Nothing is kept: the recording is deleted as soon as it's read. Tested in test/hearpc.test.mjs.
import { spawn as nodeSpawn, execFile } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

export const RATE = 16_000;
export const MIN_SECS = 3;
export const MAX_SECS = 60;

/** Seconds to record, from what the model asked for (default 10), kept within 3–60. */
export const clampSecs = (s) => Math.min(MAX_SECS, Math.max(MIN_SECS, Math.round(Number.isFinite(+s) && +s > 0 ? +s : 10)));

/** Raw 16-bit mono little-endian samples as a WAV file's bytes. */
export function pcmToWav(pcm, rate = RATE) {
  const h = Buffer.alloc(44);
  h.write('RIFF', 0); h.writeUInt32LE(36 + pcm.length, 4); h.write('WAVE', 8);
  h.write('fmt ', 12); h.writeUInt32LE(16, 16); h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22);
  h.writeUInt32LE(rate, 24); h.writeUInt32LE(rate * 2, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34);
  h.write('data', 36); h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
}

/** How loud the recording is (root mean square, 0–1): near 0 means nothing was playing. */
export function loudness(pcm) {
  const n = Math.floor(pcm.length / 2);
  if (!n) return 0;
  let sum = 0;
  for (let i = 0; i < n; i++) { const v = pcm.readInt16LE(i * 2) / 32768; sum += v * v; }
  return Math.sqrt(sum / n);
}

/** Records `secs` seconds of what the computer plays (the default output's monitor), as raw samples. */
export function recordOutput(secs, { spawn = nodeSpawn, signal } = {}) {
  return new Promise((resolve, reject) => {
    const args = ['--raw', '--format=s16le', `--rate=${RATE}`, '--channels=1', '--device=@DEFAULT_MONITOR@', '--latency-msec=100'];
    const child = spawn('parec', args, { stdio: ['ignore', 'pipe', 'pipe'] });
    const chunks = [];
    let err = '', done = false;
    const finish = (fn) => { if (done) return; done = true; clearTimeout(timer); signal?.removeEventListener('abort', stop); fn(); };
    const stop = () => { try { child.kill('SIGTERM'); } catch { /* already gone */ } };
    const timer = setTimeout(stop, secs * 1000);
    signal?.addEventListener('abort', stop, { once: true });
    child.stdout.on('data', (d) => chunks.push(d));
    child.stderr.on('data', (d) => { err += d; });
    child.on('error', (e) => finish(() => reject(e.code === 'ENOENT'
      ? new Error("Hearing the computer needs parec (the pulseaudio-utils or libpulse package; PipeWire systems have it with pipewire-pulse). Tell the user that.")
      : e)));
    child.on('close', () => finish(() => {
      const pcm = Buffer.concat(chunks);
      if (!pcm.length) reject(new Error(`Couldn't record what the computer is playing${err.trim() ? ` (${err.trim().slice(0, 160)})` : ''}.`));
      else resolve(pcm);
    }));
  });
}

/** The voice helper's transcript of a WAV file. */
export function transcribe(voice, modelDir, file, { exec = execFile } = {}) {
  return new Promise((resolve, reject) => {
    exec(voice, ['--model', modelDir, '--transcribe', file], { timeout: 120_000, maxBuffer: 4 << 20 }, (e, stdout, stderr) => {
      const line = String(stdout).trim().split('\n').pop() || '';
      try { const r = JSON.parse(line); if (typeof r.text === 'string') return resolve(r.text.trim()); } catch { /* below */ }
      reject(new Error(`Transcribing failed: ${String(stderr || e?.message || 'no output').trim().slice(0, 200)}`));
    });
  });
}

/** The listen_to_computer tool, or null where it can't work (not Linux, or no voice helper). */
export function hearTool({ platform = process.platform, voice = process.env.JARVIS_VOICE || '', modelDir, ready, deps = {} } = {}) {
  if (platform !== 'linux' || !voice) return null;
  return {
    name: 'listen_to_computer',
    description: "Listen to what is playing on the computer itself (a video, a call, music, a podcast: the speakers' sound, not the microphone) for some seconds, and get back what was said in it. Use it only when the user asks you to listen to, transcribe or follow something playing on their computer. seconds: how long to listen, 3 to 60 (default 10); the sound must be playing while you listen, so tell them to play it first if it isn't. Only speech becomes text: music without words comes back empty.",
    parameters: deps.z.object({ seconds: deps.z.number().optional() }),
    execute: async ({ seconds } = {}, ctx) => {
      if (!ready()) throw new Error("The speech model isn't downloaded yet (Listening page in the panel), so I can't hear the computer. Tell the user.");
      const secs = clampSecs(seconds);
      const pcm = await recordOutput(secs, { spawn: deps.spawn, signal: ctx?.signal });
      if (loudness(pcm) < 0.002) return `Listened for ${secs} seconds: nothing was playing (silence). Ask the user to start it, then listen again.`;
      const file = path.join(os.tmpdir(), `jarvis-hear-${process.pid}-${Date.now()}.wav`);
      await fs.writeFile(file, pcmToWav(pcm));
      try {
        const text = await transcribe(voice, modelDir, file, { exec: deps.exec });
        return text ? `What was said on the computer in those ${secs} seconds:\n${text}` : `Listened for ${secs} seconds: there was sound, but no speech in it (music or noise).`;
      } finally { fs.unlink(file).catch(() => {}); }
    },
  };
}
