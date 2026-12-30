import assert from 'node:assert/strict';
import test from 'node:test';
import { claimAccountData, forgetAccountData } from './accountData.js';
import { rememberedConversationKey } from './conversations.js';
import { pullRequestFor, rememberPullRequest } from './proposal.js';

const install = (t, values) => {
  const map = new Map(Object.entries(values));
  globalThis.window = {
    localStorage: {
      get length() { return map.size; },
      key: (index) => [...map.keys()][index] ?? null,
      getItem: (key) => (map.has(key) ? map.get(key) : null),
      setItem: (key, value) => { map.set(key, String(value)); },
      removeItem: (key) => { map.delete(key); },
    },
  };
  t.after(() => { delete globalThis.window; });
  return map;
};

const remembered = () => ({ 'ci-theme': 'dark', [rememberedConversationKey('ky')]: 'a'.repeat(32), [rememberedConversationKey('flask')]: 'b'.repeat(32) });

test('a reload by the same account keeps its data; another account finds none of it', (t) => {
  const map = install(t, remembered());
  claimAccountData('user-a');
  rememberPullRequest('p1', { pr_url: 'https://github.com/o/r/pull/1', pr_number: 1 }, 1);
  claimAccountData('user-a');
  assert.equal(map.has('ci-conversation:ky'), true);
  assert.equal(pullRequestFor('p1').pr_number, 1);

  claimAccountData('user-b');
  assert.deepEqual([...map], [['ci-theme', 'dark'], ['ci-account', 'user-b']]);
  assert.equal(pullRequestFor('p1'), null);
});

test('sign-out forgets the account and leaves preferences alone', (t) => {
  const map = install(t, { ...remembered(), 'ci-account': 'user-a', 'ci-pull-requests': '{}' });
  forgetAccountData();
  assert.deepEqual([...map], [['ci-theme', 'dark']]);
});

test('no storage is not an error', () => {
  assert.doesNotThrow(() => { claimAccountData('user-a'); claimAccountData(null); forgetAccountData(); });
});
