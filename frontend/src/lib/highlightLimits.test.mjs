import assert from 'node:assert/strict';
import test from 'node:test';
import { shouldHighlight } from './highlightLimits.js';

const fill = (unit, length) => unit.repeat(Math.ceil(length / unit.length)).slice(0, length);

test('one very long line is never highlighted, in any language', () => {
  for (const language of ['typescript', 'javascript', 'jsx', 'python', 'json']) {
    assert.equal(shouldHighlight('a'.repeat(40_000), language), false, language);
  }
  assert.equal(shouldHighlight(`const a = 1;\nconst b = "${'A'.repeat(5_000)}";\n`, 'javascript'), false);
  assert.equal(shouldHighlight('a'.repeat(1_000), 'javascript'), true);
  assert.equal(shouldHighlight('a'.repeat(1_001), 'javascript'), false);
});

test('short lines that make a grammar quadratic are refused', () => {
  const slow = [
    ['scss', 'a,\n'], ['scss', 'a a a a\n'], ['css', 'a,\n'], ['css', '@a\n'],
    ['markdown', '[\n'], ['markdown', '<a\n'], ['markup', '<a\n'], ['swift', '/*\n'], ['bash', '${\n'],
    ['toml', 'a.\n'], ['ruby', '<<a\n'], ['php', '<<<a\n'], ['csharp', '$"{\n'], ['jsx', '<style>\n'],
    ['javascript', '`${\n'], ['typescript', '`${\n'],
  ];
  for (const [language, unit] of slow) {
    assert.equal(shouldHighlight(fill(unit, 80_000), language), false, `${language} ${JSON.stringify(unit)}`);
  }
});

test('names Prism registers as aliases have the same limits as the grammar they point to', () => {
  const text = fill('<a\n', 20_000);
  for (const language of ['markup', 'html', 'xml', 'svg', 'mathml', 'ssml', 'atom', 'rss', 'md']) {
    assert.equal(shouldHighlight(text, language), false, language);
  }
});

test('long dotted names are refused for Java and C# even in small files', () => {
  for (const unit of ['a.\n', `${'a.'.repeat(40)}\n`, '@a.\n']) {
    assert.equal(shouldHighlight(fill(unit, 8_000), 'csharp'), false);
    assert.equal(shouldHighlight(fill(unit, 8_000), 'java'), false);
  }
  assert.equal(shouldHighlight(fill('a<b>.\n', 8_000), 'csharp'), false);
});

test('fenced code in Markdown has to pass the limits of the language it names', () => {
  const fence = (info, body) => `Intro.\n\n\`\`\`${info}\n${body}\n\`\`\`\n\nOutro.\n`;
  for (const info of ['csharp', 'cs', 'C#', ' java', 'java title="A.java"']) {
    assert.equal(shouldHighlight(fence(info, fill('a.\n', 8_000)), 'markdown'), false, info);
  }
  assert.equal(shouldHighlight(fence('scss', fill('a,\n', 12_000)), 'markdown'), false);
  // A second opening line, or an earlier bare fence, does not hide the block.
  assert.equal(shouldHighlight(fence('text', `\`\`\`cs\n${fill('a.\n', 8_000)}`), 'markdown'), false);
  assert.equal(shouldHighlight(`---\n\`\`\`\n---\n${fence('cs', fill('a.\n', 8_000))}`, 'markdown'), false);

  assert.equal(shouldHighlight(fence('java', fill('List<Item> items = load();\n', 8_000)), 'markdown'), true);
  // Long plain prose outside the block is not held to the Java limit.
  assert.equal(shouldHighlight(`${fill('plain words here\n', 3_000)}${fence('java', 'int a = 1;')}`, 'markdown'), true);
});

test('PHP templates are limited by the markup outside the PHP blocks', () => {
  const php = `<?php\n${fill('$total = add($total, 1);\n', 25_000)}`;
  assert.equal(shouldHighlight(php, 'php'), true);
  assert.equal(shouldHighlight(`<?php echo 1; ?>\n${fill('<a\n', 20_000)}`, 'php'), false);
});

test('ordinary source files are still highlighted', () => {
  const samples = {
    typescript: 'export const add = (a: number, b: number): number => a + b;\n',
    jsx: '  return <Button className="rounded-full px-4" onClick={onClose}>Close</Button>;\n',
    python: 'def add(a, b):\n    """Return the sum."""\n    return a + b\n\n',
    java: 'import java.util.List;\n\n    private final Map<String, List<Item>> items = new HashMap<>();\n',
    csharp: 'using System.Collections.Generic;\n\n        public string Name { get; set; } = string.Empty;\n',
  };
  for (const [language, unit] of Object.entries(samples)) {
    assert.equal(shouldHighlight(fill(unit, 25_000), language), true, language);
  }
  assert.equal(shouldHighlight(fill(samples.python, 90_000), 'python'), true);
  assert.equal(shouldHighlight(fill('.card > .title { color: red; }\n', 9_000), 'scss'), true);
  assert.equal(shouldHighlight(fill('.card > .title { color: red; }\r\n', 12_000), 'css'), true);
  assert.equal(shouldHighlight(fill('See [the guide](https://example.com) first.\n', 12_000), 'markdown'), true);
  assert.equal(shouldHighlight('', 'python'), true);
});

test('the default size cap applies to every other language', () => {
  assert.equal(shouldHighlight(fill('x = 1\n', 100_000), 'python'), true);
  assert.equal(shouldHighlight(fill('x = 1\n', 100_001), 'python'), false);
});
