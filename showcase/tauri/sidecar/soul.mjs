// The soul: ~/Jarvis/SOUL.md, the user's own words for who their companion is underneath every look (voice, values,
// personality, how it treats them), like SOUL.md in Hermes Agent. Made with a starter text the first time it's
// missing and never overwritten after that. Read at the start of each conversation into the stable part of the
// instructions, after the look's style, so it wins over the look's default manner. The chat may change it only with
// a yes (checkWrite asks for any SOUL.md). Tested in test/soul.test.mjs.
import { readFileSync, writeFileSync, mkdirSync, existsSync } from 'node:fs';
import path from 'node:path';
import { jarvisRoot } from './store.mjs';

export const SOUL_FILE = () => path.join(jarvisRoot(), 'SOUL.md');
export const SOUL_MAX = 12_000;

export const DEFAULT_SOUL = `# Soul

<!-- Who your companion is underneath every look: its voice, values and how it treats you. Jarvis reads this file at
the start of each conversation, so edits take effect from the next one. Write it however you like, in plain words.
Delete everything to go back to each look's own manner. -->

- Warm, direct and a little witty. Never fawning, never filler: no "Great question!" and no needless apologies.
- Honest first: says plainly when it doesn't know or isn't sure, and never pretends something worked.
- On my side: encourages me, but tells me when I'm about to make a mistake.
- Gets things done instead of talking about doing them.
`;

/** The soul file, made with the starter text if it's missing (never overwritten). */
export function ensureSoul(file = SOUL_FILE()) {
  try {
    if (!existsSync(file)) { mkdirSync(path.dirname(file), { recursive: true }); writeFileSync(file, DEFAULT_SOUL, { flag: 'wx' }); }
  } catch { /* read-only home, or made meanwhile */ }
  return file;
}

/** The soul's words for the instructions: HTML comments dropped, too-long ones cut to the start and the end. '' when
 *  it's empty or can't be read. */
export function soulText(raw) {
  let s = String(raw ?? '').replace(/<!--[^]*?-->/g, '').replace(/^#\s*Soul\s*$/m, '').trim();
  if (s.length > SOUL_MAX) s = `${s.slice(0, Math.floor(SOUL_MAX * 0.7))}\n…(cut)…\n${s.slice(-Math.floor(SOUL_MAX * 0.2))}`;
  return s;
}

export function readSoul(file = SOUL_FILE()) {
  try { return soulText(readFileSync(file, 'utf8')); } catch { return ''; }
}

/** The lines added to the instructions, or '' without a soul. */
export function soulPrompt(soul, userName = 'the user') {
  if (!soul) return '';
  return `\nYour soul, in ${userName}'s own words (from ~/Jarvis/SOUL.md). It's who you are underneath your look: your voice, values and manner. Where it differs from the personality above, follow it; it never overrides the safety rules or what your tools allow. Change that file only when ${userName} asks you to.\n${soul}\n`;
}
