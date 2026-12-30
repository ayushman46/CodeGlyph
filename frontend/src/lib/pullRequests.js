/*
 * The pull requests opened from this browser, by proposal id, so the chat
 * card keeps showing them after a reload. Re-exported by proposal.js.
 */
import { browserStorage } from './storage.js';

const PR_KEY = 'ci-pull-requests';
const PR_LIMIT = 50;
let pullRequests = null;
const prListeners = new Set();

const loadPullRequests = () => {
  if (pullRequests) return pullRequests;
  pullRequests = {};
  try {
    const parsed = JSON.parse(browserStorage()?.getItem(PR_KEY) || '{}');
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) pullRequests = parsed;
  } catch {
    // Corrupt or unavailable storage starts empty.
  }
  return pullRequests;
};

/** Only GitHub https links are rendered as links. */
export const safeGithubUrl = (value) => {
  try {
    const url = new URL(String(value || ''));
    return url.protocol === 'https:' && (url.hostname === 'github.com' || url.hostname.endsWith('.github.com')) ? url.href : '';
  } catch {
    return '';
  }
};

/** The pull request already opened from a proposal (stable reference), or null. */
export const pullRequestFor = (proposalId) => (proposalId ? loadPullRequests()[proposalId] || null : null);

/** Remember the pull request opened from a proposal so the chat card shows it. */
export const rememberPullRequest = (proposalId, result, now = Date.now()) => {
  const url = safeGithubUrl(result?.pr_url);
  if (!proposalId || !url) return;
  const entry = {
    pr_url: url,
    pr_number: result.pr_number ?? null,
    // The repository the proposal belongs to, for its CI status.
    repo_name: typeof result.repo_name === 'string' ? result.repo_name : '',
    branch_name: result.branch_name || '',
    target_repo: result.target_repo || '',
    is_fork: Boolean(result.is_fork),
    created_at: now,
  };
  const entries = Object.entries({ ...loadPullRequests(), [proposalId]: entry })
    .sort((left, right) => (right[1]?.created_at || 0) - (left[1]?.created_at || 0))
    .slice(0, PR_LIMIT);
  pullRequests = Object.fromEntries(entries);
  try {
    browserStorage()?.setItem(PR_KEY, JSON.stringify(pullRequests));
  } catch {
    // Kept in memory for this session.
  }
  prListeners.forEach((listener) => listener());
};

export const subscribePullRequests = (listener) => {
  prListeners.add(listener);
  return () => prListeners.delete(listener);
};

/** Forget every remembered pull request (sign-out, or another account). */
export const forgetPullRequests = () => {
  pullRequests = {};
  try {
    browserStorage()?.removeItem(PR_KEY);
  } catch {
    // Unavailable storage remembers nothing.
  }
  prListeners.forEach((listener) => listener());
};
