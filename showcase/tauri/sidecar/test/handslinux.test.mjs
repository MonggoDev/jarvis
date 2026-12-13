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

// Started from the AppImage, the sidecar's environment points PYTHONHOME and PYTHONPATH at the bundle, where the
// system's python3 finds no standard library and dies printing nothing (every click failed with "reading 'app'").
// tools.mjs cleanEnv drops them and the bundle's paths before the helper starts.
{
  const { cleanEnv } = await import('../tools.mjs');
  const dir = '/tmp/.mount_JarvisX';
  const env = cleanEnv({ APPDIR: dir, APPIMAGE: '/home/u/Jarvis.AppImage', HOME: '/home/u', PYTHONHOME: `${dir}/usr/`, PYTHONPATH: `${dir}/usr/share/pyshared/:`,
    LD_LIBRARY_PATH: `${dir}/usr/lib/:${dir}/lib/:`, GI_TYPELIB_PATH: `${dir}//usr/lib/girepository-1.0`, PATH: `${dir}/usr/bin/:/usr/local/bin:/usr/bin` });
  assert.deepEqual(env, { APPDIR: dir, APPIMAGE: '/home/u/Jarvis.AppImage', HOME: '/home/u', PATH: '/usr/local/bin:/usr/bin' });
  const plain = { HOME: '/home/u', PYTHONPATH: '/opt/mine' };
  assert.equal(cleanEnv(plain), plain, 'outside an AppImage the environment is left alone');
  if (py) {
    const r = spawnSync(py, [helper, 'trusted'], { encoding: 'utf8', env: cleanEnv({ ...process.env, APPDIR: dir, PYTHONHOME: `${dir}/usr/`, PYTHONPATH: `${dir}/usr/share/pyshared/` }) });
    assert.equal(JSON.parse(r.stdout.trim().split('\n').pop()).unsupported, true, `helper runs with the AppImage's environment cleaned:\n${r.stderr}`);
  }
  console.log('Linux hands helper: AppImage environment cleaned');
}
