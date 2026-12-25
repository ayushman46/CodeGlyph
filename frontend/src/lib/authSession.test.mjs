import assert from 'node:assert/strict';
import test from 'node:test';
import { AuthClient } from '@supabase/auth-js';
import { authClientOptions, authStorageKey, clearStoredSession, endSession } from './authSession.js';

/*
 * These run the installed auth client with a stub fetch and storage, so an
 * upgrade that changes its sign-out or callback behaviour fails here.
 */

const URL_BASE = 'https://abcd.supabase.co';
const KEY = 'sb-abcd-auth-token';
const LIMITS = { read: 200, api: 50, revoke: 50, announce: 200 };

const session = (user, token) => ({
  access_token: token, refresh_token: `refresh-${token}`, token_type: 'bearer', expires_in: 3600,
  expires_at: Math.floor(Date.now() / 1000) + 3600, user: { id: user },
});

const memoryStorage = (values = {}) => {
  const map = new Map(Object.entries(values));
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => { map.set(key, String(value)); },
    removeItem: (key) => { map.delete(key); },
    keys: () => [...map.keys()],
  };
};

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

const client = ({ storage, fetch, pathname }) => new AuthClient({
  ...authClientOptions(URL_BASE, 'anon', { pathname }), autoRefreshToken: false, storage, fetch,
});

/** Run with the globals the client uses to recognise a browser page at `href`. */
const onPage = async (href, run) => {
  const names = ['window', 'document', 'BroadcastChannel'];
  const saved = names.map((name) => Object.getOwnPropertyDescriptor(globalThis, name));
  const define = (name, value) => Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  const location = new URL(href);
  define('window', {
    location, history: { state: null, replaceState: (_state, _title, next) => { location.href = next; } }, addEventListener: () => {}, removeEventListener: () => {},
  });
  define('document', { visibilityState: 'visible' });
  define('BroadcastChannel', undefined);
  try {
    return await run(location);
  } finally {
    names.forEach((name, index) => {
      if (saved[index]) Object.defineProperty(globalThis, name, saved[index]);
      else delete globalThis[name];
    });
  }
};

test('the client keeps the storage key of saved sessions and uses PKCE', () => {
  assert.equal(authStorageKey(URL_BASE), KEY);
  assert.equal(authStorageKey(`${URL_BASE}/`), KEY);
  const options = authClientOptions(URL_BASE, 'anon', { pathname: '/pricing' });
  assert.equal(options.url, 'https://abcd.supabase.co/auth/v1');
  assert.equal(options.storageKey, KEY);
  assert.deepEqual(options.headers, { Authorization: 'Bearer anon', apikey: 'anon' });
  assert.equal(options.persistSession, true);
  assert.equal(options.flowType, 'pkce');
  assert.equal(options.detectSessionInUrl, true);
  assert.equal(authClientOptions(URL_BASE, 'anon', { pathname: '/github/callback' }).detectSessionInUrl, false);
  assert.equal(authClientOptions(URL_BASE, 'anon', { pathname: '/github/callback/' }).detectSessionInUrl, false);
});

test('tokens in a link never replace the session of the visitor', async () => {
  for (const stored of [{ [KEY]: JSON.stringify(session('victim', 'v')) }, {}]) {
    const storage = memoryStorage(stored);
    const requests = [];
    const fetch = async (url) => { requests.push(String(url)); return json({ id: 'attacker' }); };
    const link = 'https://app.example/pricing#access_token=evil&refresh_token=evil-r&expires_in=3600&token_type=bearer';
    const user = await onPage(link, async () => {
      const auth = client({ storage, fetch, pathname: '/pricing' });
      return (await auth.getSession()).data.session?.user.id ?? null;
    });
    assert.equal(user, stored[KEY] ? 'victim' : null);
    assert.deepEqual(requests, []);
  }
});

test('Google sign-in: a returned code is exchanged with the verifier of this browser, and only then', async () => {
  const storage = memoryStorage();
  const bodies = [];
  const fetch = async (url, init) => {
    assert.match(String(url), /\/auth\/v1\/token\?grant_type=pkce$/);
    bodies.push(JSON.parse(init.body));
    return json(session('me', 'fresh'));
  };
  // A code this browser did not ask for is ignored.
  await onPage('https://app.example/?code=foreign', async () => {
    assert.equal((await client({ storage, fetch, pathname: '/' }).getSession()).data.session, null);
  });
  assert.equal(bodies.length, 0);

  const started = await onPage('https://app.example/invite/x', () => client({ storage, fetch, pathname: '/invite/x' })
    .signInWithOAuth({ provider: 'google', options: { redirectTo: 'https://app.example', skipBrowserRedirect: true } }));
  const authorize = new URL(started.data.url);
  assert.equal(authorize.searchParams.get('redirect_to'), 'https://app.example');
  assert.ok(authorize.searchParams.get('code_challenge'));

  await onPage('https://app.example/?code=mine', async (location) => {
    const { data } = await client({ storage, fetch, pathname: '/' }).getSession();
    assert.equal(data.session.user.id, 'me');
    assert.equal(location.search, '', 'the code leaves the address bar');
  });
  assert.equal(bodies.length, 1);
  assert.equal(bodies[0].auth_code, 'mine');
  assert.ok(bodies[0].code_verifier);
  assert.deepEqual(storage.keys(), [KEY]);
});

test('the code on the GitHub callback page is never sent to Supabase', async () => {
  const stored = { [KEY]: JSON.stringify(session('me', 'a')), [`${KEY}-code-verifier`]: JSON.stringify('left-over') };
  const storage = memoryStorage(stored);
  const requests = [];
  const fetch = async (url) => { requests.push(String(url)); return json({}, 400); };
  await onPage('https://app.example/github/callback#code=github-code&state=s', async () => {
    const { data } = await client({ storage, fetch, pathname: '/github/callback' }).getSession();
    assert.equal(data.session.user.id, 'me');
  });
  assert.deepEqual(requests, []);
});

test('sign-out removes the stored session however the revoke request ends', async () => {
  const outcomes = {
    success: async () => new Response(null, { status: 204 }),
    'already revoked': async () => json({ code: 'session_not_found', message: 'gone' }, 403),
    offline: async () => { throw new TypeError('fetch failed'); },
    'rate limited': async () => json({ message: 'slow down' }, 429),
    'server error': async () => json({ message: 'down' }, 500),
    'no answer': () => new Promise(() => {}),
  };
  for (const [name, fetch] of Object.entries(outcomes)) {
    const storage = memoryStorage({
      [KEY]: JSON.stringify(session('me', 'a')), [`${KEY}-code-verifier`]: '"v"', [`${KEY}-user`]: '{}', 'ci-theme': 'dark',
    });
    const calls = [];
    const auth = client({ storage, fetch: (url, init) => { calls.push(`${init.method} ${url}`); return fetch(); } });
    const events = [];
    auth.onAuthStateChange((event) => { events.push(event); });
    await endSession({
      auth,
      forgetStored: () => clearStoredSession(storage, KEY),
      notifyApi: async (token) => { calls.push(`api ${token}`); },
      limits: LIMITS,
    });
    assert.deepEqual(storage.keys(), ['ci-theme'], name);
    assert.equal((await auth.getSession()).data.session, null, name);
    assert.ok(events.includes('SIGNED_OUT'), `${name}: other tabs and the app are told`);
    // The API verifies the token, so it is asked before the token is revoked.
    assert.deepEqual(calls, ['api a', 'POST https://abcd.supabase.co/auth/v1/logout?scope=global'], name);
  }
});

test('the stored session is gone before any request, and a failing or silent API cannot hold sign-out up', async () => {
  for (const answer of [() => Promise.reject(new Error('down')), () => new Promise(() => {})]) {
    const storage = memoryStorage({ [KEY]: JSON.stringify(session('me', 'a')) });
    let revoked = 0;
    let keysWhenAsked = null;
    await endSession({
      auth: client({ storage, fetch: async () => { revoked += 1; return new Response(null, { status: 204 }); } }),
      forgetStored: () => clearStoredSession(storage, KEY),
      notifyApi: () => { keysWhenAsked = storage.keys(); return answer(); },
      limits: LIMITS,
    });
    assert.deepEqual(keysWhenAsked, []);
    assert.equal(revoked, 1);
  }
});

test('sign-out also works without a readable session, blocked storage, or an admin API', async () => {
  let forgotten = 0;
  let signedOut = 0;
  const auth = {
    getSession: async () => { throw new Error('unreadable'); },
    signOut: async () => { signedOut += 1; return { error: null }; },
  };
  const notifyApi = () => assert.fail('there is no token to send');
  await endSession({ auth, forgetStored: () => { forgotten += 1; }, notifyApi, limits: LIMITS });
  assert.ok(forgotten >= 1);
  assert.equal(signedOut, 1);
  // The end-to-end tests' stand-in client has a session but no admin API.
  await endSession({
    auth: { ...auth, getSession: async () => ({ data: { session: { access_token: 'e2e' } } }) }, forgetStored: () => {}, notifyApi: async () => {}, limits: LIMITS,
  });
  assert.equal(signedOut, 2);
  assert.doesNotThrow(() => clearStoredSession({ removeItem: () => { throw new Error('blocked'); } }, KEY));
});
