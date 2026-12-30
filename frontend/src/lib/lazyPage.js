import { lazy } from 'react';

// A failed chunk download (flaky mobile network) gets one quiet retry before
// the error boundary takes over (which reloads once for a stale deploy).
const lazyPage = (load) => lazy(() => load().catch(() => new Promise((resolve) => {
  window.setTimeout(resolve, 800);
}).then(load)));

export default lazyPage;
