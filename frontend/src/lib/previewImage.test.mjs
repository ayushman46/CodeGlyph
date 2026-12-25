import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { publicOrigin, withAbsolutePreviewImage } from './previewImage.js';

const html = readFileSync(new URL('../../index.html', import.meta.url), 'utf8');

test('both preview image tags in index.html become absolute', () => {
  const built = withAbsolutePreviewImage(html, 'https://app.example.com');
  assert.match(built, /<meta property="og:image" content="https:\/\/app\.example\.com\/og-image\.png" \/>/);
  assert.match(built, /<meta name="twitter:image" content="https:\/\/app\.example\.com\/og-image\.png" \/>/);
  assert.ok(!built.includes('content="/og-image.png"'));
});

test('without an origin the page is unchanged', () => {
  assert.equal(withAbsolutePreviewImage(html, publicOrigin({})), html);
});

test('one index.html serves every route, so it declares no og:url', () => {
  assert.doesNotMatch(html, /og:url/);
});

test('the origin is taken from the manual setting, then Vercel, then Render', () => {
  const env = {
    VITE_PUBLIC_ORIGIN: 'https://manual.example.com',
    VERCEL_PROJECT_PRODUCTION_URL: 'app.vercel.app',
    RENDER_EXTERNAL_URL: 'https://app.onrender.com',
  };
  assert.equal(publicOrigin(env), 'https://manual.example.com');
  assert.equal(publicOrigin({ ...env, VITE_PUBLIC_ORIGIN: '' }), 'https://app.vercel.app');
  assert.equal(publicOrigin({ RENDER_EXTERNAL_URL: env.RENDER_EXTERNAL_URL }), 'https://app.onrender.com');
});

test('only the origin is kept', () => {
  assert.equal(publicOrigin({ VITE_PUBLIC_ORIGIN: ' https://user:pw@example.com:8443/path/?q=1#x ' }), 'https://example.com:8443');
});

test('unusable values are ignored', () => {
  for (const value of ['example.com', '/relative', 'javascript:alert(1)', 'ftp://example.com', 'https://', 'https://a"b.com', 'https://a&b.com']) {
    assert.equal(publicOrigin({ VITE_PUBLIC_ORIGIN: value }), '', value);
  }
  assert.equal(publicOrigin({ VITE_PUBLIC_ORIGIN: 'nope', RENDER_EXTERNAL_URL: 'https://app.onrender.com' }), 'https://app.onrender.com');
});
