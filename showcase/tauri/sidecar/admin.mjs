// Admin (root) commands on Linux, when the user switched on "Allow admin commands". The first one asks the desktop's
// own password prompt (polkit, through pkexec) to start a small root helper; Jarvis never sees the password. The
// helper runs one command at a time, sent over its stdin (a pipe only this sidecar holds), and leaves after 15 minutes
// without a command, when the setting goes off, or when Jarvis quits (its stdin closes). The next command after that
// asks again. Destructive commands stay blocked even as root (checkAdmin). Tested in test/admin.test.mjs.
import { spawn as nodeSpawn } from 'node:child_process';
import { existsSync } from 'node:fs';

export const IDLE_MS = 15 * 60_000;

// ---------- what root may never run ----------

const ADMIN_BLOCKED = {
  mkfs: 'erases disks', wipefs: 'erases disks', shred: 'shreds files', fdisk: 'edits disk partitions', sfdisk: 'edits disk partitions',
  cfdisk: 'edits disk partitions', gdisk: 'edits disk partitions', sgdisk: 'edits disk partitions', parted: 'edits disk partitions',
  blkdiscard: 'erases disks', cryptsetup: 'changes disk encryption', 'grub-install': 'changes how the computer boots',
  efibootmgr: 'changes how the computer boots', bootctl: 'changes how the computer boots', shutdown: 'shuts the computer down',
  reboot: 'restarts the computer', poweroff: 'shuts the computer down', halt: 'shuts the computer down', passwd: 'changes passwords',
  chpasswd: 'changes passwords', useradd: 'edits user accounts', userdel: 'edits user accounts', usermod: 'edits user accounts',
  groupdel: 'edits user accounts', visudo: 'changes who gets admin rights', su: 'switches user', sudo: 'is already running as admin',
  doas: 'is already running as admin', pkexec: 'is already running as admin', insmod: 'loads kernel code', rmmod: 'unloads kernel code',
  setenforce: 'switches off system security', chattr: 'changes protected file flags',
};
// Top-level system folders: removing, or changing owner or permissions of, one of these (or everything) breaks the system.
const SYSTEM_DIRS = ['/', '/bin', '/boot', '/dev', '/etc', '/home', '/lib', '/lib64', '/opt', '/proc', '/root', '/sbin', '/srv', '/sys', '/usr', '/var', '/usr/bin', '/usr/lib', '/usr/share', '/var/lib'];
// Files that hold passwords or keys, or decide who is admin.
const SECRET_FILES = /(^|[\s'"=<>])\/etc\/(shadow|gshadow|sudoers(\.d)?\b|security\/opasswd)|\/root\/\.ssh|\/etc\/ssh\/ssh_host_[^\s]*key\b/;

const words = (seg) => seg.trim().split(/\s+/).filter(Boolean);
const program = (w) => String(w ?? '').split('/').pop();

/** A command as the model writes it, without the "sudo " it often puts first (the helper already runs as root). */
export function stripSudo(command) {
  return String(command ?? '').trim().replace(/^sudo\s+(-[a-zA-Z]+\s+)*/, '');
}

/** null when root may run it, else why not. */
export function checkAdmin(command) {
  const c = stripSudo(command);
  if (!c) return 'there is no command.';
  if (/:\s*\(\s*\)\s*\{/.test(c)) return 'that is a fork bomb.';
  if (/\b(curl|wget|fetch)\b[^|;&]*\|\s*(ba|z|da|k|fi)?sh\b/.test(c) || /\bbase64\s+(-d|--decode)\b[^|]*\|\s*(ba|z)?sh\b/.test(c)) {
    return 'downloading a script and running it as admin skips every check.';
  }
  if (SECRET_FILES.test(c)) return 'that file holds passwords or keys, or decides who gets admin rights.';
  if (/\bof=\/dev\/(sd|nvme|hd|vd|mmcblk|disk|mapper)/.test(c) || />\s*\/dev\/(sd|nvme|hd|vd|mmcblk)/.test(c)) return 'that writes straight onto a disk.';
  for (const seg of c.split(/&&|\|\||[;|&\n]|\$\(|`/)) {
    const w = words(seg);
    let k = 0;
    while (k < w.length - 1 && /^[A-Za-z_][A-Za-z0-9_]*=/.test(w[k])) k++; // FOO=bar cmd
    while (['env', 'nice', 'nohup', 'time', 'command', 'exec', 'xargs', 'timeout', 'ionice', 'stdbuf'].includes(program(w[k])) && k < w.length - 1) {
      k++;
      while (k < w.length - 1 && (w[k].startsWith('-') || /^\d+[smhd]?$/.test(w[k]) || /=/.test(w[k]))) k++;
    }
    const p = program(w[k]);
    if (!p) continue;
    const base = p.replace(/\.(ext[234]|xfs|btrfs|vfat|fat|ntfs|exfat|f2fs)$/, '');
    if (ADMIN_BLOCKED[base]) return `\`${p}\` ${ADMIN_BLOCKED[base]}.`;
    if (p === 'systemctl' && /\b(reboot|poweroff|halt|kexec|suspend|hibernate)\b/.test(seg)) return '`systemctl` here shuts the computer down or restarts it.';
    const args = w.slice(k + 1);
    const recursive = args.some((a) => /^-[a-zA-Z]*[rR]/.test(a) || a === '--recursive');
    const targets = args.filter((a) => !a.startsWith('-')).map((a) => a.replace(/\/+$/, '') || '/');
    const hitsSystem = targets.some((t) => SYSTEM_DIRS.includes(t) || t === '/*' || /^\/[a-z0-9]*\/?\*$/.test(t) && SYSTEM_DIRS.includes(t.replace(/\/?\*$/, '') || '/'));
    if (p === 'rm' && recursive && hitsSystem) return 'that deletes a whole system folder.';
    if (['chmod', 'chown', 'chgrp'].includes(p) && recursive && hitsSystem) return `\`${p}\` on a whole system folder breaks the system.`;
    if (p === 'rm' && args.includes('--no-preserve-root')) return 'that deletes everything.';
  }
  return null;
}

// ---------- the root helper ----------

// Runs as root. One JSON request per line on stdin, one JSON answer per line on stdout; leaves after IDLE seconds
// without a request, or when stdin closes.
const HELPER = `
import json, os, select, subprocess, sys
IDLE = int(sys.argv[1]) if len(sys.argv) > 1 else 900
print(json.dumps({"ready": True}), flush=True)
while True:
    r, _, _ = select.select([sys.stdin], [], [], IDLE)
    if not r:
        break
    line = sys.stdin.readline()
    if not line:
        break
    try:
        q = json.loads(line)
    except Exception:
        continue
    try:
        p = subprocess.run(["/bin/bash", "-c", q["cmd"]], capture_output=True, text=True, timeout=q.get("timeout", 120),
                           cwd=q.get("cwd") if os.path.isdir(q.get("cwd") or "") else "/", stdin=subprocess.DEVNULL,
                           env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        a = {"id": q["id"], "code": p.returncode, "out": p.stdout[-20000:], "err": p.stderr[-8000:]}
    except subprocess.TimeoutExpired:
        a = {"id": q["id"], "code": 124, "out": "", "err": "timed out"}
    except Exception as e:
        a = {"id": q["id"], "code": 1, "out": "", "err": str(e)}
    print(json.dumps(a), flush=True)
`;

const which = (name) => ['/usr/bin', '/bin', '/usr/local/bin'].map((d) => `${d}/${name}`).find((p) => existsSync(p)) ?? null;

/** Keeps the root helper: start(), run(command), stop(). */
export function createAdmin({ spawn = nodeSpawn, idleMs = IDLE_MS, pkexec = which('pkexec'), python = which('python3') } = {}) {
  let child = null, ready = null, buf = '', seq = 0, idle = null, queue = Promise.resolve();
  const waiting = new Map();

  function stop() {
    clearTimeout(idle);
    idle = null;
    const c = child;
    child = null; ready = null; buf = '';
    for (const [, w] of waiting) w.reject(new Error('The admin helper stopped.'));
    waiting.clear();
    try { c?.stdin.end(); } catch { /* gone */ }
  }

  function start() {
    if (ready) return ready;
    if (!pkexec) return Promise.reject(new Error('Admin commands need pkexec (polkit), which this computer doesn\'t have.'));
    if (!python) return Promise.reject(new Error('Admin commands need python3, which this computer doesn\'t have.'));
    ready = new Promise((resolve, reject) => {
      let err = '';
      const c = spawn(pkexec, [python, '-c', HELPER, String(Math.round(idleMs / 1000))], { stdio: ['pipe', 'pipe', 'pipe'] });
      child = c;
      c.stderr.on('data', (d) => { err += d; });
      c.stdout.on('data', (d) => {
        buf += d;
        for (let k; (k = buf.indexOf('\n')) >= 0;) {
          const line = buf.slice(0, k); buf = buf.slice(k + 1);
          let m; try { m = JSON.parse(line); } catch { continue; }
          if (m.ready) resolve();
          else if (waiting.has(m.id)) { waiting.get(m.id).resolve(m); waiting.delete(m.id); }
        }
      });
      c.on('error', (e) => { if (child === c) stop(); reject(e); });
      c.on('close', (code) => {
        if (child === c) stop();
        // 126: the password prompt was dismissed or the password was wrong; 127: not allowed to ask at all.
        reject(new Error(code === 126 ? 'The admin password prompt was cancelled, so nothing ran.' : code === 127 ? 'This user isn\'t allowed to run admin commands (polkit said no).' : `The admin helper didn't start${err.trim() ? `: ${err.trim().slice(0, 200)}` : '.'}`));
      });
    });
    ready.catch(() => {});
    return ready;
  }

  /** Runs one command as root; resolves { code, out, err }. Commands run one after another. */
  function run(command, { timeoutMs = 120_000, cwd = '/' } = {}) {
    const job = queue.then(async () => {
      await start();
      clearTimeout(idle);
      const id = ++seq;
      const answer = new Promise((resolve, reject) => waiting.set(id, { resolve, reject }));
      child.stdin.write(JSON.stringify({ id, cmd: command, timeout: Math.ceil(timeoutMs / 1000), cwd }) + '\n');
      try { return await answer; } finally {
        idle = setTimeout(stop, idleMs);
        idle.unref?.();
      }
    });
    queue = job.catch(() => {});
    return job;
  }

  return { start, run, stop, get running() { return !!child; } };
}
