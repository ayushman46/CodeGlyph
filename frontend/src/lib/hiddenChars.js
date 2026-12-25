/**
 * Hidden Unicode characters in reviewed code: characters that are invisible
 * or reorder the text around them, so a line can read differently from what
 * is committed ("Trojan Source", CVE-2021-42574).
 *
 * What a change ADDS is decided by the same characters and the same rule as
 * the server's push-time check (hidden_character_findings in
 * backend/agent/code_edit.py); keep the two in step.
 *
 * Dependency-free and pure, so it runs under `node --test`. The characters
 * are written as escapes here on purpose.
 */

const HIDDEN = '\\u200b\\u202a-\\u202e\\u2060-\\u2064\\u2066-\\u2069\\ufeff';
// Invisible too, but ordinary in emoji, Persian, Arabic, Indic and hyphenated
// text: made visible, never reported as a problem.
const CONTEXTUAL = '\\u00ad\\u061c\\u200c-\\u200f';

const HIDDEN_CHAR = new RegExp(`[${HIDDEN}]`);
const ANY_CHAR = new RegExp(`[${HIDDEN}${CONTEXTUAL}]`);
const ANY_CHARS = new RegExp(`[${HIDDEN}${CONTEXTUAL}]`, 'g');
const BOM = '\ufeff';

const NAMES = {
  '\u00ad': 'soft hyphen', '\u061c': 'Arabic letter mark', '\u200b': 'zero width space',
  '\u200c': 'zero width non-joiner', '\u200d': 'zero width joiner', '\u200e': 'left-to-right mark',
  '\u200f': 'right-to-left mark', '\u202a': 'left-to-right embedding', '\u202b': 'right-to-left embedding',
  '\u202c': 'pop directional formatting', '\u202d': 'left-to-right override', '\u202e': 'right-to-left override',
  '\u2060': 'word joiner', '\u2061': 'function application', '\u2062': 'invisible times',
  '\u2063': 'invisible separator', '\u2064': 'invisible plus', '\u2066': 'left-to-right isolate',
  '\u2067': 'right-to-left isolate', '\u2068': 'first strong isolate', '\u2069': 'pop directional isolate',
  [BOM]: 'zero width no-break space',
};

/** "U+202E" for a hidden character. */
export const codePointLabel = (char) => `U+${char.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}`;

/** "U+202E, right-to-left override": what a marker stands for. */
export const hiddenCharTitle = (char) => `Hidden character ${codePointLabel(char)} (${NAMES[char] || 'invisible'})`;

const isAscii = (char) => char !== '' && char.charCodeAt(0) < 128;

/**
 * Split text at the hidden characters to show, as `{ text }` and `{ char }`
 * pieces. A joiner inside an emoji or a Persian word (no ASCII beside it)
 * stays as text so the word still renders, and so does a byte order mark
 * when `fileStart` says the text opens the file. `before` and `after` are
 * the characters around the text when it is a part of a longer line.
 */
export const splitHidden = (value, { fileStart = false, before = '', after = '' } = {}) => {
  const text = String(value ?? '');
  if (!ANY_CHAR.test(text)) return text ? [{ text }] : [];
  const pieces = [];
  let from = 0;
  for (const match of text.matchAll(ANY_CHARS)) {
    const char = match[0];
    const { index } = match;
    if (char === BOM && fileStart && index === 0) continue;
    if (char === '\u200c' || char === '\u200d') {
      const previous = index > 0 ? text[index - 1] : before;
      const next = index + 1 < text.length ? text[index + 1] : after;
      if (previous && next && !isAscii(previous) && !isAscii(next)) continue;
    }
    if (index > from) pieces.push({ text: text.slice(from, index) });
    pieces.push({ char });
    from = index + 1;
  }
  if (from < text.length) pieces.push({ text: text.slice(from) });
  return pieces;
};

/** Plain text with every hidden character spelled out, for names and labels. */
export const revealHidden = (value) => splitHidden(value).map((piece) => piece.text ?? `[${codePointLabel(piece.char)}]`).join('');

/**
 * Put a visible marker in place of each hidden character of one line of
 * highlighted HTML. Only text between tags changes.
 */
export const markHiddenHtml = (html, { fileStart = false } = {}) => {
  const source = String(html ?? '');
  if (!ANY_CHAR.test(source)) return source;
  const parts = source.split(/(<[^>]*>)/);
  const isText = (index) => index % 2 === 0 && parts[index] !== '';
  const nextStart = new Array(parts.length).fill('');
  for (let index = parts.length - 1, next = ''; index >= 0; index -= 1) {
    nextStart[index] = next;
    if (isText(index)) next = parts[index][0];
  }
  let previous = '';
  let atStart = fileStart;
  return parts.map((part, index) => {
    if (!isText(index)) return part;
    const marked = splitHidden(part, { fileStart: atStart, before: previous, after: nextStart[index] })
      .map((piece) => piece.text ?? `<span class="hidden-char" title="${hiddenCharTitle(piece.char)}">[${codePointLabel(piece.char)}]</span>`)
      .join('');
    previous = part[part.length - 1];
    atStart = false;
    return marked;
  }).join('');
};

// How much text beside a hidden character identifies it as one the file had.
const CONTEXT = 8;
const CONTEXT_MIN = 4;

const hiddenHits = (text) => {
  const hits = [];
  if (!HIDDEN_CHAR.test(text)) return hits;
  text.replace(/\r\n/g, '\n').split('\n').forEach((line, lineIndex) => {
    if (!HIDDEN_CHAR.test(line)) return;
    // Code points, so columns and context match the server's.
    const chars = Array.from(line);
    chars.forEach((char, index) => {
      if (!HIDDEN_CHAR.test(char) || (char === BOM && lineIndex === 0 && index === 0)) return;
      hits.push({
        line: lineIndex + 1,
        column: index + 1,
        char,
        left: chars.slice(Math.max(0, index - CONTEXT), index).join(''),
        right: chars.slice(index + 1, index + 1 + CONTEXT).join(''),
      });
    });
  });
  return hits;
};

const identifies = (context) => Array.from(context).filter((char) => !/\s/.test(char) && !HIDDEN_CHAR.test(char)).length >= CONTEXT_MIN;

const push = (map, key, value) => {
  if (map.has(key)) map.get(key).push(value);
  else map.set(key, [value]);
};

/**
 * The hidden characters `after` adds, as `{ line, column, char, message }`.
 * One that `before` already had is not reported: each is matched once, by
 * the same text on both sides or by enough of the same text on one side, so
 * editing a line that has one stays possible. A byte order mark at the
 * start of the file is never reported.
 */
export const addedHiddenChars = (before, after) => {
  const hits = hiddenHits(String(after ?? ''));
  if (!hits.length) return [];
  const known = hiddenHits(String(before ?? ''));
  const exact = new Map();
  // A line never contains "\n", so it separates the parts of a key.
  known.forEach((hit, index) => push(exact, [hit.char, hit.left, hit.right].join('\n'), index));
  const used = new Set();
  const pending = hits.filter((hit) => {
    const indexes = exact.get([hit.char, hit.left, hit.right].join('\n'));
    if (!indexes?.length) return true;
    used.add(indexes.pop());
    return false;
  });
  const beside = new Map();
  known.forEach((hit, index) => {
    if (used.has(index)) return;
    ['left', 'right'].forEach((side) => {
      if (identifies(hit[side])) push(beside, [hit.char, side, hit[side]].join('\n'), index);
    });
  });
  return pending.filter((hit) => !['left', 'right'].some((side) => {
    const indexes = beside.get([hit.char, side, hit[side]].join('\n')) || [];
    while (indexes.length && used.has(indexes[indexes.length - 1])) indexes.pop();
    if (!indexes.length) return false;
    used.add(indexes.pop());
    return true;
  })).map(({ line, column, char }) => ({ line, column, char, message: `Adds ${codePointLabel(char)} (${NAMES[char]})` }));
};
