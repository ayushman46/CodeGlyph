// Link-preview crawlers (X, LinkedIn, Slack) often ignore a relative og:image,
// so the build writes an absolute URL when it knows the site's public address.
// Used by vite.config.js at build time only; the app does not import it.
const IMAGE_ATTRIBUTE = 'content="/og-image.png"';

// The bare origin of an http(s) URL, or '' for anything else. The hostname
// check keeps characters out that would need escaping in an HTML attribute.
const httpOrigin = (value) => {
  try {
    const url = new URL(String(value ?? '').trim());
    if (url.protocol !== 'https:' && url.protocol !== 'http:') return '';
    return /^[a-z0-9.-]+$/i.test(url.hostname) ? url.origin : '';
  } catch {
    return '';
  }
};

// First usable address: the one set by hand, then the ones Vercel and Render
// provide to every build. VERCEL_PROJECT_PRODUCTION_URL has no scheme.
export const publicOrigin = (env = {}) => {
  const vercelHost = env.VERCEL_PROJECT_PRODUCTION_URL;
  return httpOrigin(env.VITE_PUBLIC_ORIGIN)
    || httpOrigin(vercelHost ? `https://${vercelHost}` : '')
    || httpOrigin(env.RENDER_EXTERNAL_URL);
};

export const withAbsolutePreviewImage = (html, origin) => (
  origin ? html.replaceAll(IMAGE_ATTRIBUTE, () => `content="${origin}/og-image.png"`) : html
);
