/*
 * Sign-in and sign-out rules of the Supabase auth client, kept apart from
 * api/supabase.js (which reads the build's environment) so they can be
 * tested against the installed client (authSession.test.mjs).
 */

/** The key supabase-js stores a project's session under. Changing it would sign everyone out. */
export const authStorageKey = (url) => `sb-${new URL(url).hostname.split('.')[0]}-auth-token`;

/** The page GitHub returns to. Its `#code=…&state=…` belongs to GitHub, not to Supabase. */
const GITHUB_CALLBACK_PATH = '/github/callback';

/**
 * Options for the auth client: createClient()'s URL, headers and storage key,
 * so saved sessions keep working, with two deliberate differences.
 *
 * - PKCE instead of the implicit flow. The implicit flow accepts any tokens
 *   in the URL fragment, so a link could sign a visitor into the account of
 *   whoever made it. With PKCE only a code requested by this browser (it
 *   holds the matching verifier) becomes a session.
 * - The GitHub callback page is never read as a Supabase callback. With a
 *   verifier left over from an abandoned Google sign-in, the client would
 *   send GitHub's code to Supabase. This has to be a boolean: the client
 *   does not consult the function form for PKCE codes.
 */
export const authClientOptions = (url, key, { pathname = '/' } = {}) => {
  const base = new URL(url.endsWith('/') ? url : `${url}/`);
  return {
    url: new URL('auth/v1', base).href,
    headers: { Authorization: `Bearer ${key}`, apikey: key },
    storageKey: authStorageKey(base),
    autoRefreshToken: true,
    persistSession: true,
    detectSessionInUrl: pathname.replace(/\/+$/, '') !== GITHUB_CALLBACK_PATH,
    flowType: 'pkce',
  };
};

/** Remove a stored session, without the network and without ever throwing. */
export const clearStoredSession = (storage, key) => {
  for (const name of [key, `${key}-code-verifier`, `${key}-user`]) {
    try {
      storage.removeItem(name);
    } catch {
      // Unavailable storage holds no session to remove.
    }
  }
};

/** The promise's value, or undefined when it fails or takes longer than `ms`. */
const settleWithin = async (start, ms) => {
  let timer;
  try {
    return await Promise.race([
      start(),
      new Promise((resolve) => { timer = setTimeout(resolve, ms); }),
    ]);
  } catch {
    return undefined;
  } finally {
    clearTimeout(timer);
  }
};

const LIMITS = { read: 2000, api: 2000, revoke: 4000, announce: 1000 };

/**
 * Sign out. The stored session goes first and unconditionally: the client's
 * own signOut() keeps it whenever the revoke request fails (offline, timeout,
 * 429, 5xx; scope 'local' makes the same request), which would sign the next
 * person at this browser back in. Never throws, and never waits long.
 *
 * @param {object} options
 * @param {object} options.auth the auth client
 * @param {() => void} options.forgetStored removes the stored session
 * @param {(accessToken: string) => Promise<void>} options.notifyApi asks the
 *   API to revoke the user's sessions and drop the ones it has cached
 */
export const endSession = async ({ auth, forgetStored, notifyApi, limits = LIMITS }) => {
  const read = await settleWithin(() => auth.getSession(), limits.read);
  const accessToken = read?.data?.session?.access_token || null;
  forgetStored();
  if (accessToken) {
    // The API first: it has to verify the token before it can drop the
    // user's cached sessions, and a revoked token no longer verifies.
    await settleWithin(() => notifyApi(accessToken), limits.api);
    // Then Supabase directly, in case the API is asleep or unreachable.
    // Harmless when the API has already revoked the session.
    await settleWithin(async () => auth.admin?.signOut(accessToken, 'global'), limits.revoke);
  }
  // With nothing stored signOut() makes no request: it announces SIGNED_OUT
  // to this and other tabs and discards a token refresh still in flight.
  forgetStored();
  await settleWithin(() => auth.signOut(), limits.announce);
};
