// The app only uses Supabase for sign-in, so it loads the auth client alone
// rather than @supabase/supabase-js, which also bundles the database,
// storage, realtime and functions clients on every page.
import { AuthClient } from '@supabase/auth-js';
import { authClientOptions, authStorageKey, clearStoredSession } from '../lib/authSession.js';

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL || '';
const supabaseAnonKey = import.meta.env.VITE_SUPABASE_ANON_KEY || '';

const isValidUrl = (url) => {
  try {
    new URL(url);
    return true;
  } catch {
    return false;
  }
};

/*
 * End-to-end tests run a dedicated build with VITE_E2E_FAKE_SESSION=true so
 * the workspace can be exercised against mocked API routes without Google
 * sign-in. Vite replaces the flag at build time; production builds never set
 * it, so this branch is removed from the shipped bundle.
 */
// A test build can act as a named local user (scripts/dev_server.py accepts
// `local:<id>` tokens from loopback), so several test accounts can share one
// local server: set localStorage `ci-e2e-user` before the app loads.
const e2eUser = (() => {
  if (import.meta.env.VITE_E2E_FAKE_SESSION !== 'true') return null;
  try {
    const name = window.localStorage.getItem('ci-e2e-user');
    return name && /^[A-Za-z0-9_-]{1,64}$/.test(name) ? name : null;
  } catch {
    return null;
  }
})();
const E2E_SESSION = import.meta.env.VITE_E2E_FAKE_SESSION === 'true'
  ? {
    access_token: e2eUser ? `local:${e2eUser}` : 'e2e-access-token',
    token_type: 'bearer',
    expires_at: Math.floor(Date.now() / 1000) + 3600,
    user: {
      id: e2eUser || 'e2e-user',
      email: e2eUser ? `${e2eUser}@example.test` : 'tester@example.test',
      created_at: '2026-01-01T00:00:00Z',
      user_metadata: { full_name: e2eUser || 'E2E Tester' },
    },
  }
  : null;

const sessionClient = (session) => ({
  auth: {
    getSession: async () => ({ data: { session } }),
    onAuthStateChange: () => ({ data: { subscription: { unsubscribe: () => {} } } }),
    signInWithOAuth: async () => ({ error: session ? null : new Error('Supabase authentication is not configured.') }),
    signOut: async () => ({ error: null }),
  },
});

export const isSupabaseConfigured = Boolean(E2E_SESSION) || Boolean(supabaseUrl && supabaseAnonKey && isValidUrl(supabaseUrl));

// The client reads the page's URL once, while it is constructed here.
const authOnlyClient = (url, key) => ({
  auth: new AuthClient(authClientOptions(url, key, { pathname: window.location.pathname })),
});

export const supabase = E2E_SESSION
  ? sessionClient(E2E_SESSION)
  : isSupabaseConfigured
    ? authOnlyClient(supabaseUrl, supabaseAnonKey)
    : sessionClient(null);

/**
 * Remove the stored session from this browser, whatever the network does.
 * The test and unconfigured clients store none.
 */
export const forgetStoredSession = () => {
  if (E2E_SESSION || !isSupabaseConfigured) return;
  try {
    clearStoredSession(window.localStorage, authStorageKey(supabaseUrl));
  } catch {
    // Blocked storage holds no session.
  }
};
