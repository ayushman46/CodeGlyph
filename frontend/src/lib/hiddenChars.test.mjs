import assert from 'node:assert/strict';
import test from 'node:test';
import { addedHiddenChars, codePointLabel, markHiddenHtml, revealHidden, splitHidden } from './hiddenChars.js';

const RLO = '\u202e';
const ZWSP = '\u200b';
const BOM = '\ufeff';
const FAMILY = '\u{1f468}\u200d\u{1f469}\u200d\u{1f467}';
const PERSIAN = '\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645';
const at = (findings) => findings.map((item) => `${codePointLabel(item.char)}@${item.line}:${item.column}`);

test('splitHidden shows bidi and zero-width characters and keeps the rest', () => {
  assert.deepEqual(splitHidden(`a${RLO}b`), [{ text: 'a' }, { char: RLO }, { text: 'b' }]);
  assert.deepEqual(splitHidden('plain'), [{ text: 'plain' }]);
  assert.deepEqual(splitHidden(''), []);
  assert.equal(revealHidden(`x\u2066y\u2069${ZWSP}z\u200e`), 'x[U+2066]y[U+2069][U+200B]z[U+200E]');
});

test('joiners stay in emoji and Persian words but show inside ASCII names', () => {
  assert.equal(revealHidden(`"${FAMILY}" ${PERSIAN}`), `"${FAMILY}" ${PERSIAN}`);
  assert.equal(revealHidden('ad\u200dmin'), 'ad[U+200D]min');
  // A word-diff segment knows the characters around it.
  assert.equal(splitHidden('\u200d', { before: '\ude00', after: '\ud83d' })[0].text, '\u200d');
  assert.equal(splitHidden('\u200d', { before: 'a', after: 'b' })[0].char, '\u200d');
});

test('a byte order mark is ordinary only at the start of the file', () => {
  assert.equal(splitHidden(`${BOM}x`, { fileStart: true })[0].text, `${BOM}x`);
  assert.equal(splitHidden(`${BOM}x`)[0].char, BOM);
  assert.equal(splitHidden(`x${BOM}`, { fileStart: true })[1].char, BOM);
});

test('markHiddenHtml marks text, never tags, and sees across tags', () => {
  assert.equal(markHiddenHtml('<span class="token">a</span>'), '<span class="token">a</span>');
  const marked = markHiddenHtml(`<span class="token comment">// ${RLO}x</span>`);
  assert.match(marked, /^<span class="token comment">\/\/ <span class="hidden-char" title="[^"<]*">\[U\+202E\]<\/span>x<\/span>$/);
  assert.ok(!marked.includes(RLO));
  assert.equal(markHiddenHtml(`<b>\u{1f468}</b>\u200d<b>\u{1f469}</b>`), `<b>\u{1f468}</b>\u200d<b>\u{1f469}</b>`);
  assert.equal(markHiddenHtml(`<b>${BOM}x</b>`, { fileStart: true }), `<b>${BOM}x</b>`);
  assert.match(markHiddenHtml(`<b>${BOM}x</b>`), /U\+FEFF/);
});

// The cases below mirror backend/tests/test_sec_hidden_characters.py.
test('addedHiddenChars reports what a change adds, with line and code point column', () => {
  assert.deepEqual(at(addedHiddenChars('a = 1\n', `a = 1\n# \u{1f600} ${RLO}note\n`)), ['U+202E@2:5']);
  assert.deepEqual(at(addedHiddenChars('', `x${ZWSP}y`)), ['U+200B@1:2']);
  assert.deepEqual(addedHiddenChars(null, 'clean\n'), []);
  assert.match(addedHiddenChars('', RLO)[0].message, /^Adds U\+202E \(right-to-left override\)$/);
});

test('addedHiddenChars leaves what the file already had alone', () => {
  const before = `greeting = "${RLO}shalom"\nlimit = 2\n`;
  assert.deepEqual(addedHiddenChars(before, before.replace('limit = 2', 'limit = 3')), []);
  // The line itself is edited, moved, or changes its line endings.
  assert.deepEqual(addedHiddenChars(before, before.replace('greeting', 'welcome_text')), []);
  assert.deepEqual(addedHiddenChars(before, `limit = 2\ngreeting = "${RLO}shalom"\n`), []);
  assert.deepEqual(addedHiddenChars(before, before.replaceAll('\n', '\r\n')), []);
  // A second one, a copy, or one put elsewhere is new.
  assert.deepEqual(at(addedHiddenChars(before, before.replace('limit = 2', `limit = 2 # ${RLO}x`))), ['U+202E@2:13']);
  assert.equal(addedHiddenChars(before, before + before).length, 1);
  assert.equal(addedHiddenChars(before, `greeting = "shalom"\nlimit = 2 # ${RLO}\n`).length, 1);
});

test('ordinary emoji, right-to-left text and a leading BOM are never findings', () => {
  assert.deepEqual(addedHiddenChars('', `${BOM}label = "${FAMILY}"\nword = "${PERSIAN}"\nname = "\u05e9\u05dc\u05d5\u05dd\u200f"\n`), []);
  assert.deepEqual(at(addedHiddenChars(`${BOM}a\n`, `b\n${BOM}a\n`)), ['U+FEFF@2:1']);
});
