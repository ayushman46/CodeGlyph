import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

// The browser theme-color (mobile address bar, installed-app title bar) is
// written in four places that cannot share a constant: a CSS token, static
// HTML, a pre-paint script and the runtime module. They must all agree.
const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8');

const css = read('../index.css');
const darkAt = css.search(/^\.dark\s*\{/m);
const canvasIn = (block) => block.match(/--color-canvas:\s*(#[0-9a-f]{6})\s*;/i)?.[1].toLowerCase();
const canvas = { light: canvasIn(css.slice(0, darkAt)), dark: canvasIn(css.slice(darkAt)) };

test('index.css defines a canvas colour for both themes', () => {
  assert.ok(darkAt > 0);
  assert.match(canvas.light ?? '', /^#[0-9a-f]{6}$/);
  assert.match(canvas.dark ?? '', /^#[0-9a-f]{6}$/);
  assert.notEqual(canvas.light, canvas.dark);
});

test('the theme-color metas in index.html match the canvas tokens', () => {
  const html = read('../../index.html');
  const meta = (scheme) => html
    .match(new RegExp(`<meta name="theme-color" content="(#[0-9a-fA-F]{6})" media="\\(prefers-color-scheme: ${scheme}\\)"`))?.[1]
    .toLowerCase();
  assert.equal(meta('light'), canvas.light);
  assert.equal(meta('dark'), canvas.dark);
});

test('the pre-paint script writes the canvas tokens', () => {
  const script = read('../../public/theme-init.js');
  const found = script.match(/dark \? '(#[0-9a-fA-F]{6})' : '(#[0-9a-fA-F]{6})'/);
  assert.ok(found, 'theme-init.js no longer sets the theme colour the way this test expects');
  assert.equal(found[1].toLowerCase(), canvas.dark);
  assert.equal(found[2].toLowerCase(), canvas.light);
});

test('lib/theme.js syncs the canvas tokens', () => {
  const source = read('./theme.js');
  const found = source.match(/const CANVAS = \{ light: '(#[0-9a-fA-F]{6})', dark: '(#[0-9a-fA-F]{6})' \};/);
  assert.ok(found, 'theme.js no longer declares CANVAS the way this test expects');
  assert.equal(found[1].toLowerCase(), canvas.light);
  assert.equal(found[2].toLowerCase(), canvas.dark);
});

test('ThemeToggle leaves the theme colour to lib/theme.js', () => {
  const source = read('../components/ThemeToggle.jsx');
  assert.doesNotMatch(source, /#[0-9a-fA-F]{6}\b/);
  assert.doesNotMatch(source, /meta\[name=|setAttribute\(/);
});
