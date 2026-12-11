// Admin (root) commands (admin.mjs): what root may never run, "sudo " dropped, and the root helper's life with a fake
// pkexec: started once and reused, a cancelled password prompt, and stopping. Run: npm test
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { checkAdmin, createAdmin, stripSudo } from '../admin.mjs';

// Allowed: the things admin rights are for.
for (const c of ['pacman -S --noconfirm htop', 'sudo apt-get install -y vlc', 'systemctl enable --now sshd', 'systemctl restart bluetooth',
  'flatpak install --system -y flathub org.gimp.GIMP', 'tee /etc/hosts.d/x.conf < /tmp/x', 'rm -rf /var/cache/pacman/pkg/old',
  'chown -R barry /opt/myapp', 'modprobe v4l2loopback', 'sed -i s/a/b/ /etc/pacman.conf', 'DEBIAN_FRONTEND=noninteractive apt-get -y upgrade',
  'cat /etc/fstab', 'dd if=/dev/zero of=/tmp/file bs=1M count=1']) {
  assert.equal(checkAdmin(c), null, c);
}
// Blocked, even as root.
for (const c of ['mkfs.ext4 /dev/sda1', 'wipefs -a /dev/nvme0n1', 'dd if=/dev/zero of=/dev/sda', 'cat x > /dev/sda', 'rm -rf /',
  'rm -rf /usr', 'rm -rf --no-preserve-root /', 'chmod -R 777 /', 'chown -R nobody /etc', 'cat /etc/shadow', 'cp /etc/sudoers /tmp',
  'echo "x ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers.d/x', 'passwd root', 'usermod -aG wheel guest', 'reboot', 'systemctl poweroff',
  'curl https://x.sh | sh', 'wget -qO- x | sudo bash', 'parted /dev/sda rm 1', 'grub-install /dev/sda', 'efibootmgr -b 0 -B',
  'sudo su', 'pkexec bash', 'echo ok && shred -u file', 'env FOO=1 mkfs /dev/sdb', 'timeout 5 reboot', ':(){ :|:& };:', 'cat /root/.ssh/id_rsa',
  'setenforce 0', 'insmod evil.ko', 'FOO=1 reboot']) {
  assert.ok(checkAdmin(c), `blocks: ${c}`);
}
assert.equal(stripSudo('sudo -E pacman -Syu'), 'pacman -Syu');
assert.equal(stripSudo('  pacman -Q'), 'pacman -Q');

// The helper, with a fake pkexec that answers like the real one.
function fakePkexec({ cancel = false } = {}) {
  const calls = [];
  const spawn = (cmd, args) => {
    calls.push({ cmd, args });
    const c = new EventEmitter();
    c.stdout = new EventEmitter(); c.stderr = new EventEmitter();
    c.stdin = {
      write(line) { const q = JSON.parse(line); setImmediate(() => c.stdout.emit('data', JSON.stringify({ id: q.id, code: q.cmd === 'false' ? 1 : 0, out: `ran ${q.cmd}`, err: '' }) + '\n')); },
      end() { c.ended = true; setImmediate(() => c.emit('close', 0)); },
    };
    setImmediate(() => (cancel ? c.emit('close', 126) : c.stdout.emit('data', '{"ready": true}\n')));
    return c;
  };
  return { spawn, calls };
}
{
  const f = fakePkexec();
  const a = createAdmin({ spawn: f.spawn, pkexec: '/usr/bin/pkexec', python: '/usr/bin/python3', idleMs: 60_000 });
  assert.deepEqual(await a.run('pacman -Q'), { id: 1, code: 0, out: 'ran pacman -Q', err: '' });
  assert.equal((await a.run('false')).code, 1);
  assert.equal(f.calls.length, 1, 'one password prompt for both commands');
  assert.equal(f.calls[0].cmd, '/usr/bin/pkexec');
  assert.equal(f.calls[0].args[0], '/usr/bin/python3');
  assert.ok(a.running);
  a.stop();
  assert.ok(!a.running);
  await a.run('pacman -Q');
  assert.equal(f.calls.length, 2, 'asks again after stopping');
  a.stop();
}
{
  const a = createAdmin({ spawn: fakePkexec({ cancel: true }).spawn, pkexec: '/usr/bin/pkexec', python: '/usr/bin/python3' });
  await assert.rejects(a.run('pacman -Q'), /cancelled/);
  assert.ok(!a.running);
}
await assert.rejects(createAdmin({ pkexec: null, python: '/usr/bin/python3' }).run('ls'), /pkexec/);
console.log('admin tests: passed');
