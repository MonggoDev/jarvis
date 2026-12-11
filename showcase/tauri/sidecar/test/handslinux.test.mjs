// The Linux hands helper (src-tauri/hands-linux/jarvis_hands.py) passes its own --self-test: which apps are hands-off
// (terminals, password managers and prompts, System Settings), key names and combos, the US key codes the Wayland
// virtual keyboard sends, text matching, risky clicks, OCR word matching and KWin window ids. It needs no desktop.
// Without python3 (Windows CI) the source is checked instead. Run: npm test
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

const helper = fileURLToPath(new URL('../../src-tauri/hands-linux/jarvis_hands.py', import.meta.url));
const src = fs.readFileSync(helper, 'utf8');
for (const app of ['"konsole"', '"gnome-terminal-server"', '"keepassxc"', '"systemsettings"', '"polkit-kde-authentication-agent-1"']) {
  assert.ok(src.includes(app), `HANDS_OFF lists ${app}`);
}
const py = process.platform === 'win32' ? null : ['python3'].find((p) => spawnSync(p, ['--version']).status === 0);
if (!py) {
  console.log('Linux hands helper: source checked (no python3)');
} else {
  const r = spawnSync(py, [helper, '--self-test'], { encoding: 'utf8' });
  assert.equal(r.status, 0, `self-test failed:\n${r.stdout}${r.stderr}`);
  assert.ok(!/^FAIL /m.test(r.stdout), r.stdout);
  assert.ok((r.stdout.match(/^ok /gm) ?? []).length >= 15, 'the self-test ran its checks');
  // Unknown commands and Mac-only ones answer with JSON, as the sidecar expects.
  const u = spawnSync(py, [helper, 'trusted'], { encoding: 'utf8' });
  assert.deepEqual(JSON.parse(u.stdout.trim().split('\n').pop()), { ok: false, unsupported: true, error: 'Not available on Linux.' });
  console.log('Linux hands helper: self-test passed');
}
