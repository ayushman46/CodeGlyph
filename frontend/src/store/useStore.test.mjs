import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

// The real store, with its API modules replaced by calls the test settles.
const storePath = fileURLToPath(new URL('./useStore.js', import.meta.url));
const NAMES = [
  'cancelIndexing', 'continueAnswerRequest', 'deleteConversation', 'deleteRepository', 'getAccountUsage', 'getConversation',
  'getEditProposal', 'getGithubStatus', 'getRepos', 'getRepositoryFile', 'getRepositoryImpact', 'getRepositoryOverview',
  'getStatuses', 'ingestRepo', 'listConversations', 'queryRepo', 'reindexRepository', 'renameConversation', 'renameRepository',
  'restoreConversation', 'notifySignedOut', 'streamQuery',
];
const stubs = {
  client: `export class ApiError extends Error {}
export class StreamUnavailableError extends Error {}
export const errorMessage = (error, fallback) => fallback;
${NAMES.map((name) => `export const ${name} = (...args) => globalThis.storeApi.${name}(...args);`).join('\n')}`,
  supabase: 'export const forgetStoredSession = () => {}; export const isSupabaseConfigured = false; export const supabase = {};',
};
const bundle = await build({
  entryPoints: [storePath], bundle: true, write: false, format: 'esm', platform: 'node', logLevel: 'error',
  plugins: [{
    name: 'stub-api',
    setup(context) {
      context.onResolve({ filter: /\/api\/(client|supabase)$/ }, ({ path }) => ({ path: path.split('/').pop(), namespace: 'stub' }));
      context.onLoad({ filter: /.*/, namespace: 'stub' }, ({ path }) => ({ contents: stubs[path] }));
    },
  }],
});
const { default: useStore } = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].contents).toString('base64')}`);

const deferred = () => {
  let reject;
  const promise = new Promise((_, fail) => { reject = fail; });
  return { promise, reject };
};

test('a failed older page does not touch the conversation opened since', async () => {
  const older = deferred();
  globalThis.storeApi = { getConversation: () => older.promise };
  useStore.setState({
    selectedRepo: 'demo', conversation: { id: 'a' }, historyHasMore: true, historyCursor: 'c1', isLoadingOlder: false, historyError: '',
  });
  const loading = useStore.getState().loadOlderMessages();
  useStore.getState().startNewChat();
  // The conversation now open is loading an older page of its own.
  useStore.setState({ conversation: { id: 'b' }, isLoadingOlder: true });
  older.reject(new Error('offline'));
  await loading;
  assert.equal(useStore.getState().historyError, '');
  assert.equal(useStore.getState().isLoadingOlder, true);
});

test('a failed older page is reported in its own conversation', async () => {
  globalThis.storeApi = { getConversation: () => Promise.reject(new Error('offline')) };
  useStore.setState({
    selectedRepo: 'demo', conversation: { id: 'a' }, historyHasMore: true, historyCursor: 'c1', isLoadingOlder: false, historyError: '',
  });
  await useStore.getState().loadOlderMessages();
  assert.equal(useStore.getState().historyError, 'Earlier messages could not be loaded.');
  assert.equal(useStore.getState().isLoadingOlder, false);
});

test('a proposal that fails to load leaves the review opened since alone', async () => {
  const requests = { p1: deferred(), p2: deferred() };
  globalThis.storeApi = { getEditProposal: (id) => requests[id].promise };
  useStore.setState({ messages: [{ id: 'm1', proposal_id: 'p1' }, { id: 'm2', proposal_id: 'p2' }], review: null });
  const first = useStore.getState().openReview('m1');
  const second = useStore.getState().openReview('m2');
  requests.p1.reject(new Error('gone'));
  await first;
  assert.deepEqual([useStore.getState().review.messageId, useStore.getState().review.loading, useStore.getState().review.error], ['m2', true, '']);
  requests.p2.reject(new Error('gone'));
  await second;
  assert.equal(useStore.getState().review.error, 'This proposal could not be loaded.');
});
