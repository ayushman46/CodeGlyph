/*
 * What this browser remembers about the signed-in account's work: the last
 * open conversation per repository and the pull requests it opened. Another
 * account on the same browser must not find either. Preferences such as the
 * theme and the diff layout are not account data and stay.
 */
import { forgetConversations } from './conversations.js';
import { forgetPullRequests } from './pullRequests.js';
import { browserStorage } from './storage.js';

/** localStorage key naming the account the remembered data belongs to. */
const ACCOUNT_KEY = 'ci-account';

/** Forget the account's remembered data (sign-out, or another account signing in). */
export const forgetAccountData = () => {
  const storage = browserStorage();
  forgetConversations(storage);
  forgetPullRequests();
  try {
    storage?.removeItem(ACCOUNT_KEY);
  } catch {
    // Unavailable storage remembers nothing.
  }
};

/**
 * Record whose data this browser remembers. Data another account left (its
 * session ended while the app was closed) is forgotten first; a reload by
 * the same account keeps everything.
 */
export const claimAccountData = (userId) => {
  if (!userId) return;
  const storage = browserStorage();
  try {
    const owner = storage?.getItem(ACCOUNT_KEY);
    if (owner === userId) return;
    if (owner) forgetAccountData();
    storage?.setItem(ACCOUNT_KEY, userId);
  } catch {
    // Unavailable storage remembers nothing.
  }
};
