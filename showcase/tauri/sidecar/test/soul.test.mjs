// The soul (soul.mjs): made once with a starter text and never overwritten, comments dropped, long ones cut, how it
// reads in the instructions; any SOUL.md is changed only with a yes (safety.mjs); and Claude Code's skill folder
// lists beside the second brain's (skills.mjs, several read-only folders). Run: npm test
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { ASK, checkWrite } from '../safety.mjs';
import { DEFAULT_SOUL, ensureSoul, readSoul, SOUL_MAX, soulPrompt, soulText } from '../soul.mjs';
import { listSkills, readSkill, readSkillFile, setExtraSkillsDir } from '../skills.mjs';

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'jarvis-soul-'));
const file = path.join(dir, 'SOUL.md');
ensureSoul(file);
assert.equal(fs.readFileSync(file, 'utf8'), DEFAULT_SOUL);
fs.writeFileSync(file, '# Soul\n<!-- note -->\nA calm pirate who loves maps.');
ensureSoul(file);
assert.equal(readSoul(file), 'A calm pirate who loves maps.', 'never overwritten; comments and the heading dropped');
assert.equal(soulText('<!-- only a comment -->'), '');
assert.equal(soulPrompt('', 'Sam'), '');
assert.match(soulPrompt('Be brief.', 'Sam'), /Sam's own words[^]*Be brief\./);
assert.ok(soulText('x'.repeat(SOUL_MAX * 2)).length < SOUL_MAX, 'long souls are cut');
assert.equal(readSoul(path.join(dir, 'missing.md')), '');

const HOME = os.homedir();
assert.equal(checkWrite('~/Jarvis/SOUL.md', HOME, { exists: true, own: '~/Jarvis' }).level, ASK, 'changing the soul asks, even in its own folder');
assert.equal(checkWrite('~/Jarvis/SOUL.md', HOME).level, ASK);

// Two read-only skill folders: both listed, the first wins a shared name, files read from the right one.
const a = path.join(dir, 'brain'), b = path.join(dir, 'claude');
const put = (root, name, desc, extra) => { fs.mkdirSync(path.join(root, name, 'ref'), { recursive: true }); fs.writeFileSync(path.join(root, name, 'SKILL.md'), `---\nname: ${name}\ndescription: ${desc}\n---\nSteps for ${desc}.`); if (extra) fs.writeFileSync(path.join(root, name, 'ref', 'x.md'), extra); };
put(a, 'shared', 'from the brain');
put(b, 'shared', 'from claude');
put(b, 'graphs', 'make graphs', 'graph notes');
setExtraSkillsDir(() => [a, '', b]);
const ro = listSkills().filter((s) => s.readonly);
assert.deepEqual(ro.map((s) => s.slug).sort(), ['graphs', 'shared']);
assert.equal(ro.find((s) => s.slug === 'shared').description, 'from the brain');
assert.match(readSkill('graphs').steps ?? readSkill('graphs').text ?? '', /make graphs/);
assert.equal(readSkillFile('graphs', 'ref/x.md'), 'graph notes');
setExtraSkillsDir(() => '');
fs.rmSync(dir, { recursive: true, force: true });
console.log('soul tests: passed');
