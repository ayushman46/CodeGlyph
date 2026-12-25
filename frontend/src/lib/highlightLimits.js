/**
 * Decides whether a text is cheap enough to colour.
 *
 * Prism runs synchronously on the main thread, and several of its grammars
 * take quadratic time on unusual input (one very long line, or thousands of
 * unclosed brackets), so a file in an indexed repository could freeze the tab.
 * When this says no, the caller shows the same text without colours.
 *
 * Keep this module free of Prism imports so it can be unit tested in Node.
 */

const MAX_LINE = 1_000;
const DEFAULT_MAX = 100_000;

// Total size, in characters, at which the slowest input we found for each
// grammar still finishes in a second or two on a laptop. Keys are resolved
// Prism language names, including the alias names Prism registers itself.
const MARKUP_MAX = 15_000;
const MAX_BY_LANGUAGE = new Map(Object.entries({
  scss: 10_000,
  css: 15_000,
  markdown: 15_000, md: 15_000,
  markup: MARKUP_MAX, html: MARKUP_MAX, xml: MARKUP_MAX, svg: MARKUP_MAX, mathml: MARKUP_MAX,
  ssml: MARKUP_MAX, atom: MARKUP_MAX, rss: MARKUP_MAX,
  toml: 20_000,
  swift: 30_000, bash: 30_000, sh: 30_000, shell: 30_000, ruby: 30_000, rb: 30_000,
  php: 30_000, csharp: 30_000, cs: 30_000, dotnet: 30_000,
  rust: 50_000,
  javascript: 70_000, js: 70_000, typescript: 70_000, ts: 70_000, jsx: 70_000, tsx: 70_000,
}));

// The Java and C# grammars retry a dotted name from every one of its parts.
// Ordinary files stay well below this, so they need no small total cap.
const DOTTED_NAME_LANGUAGES = new Set(['java', 'csharp', 'cs', 'dotnet']);
const MAX_DOTTED_RUN = 500;

const MARKDOWN_LANGUAGES = new Set(['markdown', 'md']);

const hasLongPiece = (text, separator, max) => text.split(separator).some((piece) => piece.length > max);

// Prism colours a fenced block in Markdown with the grammar its opening line
// names, so the block has to pass that grammar's limits too. A block ends at
// the first bare ``` line; the language is the first word after the opening
// one, read the same way Prism reads it.
const fencedCodeIsCheap = (text) => text.split(/^```$/m).every((section) => {
  const checked = new Set();
  for (const opening of section.matchAll(/^```(.+)/gm)) {
    const name = opening[1].replace(/\b#/g, 'sharp').match(/[a-z][\w-]*/i)?.[0].toLowerCase();
    if (checked.has(name) || MARKDOWN_LANGUAGES.has(name)) continue;
    if (!MAX_BY_LANGUAGE.has(name) && !DOTTED_NAME_LANGUAGES.has(name)) continue;
    checked.add(name);
    if (!shouldHighlight(section.slice(opening.index + opening[0].length), name)) return false;
  }
  return true;
});

/** True when `text` can be highlighted without blocking the page for long. */
export const shouldHighlight = (text, resolvedLanguage) => {
  if (text.length > (MAX_BY_LANGUAGE.get(resolvedLanguage) ?? DEFAULT_MAX)) return false;
  if (hasLongPiece(text, /[\r\n]/, MAX_LINE)) return false;
  if (DOTTED_NAME_LANGUAGES.has(resolvedLanguage) && hasLongPiece(text, /[^\w$@.<>\s]/, MAX_DOTTED_RUN)) return false;
  if (MARKDOWN_LANGUAGES.has(resolvedLanguage) && !fencedCodeIsCheap(text)) return false;
  // Everything outside <?php ... ?> goes through the markup grammar.
  if (resolvedLanguage === 'php' && text.replace(/<\?[\s\S]*?(?:\?>|$)/g, '').length > MARKUP_MAX) return false;
  return true;
};
