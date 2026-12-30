/**
 * Reading an answer's Markdown: the section under a heading (for "Copy
 * section"), the code names an answer says it did not find (for a one-click
 * "Search code" that checks the claim against the index), which search
 * results match such a name exactly, and the server's note on an answer that
 * stopped partway. Also makes an answer safe to paste elsewhere: no image in
 * it is left for another app to load.
 */

import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { looksLikePath } from './citations.js';

const FENCE = /^\s{0,3}(```|~~~)/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/;

/** Every Markdown line of `markdown` with whether it is inside a code fence. */
const linesWithFences = (markdown) => {
  let fence = null;
  return String(markdown || '').split('\n').map((text) => {
    const marker = FENCE.exec(text)?.[1];
    const inFence = Boolean(fence);
    if (marker && (!fence || marker === fence)) fence = fence ? null : marker;
    return { text, inFence: inFence || Boolean(marker) };
  });
};

/**
 * The section that starts at the heading on 1-based `line`: the heading and
 * everything up to the next heading of the same or a higher level (headings
 * inside code fences do not count). Returns '' when `line` is not a heading.
 *
 * @param {string} markdown
 * @param {number} line
 */
export const markdownSection = (markdown, line) => {
  const lines = linesWithFences(markdown);
  const index = Number(line) - 1;
  const heading = lines[index] && !lines[index].inFence ? HEADING.exec(lines[index].text) : null;
  if (!heading) return '';
  const level = heading[1].length;
  let end = index + 1;
  while (end < lines.length) {
    const next = lines[end].inFence ? null : HEADING.exec(lines[end].text);
    if (next && next[1].length <= level) break;
    end += 1;
  }
  return lines.slice(index, end).map((item) => item.text).join('\n').replace(/\s+$/, '');
};

const hexByte = (character) => (/[^\x00-\x7f]/.test(character)
  ? encodeURIComponent(character)
  : `%${character.charCodeAt(0).toString(16).toUpperCase().padStart(2, '0')}`);

/** `text` written so that it stays plain text inside a Markdown link label. */
const labelText = (text) => String(text || '').replace(/\s+/g, ' ').trim().replace(/[\\`[\]<|]/g, '\\$&');

/** `url` written so that it stays one Markdown link destination. */
const linkDestination = (url) => String(url || '')
  .replace(/[\s\x00-\x1f\x7f()<>\\`|]/g, hexByte)
  .replace(/&(?=#?\w+;)/g, '&amp;');

/** The Markdown that stands in for one image node written as `raw`. */
const imageReplacement = (node, raw, inLink) => {
  const alt = labelText(node.alt);
  const label = alt ? `image: ${alt}` : 'image';
  // Links cannot be nested: an image that is itself a link keeps that link.
  if (inLink) return label;
  if (node.type === 'imageReference') {
    const id = /\[((?:\\[\s\S]|[^\\[\]])+)\]$/.exec(raw.replace(/\[\]$/, ''))?.[1];
    return id ? `[${label}][${id}]` : label;
  }
  // As in the chat: a data: or javascript: address is not made clickable.
  if (/^\s*(?!https?:)[a-z][a-z0-9+.-]*:/i.test(node.url)) return label;
  return `[${label}](${linkDestination(node.url)})`;
};

// A lone tag without attributes (`<br>`, `</sub>`) loads nothing.
const PLAIN_TAG = /^<\/?(?!(?:img|script|style)\b)[a-z][a-z0-9-]*\s*\/?>$/i;
const MAY_LOAD = /!\[|<[a-z!?/]/i;
const MAX_PASSES = 8;

const inertImagesPass = (source) => {
  const edits = [];
  const code = [];
  const visit = (node, inLink) => {
    const start = node.position?.start?.offset;
    const end = node.position?.end?.offset;
    if (node.type === 'code' || node.type === 'inlineCode') code.push({ start, end });
    else if (node.type === 'image' || node.type === 'imageReference') {
      const text = imageReplacement(node, source.slice(start, end), inLink);
      // "!" right before the new link would turn it back into an image.
      edits.push({ start, end, text: text.startsWith('[') && source[start - 1] === '!' ? ` ${text}` : text });
    } else if (node.type === 'html') {
      const raw = source.slice(start, end);
      if (!PLAIN_TAG.test(raw.trim())) edits.push({ start, end, text: raw.replace(/</g, '&lt;') });
    }
    const linked = inLink || node.type === 'link' || node.type === 'linkReference';
    node.children?.forEach((child) => visit(child, linked));
  };
  // The parser the chat itself renders with, called for its syntax tree only,
  // so what counts as code here is what counts as code there.
  const readTree = () => (tree) => {
    visit(tree, false);
    return { type: 'root', children: [] };
  };
  Markdown({ children: source, remarkPlugins: [remarkGfm, readTree] });

  // `![alt][id]` without a definition is text here, but a definition in the
  // text it is pasted into would make it an image.
  const known = [...code, ...edits];
  for (const { index } of source.matchAll(/!\[/g)) {
    if (!known.some(({ start, end }) => index >= start && index < end)) edits.push({ start: index, end: index + 2, text: '!\\[' });
  }

  let result = '';
  let position = 0;
  edits.sort((a, b) => a.start - b.start).forEach(({ start, end, text }) => {
    result += source.slice(position, start) + text;
    position = end;
  });
  return result + source.slice(position);
};

/**
 * An answer's Markdown for use outside the chat, with nothing that loads on
 * its own. The chat never fetches an image an answer names, because indexed
 * repository text is untrusted model input and an image address could carry
 * the conversation to another host. An exported or pasted answer must not
 * restore that request, so images become links the reader can choose to open
 * (`![alt](url)` -> `[image: alt](url)`) and raw HTML becomes plain text, as
 * the chat shows it. Code blocks and inline code stay as they are.
 *
 * @param {string} markdown
 */
export const withoutRemoteImages = (markdown) => {
  let text = String(markdown || '').replace(/^\uFEFF/, '');
  // Escaping an HTML block can expose Markdown that was inert inside it, so
  // repeat until nothing changes.
  for (let pass = 0; pass < MAX_PASSES; pass += 1) {
    if (!MAY_LOAD.test(text)) return text;
    const next = inertImagesPass(text);
    if (next === text) return text;
    text = next;
  }
  // Never settles for text built to defeat this: give up on keeping code as is.
  return text.replace(/!\[/g, '!\\[').replace(/</g, '&lt;');
};

// "I did not retrieve `X`", "the retrieved evidence does not include `X`",
// "`X` was not retrieved", "not found in the evidence", ...
const ABSENCE = /\b(?:did\s+not|didn't|could\s+not|couldn't)\s+(?:retrieve|find|see)\b|\b(?:was|were|is|are)\s+not\s+(?:retrieved|in\s+the\s+(?:retrieved\s+)?evidence|shown\s+in\s+the\s+evidence)\b|\bnot\s+(?:part\s+of|included\s+in)\s+the\s+(?:retrieved\s+)?evidence\b|\b(?:evidence|retrieved\s+(?:code|lines|files))\s+(?:does|do)\s+not\s+(?:include|contain|show)\b|\bno\s+(?:evidence|retrieved\s+code)\s+(?:of|for|shows)\b|\bnot\s+found\s+(?:in|anywhere\s+in)\s+the\s+(?:retrieved\s+evidence|evidence|indexed\s+code)\b/i;
const CODE_SPAN = /`([^`\n]+)`/g;
const CODE_NAME = /^@?[A-Za-z_$][\w$]*(?:(?:\.|::)[A-Za-z_$][\w$]*)*(?:\(\))?$/;

/**
 * Code names that an answer says were missing from its evidence, so the
 * reader can search the whole index for them in one click. Only backticked
 * names in a sentence that states the absence count; file references,
 * commands and fenced code are ignored. At most `limit` names.
 *
 * @param {string} markdown
 * @param {number} [limit]
 * @returns {string[]}
 */
export const absenceTerms = (markdown, limit = 3) => {
  const terms = [];
  linesWithFences(markdown).forEach(({ text, inFence }) => {
    if (inFence) return;
    text.split(/(?<=[.!?])\s+(?=[A-Z`*_(])/).forEach((sentence) => {
      if (!ABSENCE.test(sentence)) return;
      for (const match of sentence.matchAll(CODE_SPAN)) {
        const name = match[1].trim().replace(/\(\)$/, '').replace(/^@/, '');
        if (name.length < 3 || !CODE_NAME.test(match[1].trim()) || looksLikePath(name)) continue;
        if (!terms.includes(name)) terms.push(name);
      }
    });
  });
  return terms.slice(0, limit);
};

const IDENTIFIER_TOKEN = /[A-Za-z_$][\w$]*/g;

/**
 * Of the names an answer says it did not retrieve, those the evidence does
 * not hold either: a name that occurs in a source's lines (`send_file` when
 * the answer means Werkzeug's `send_file` but Flask's own is a source) is in
 * the evidence, so "Not in the retrieved evidence" would be wrong for it.
 *
 * @param {string[]} terms
 * @param {Array<{content?: string}>} citations
 */
export const termsNotInEvidence = (terms, citations = []) => {
  const texts = (Array.isArray(citations) ? citations : []).map((citation) => String(citation?.content || '')).filter(Boolean);
  return (terms || []).filter((term) => {
    const name = String(term).split('.').pop();
    const pattern = new RegExp(`(?<![\\w$])${escapeRegExp(name)}(?![\\w$])`);
    return !texts.some((text) => pattern.test(text));
  });
};

const escapeRegExp = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/**
 * Splits code search results for `term` into exact and partial matches. The
 * search matches prefixes and ignores case, so a search for `send_request`
 * also returns `send_request_headers`. An exact match is the name as a whole
 * identifier in the same case, the rule the server uses before it flags a
 * name as not found in the indexed code. For a dotted name
 * (`Command.invoke`) the last part is matched, since code rarely spells out
 * the dotted form.
 *
 * @param {Array<{file_path: string, start_line?: number, matches?: Array<{line: number, text: string}>}>} results
 * @param {string} term
 * @returns {{ name: string, exact: object[], partial: object[], longerNames: string[] }}
 *   `exact` and `partial` hold `{file_path, line, text}` per matching line;
 *   `longerNames` are up to three identifiers that contain the name.
 */
/**
 * What to search the index for to check a code name: its last part
 * (`HTTPTransport.handle_request` -> `handle_request`). Code is written
 * `self.handle_request(` or `def handle_request(`, so searching the dotted
 * name found almost nothing and reported real methods as missing.
 *
 * @param {string} term
 */
export const searchName = (term) => String(term || '').trim().replace(/\(\)$/, '').split(/\.|::/).pop() || '';

export const splitSearchMatches = (results, term) => {
  const name = searchName(term);
  const whole = name ? new RegExp(`(?<![\\w$])${escapeRegExp(name)}(?![\\w$])`) : null;
  const lowered = name.toLowerCase();
  const exact = [];
  const partial = [];
  const longerNames = [];
  (Array.isArray(results) ? results : []).forEach((result) => {
    const lines = Array.isArray(result?.matches) && result.matches.length
      ? result.matches
      : [{ line: result?.start_line || null, text: '' }];
    lines.forEach((match) => {
      const entry = { file_path: result.file_path, line: match.line || null, text: String(match.text || '') };
      if (whole && whole.test(entry.text)) {
        exact.push(entry);
        return;
      }
      partial.push(entry);
      for (const [token] of entry.text.matchAll(IDENTIFIER_TOKEN)) {
        if (token !== name && token.toLowerCase().includes(lowered) && !longerNames.includes(token) && longerNames.length < 3) {
          longerNames.push(token);
        }
      }
    });
  });
  return { name, exact, partial, longerNames };
};

// The note the server appends to an answer whose model failed partway
// through ("> The answer was interrupted. <why> Ask again to regenerate it.").
const INTERRUPTION_NOTE = /\n+> The answer was interrupted\.[^\n]*\s*$/;

/**
 * An answer without the server's trailing interruption note, for when the
 * chat shows that failure as a notice with its own actions.
 *
 * @param {string} markdown
 */
export const withoutInterruptionNote = (markdown) => String(markdown || '').replace(INTERRUPTION_NOTE, '');

// `routing.py:L5`, `routing.py:5-9`, `routing.py#L5-L9`: the file of a reference.
const REFERENCE_LINES = /(?::|#)L?\d+(?:[-–]L?\d+)?$/;

/**
 * The missing paths of an answer's references, each written once: a line
 * suffix is dropped, and a bare or shorter form of a longer missing path
 * (`routing.py` next to `src/flask/sansio/routing.py`) is that path, so one
 * file is never counted as two.
 *
 * @param {Array<{text?: string, reason?: string}>} answerReferences
 * @returns {Map<string, string>} written form -> canonical path
 */
const missingPathForms = (answerReferences) => {
  const written = [...new Set((Array.isArray(answerReferences) ? answerReferences : [])
    .filter((item) => item?.reason === 'not_in_index' && item.text)
    .map((item) => String(item.text).replace(REFERENCE_LINES, '')))];
  const forms = new Map();
  for (const path of written) {
    const longer = written.filter((other) => other !== path && other.endsWith(`/${path.replace(/^\.\//, '')}`));
    forms.set(path, longer.length === 1 ? longer[0] : path);
  }
  return forms;
};

/**
 * Paths an answer names that do not exist in the indexed code (the reference
 * check's `not_in_index`), once each. The answer's prose still states them
 * as fact, so the chat warns before the answer, not only in its footer.
 *
 * @param {Array<{text?: string, reason?: string}>} answerReferences
 * @returns {string[]}
 */
export const unbackedPaths = (answerReferences) => [...new Set(missingPathForms(answerReferences).values())];

/**
 * Of unbackedPaths(), those the answer itself says are missing ("is not in
 * this repository"): every reference to the path, in any of its written
 * forms, carries `stated_absent`. The warning then says the answer agrees with the
 * index instead of calling what it says about them unbacked.
 *
 * @param {Array<{text?: string, reason?: string, stated_absent?: boolean}>} answerReferences
 * @returns {Set<string>}
 */
export const pathsStatedAbsent = (answerReferences) => {
  const forms = missingPathForms(answerReferences);
  const byPath = new Map();
  for (const item of Array.isArray(answerReferences) ? answerReferences : []) {
    if (item?.reason !== 'not_in_index' || !item.text) continue;
    const written = String(item.text).replace(REFERENCE_LINES, '');
    // A shorter form ("routing.py") names the same file: it counts with
    // the full path, and a mention of it as existing keeps the warning.
    const path = forms.get(written) ?? written;
    byPath.set(path, (byPath.get(path) ?? true) && item.stated_absent === true);
  }
  return new Set([...byPath].filter(([, absent]) => absent).map(([path]) => path));
};
