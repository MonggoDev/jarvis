// "Switch to YouTube" with YouTube already open in a tab goes to that tab (tools.mjs switchToTab, Linux) instead of
// loading the site again in a new tab or window. These check which addresses count as a bare site, and that only the
// tab strip at the top of the browser window is used, never the page or the bookmarks bar. Run: npm test
import assert from 'node:assert/strict';
import { siteName, tabMatch } from '../tools.mjs';

assert.equal(siteName('https://www.youtube.com/'), 'youtube');
assert.equal(siteName('https://youtube.com'), 'youtube');
assert.equal(siteName('https://m.facebook.com/'), 'facebook');
assert.equal(siteName('https://www.bbc.co.uk/'), 'bbc');
assert.equal(siteName('https://mail.google.com/'), 'google');
assert.equal(siteName('https://www.youtube.com/watch?v=abc'), null, 'a video loads');
assert.equal(siteName('https://www.youtube.com/results?search_query=cats'), null, 'a search loads');
assert.equal(siteName('https://example.com/page'), null, 'a page loads');
assert.equal(siteName('file:///home/u/a.html'), null);
assert.equal(siteName('mailto:a@b.c'), null);
assert.equal(siteName('not a url'), null);

const win = [231, 62, 947, 709];
const tab = { text: 'YouTube', bounds: [520, 74, 60, 14] };
const onPage = { text: 'Watch on YouTube', bounds: [400, 400, 120, 14] };
const bookmark = { text: 'YouTube', bounds: [300, 140, 60, 14] };
assert.equal(tabMatch([onPage, bookmark, tab], win, 'youtube'), tab, 'the tab in the strip');
assert.equal(tabMatch([onPage, bookmark], win, 'youtube'), null, 'not a link on the page or a bookmark');
assert.equal(tabMatch([{ text: '(7) Facebook', bounds: [300, 74, 80, 14] }], win, 'youtube'), null, 'another site\'s tab');
assert.equal(tabMatch([tab], null, 'youtube'), null);
console.log('browser tab tests: passed');
