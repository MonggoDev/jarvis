// Hearing the computer (hearpc.mjs): the WAV it hands the voice helper, how long it listens, silence, and the tool
// end to end with a fake recorder and transcriber. Run: npm test
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { z } from 'zod';
import { clampSecs, hearTool, loudness, pcmToWav, RATE } from '../hearpc.mjs';

const pcm = Buffer.alloc(RATE * 2);
for (let i = 0; i < RATE; i++) pcm.writeInt16LE(Math.round(Math.sin(i / 10) * 8000), i * 2);
const wav = pcmToWav(pcm);
assert.equal(wav.length, 44 + pcm.length);
assert.equal(wav.toString('ascii', 0, 4), 'RIFF');
assert.equal(wav.readUInt32LE(24), RATE);
assert.equal(wav.readUInt16LE(22), 1);
assert.equal(wav.readUInt32LE(40), pcm.length);

assert.equal(clampSecs(undefined), 10);
assert.equal(clampSecs(1), 3);
assert.equal(clampSecs(600), 60);
assert.equal(clampSecs('abc'), 10);

assert.ok(loudness(pcm) > 0.1);
assert.equal(loudness(Buffer.alloc(3200)), 0);

// Only on Linux, and only with the voice helper.
assert.equal(hearTool({ platform: 'darwin', voice: '/x', ready: () => true, deps: { z } }), null);
assert.equal(hearTool({ platform: 'linux', voice: '', ready: () => true, deps: { z } }), null);

function fakeSpawn(data) {
  return (cmd, args) => {
    assert.equal(cmd, 'parec');
    assert.ok(args.includes('--device=@DEFAULT_MONITOR@'));
    const c = new EventEmitter();
    c.stdout = new EventEmitter(); c.stderr = new EventEmitter();
    c.kill = () => { c.stdout.emit('data', data); setImmediate(() => c.emit('close', 0)); };
    return c;
  };
}
let asked = null;
const exec = (bin, args, opts, cb) => { asked = args; cb(null, 'log line\n{"text":"hello from the video","seconds":0.4}\n', ''); };
const tool = hearTool({ platform: 'linux', voice: '/x/jarvis-voice', modelDir: '/m', ready: () => true, deps: { z, spawn: fakeSpawn(pcm), exec } });
const said = await tool.execute({ seconds: 3 });
assert.match(said, /hello from the video/);
assert.deepEqual(asked.slice(0, 3), ['--model', '/m', '--transcribe']);

const quiet = hearTool({ platform: 'linux', voice: '/x', modelDir: '/m', ready: () => true, deps: { z, spawn: fakeSpawn(Buffer.alloc(RATE * 2)), exec } });
assert.match(await quiet.execute({ seconds: 3 }), /nothing was playing/);

const notReady = hearTool({ platform: 'linux', voice: '/x', modelDir: '/m', ready: () => false, deps: { z } });
await assert.rejects(notReady.execute({}), /speech model/);
console.log('hearpc: ok');
