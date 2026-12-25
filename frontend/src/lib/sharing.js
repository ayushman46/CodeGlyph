/*
 * Shared repositories: roles, what each role may do, and the words the UI
 * uses for them. The server enforces every rule here (api/repository_state);
 * the UI only explains it and hides controls that would be refused.
 */

export const ROLE_LABELS = { owner: 'Owner', editor: 'Editor', viewer: 'Viewer' };

export const ROLE_DESCRIPTIONS = {
  viewer: 'Can ask questions, search the code and browse files.',
  editor: 'Can also use Edit & PR to propose changes and open pull requests with their own GitHub account.',
};

/** The selectable roles for an invite or a member, least access first. */
export const MEMBER_ROLES = ['viewer', 'editor'];

/** How long a new invite link works, in days. */
export const EXPIRY_OPTIONS = [
  { days: 1, label: '1 day' },
  { days: 7, label: '7 days' },
  { days: 30, label: '30 days' },
];

/** The caller's role for a repository from the list API (older servers: owner). */
export const roleOf = (repo) => (repo?.access_role && ROLE_LABELS[repo.access_role] ? repo.access_role : 'owner');

export const isShared = (repo) => roleOf(repo) !== 'owner';

export const canEdit = (repo) => roleOf(repo) !== 'viewer';

/** Rename, re-index, stop indexing, delete and share are the owner's alone. */
export const canManage = (repo) => roleOf(repo) === 'owner';

/** Who shared the repository, for a member; '' for the owner. */
export const ownerName = (repo) => (isShared(repo) ? String(repo?.owner_label || 'its owner') : '');

/** Why Edit & PR is unavailable (a viewer), or '' when it is available. */
export const editBlockedReason = (repo) => (canEdit(repo)
  ? ''
  : `You have view access to this shared repository, so Edit & PR is off. Ask ${ownerName(repo)} for editor access to propose changes.`);

/** Repositories you own (in list order) and the ones shared with you. */
export const splitRepos = (repos = []) => {
  const owned = [];
  const shared = [];
  repos.forEach((repo) => (isShared(repo) ? shared : owned).push(repo));
  return { owned, shared };
};

/** One line describing a member's access, e.g. "Viewer · shared by ann@example.com". */
export const sharedLine = (repo) => `${ROLE_LABELS[roleOf(repo)]} · shared by ${ownerName(repo)}`;

/** "Shared with 2 people" for an owner's repository, '' when it isn't shared. */
export const membersLine = (repo) => {
  const count = Math.max(0, Number(repo?.member_count) || 0);
  if (!count) return '';
  return `Shared with ${count} ${count === 1 ? 'person' : 'people'}`;
};

/** The full URL for a server path such as "/invite/<token>" or "/shared/answer/<token>". */
export const linkUrl = (path, origin = '') => `${String(origin).replace(/\/$/, '')}${path?.startsWith('/') ? path : `/${path || ''}`}`;

const DAY = 86_400_000;
const HOUR = 3_600_000;

// Replies that are not an answer worth sending to someone.
const UNSHAREABLE_MODES = new Set(['error', 'greeting', 'editing_guidance', 'editing']);

/** Whether a finished reply can be shared as a read-only link. */
export const canShareAnswer = (message) => Boolean(
  message && message.role === 'assistant' && !message.streaming && String(message.content || '').trim()
  && !message.error && !message.stopped && !message.interrupted && !UNSHAREABLE_MODES.has(message.mode),
);

/**
 * How the server finds the answer to share: by its stored id. `message_id`
 * differs from the page's own `id` when the server said where a new answer
 * was saved (null: it was not). The text is then left out, because the same
 * text may be saved in another, private conversation.
 */
export const answerShareTarget = (message) => (message.message_id !== undefined && message.message_id !== message.id
  ? { messageId: message.message_id || '', answer: '' }
  : { messageId: message.id, answer: message.content });

/** "source/retry.ts:1–3" for a citation (one line: "source/retry.ts:7"). */
export const citationLabel = (citation) => {
  const start = Number(citation?.start_line) || 0;
  const end = Number(citation?.end_line) || start;
  if (!start) return String(citation?.file_path || '');
  return `${citation.file_path}:${start}${end > start ? `–${end}` : ''}`;
};

/** "Expires in 7 days", "Expires in 5 hours", "Expires in under an hour" or "Expired". */
export const expiryLabel = (expiresAt, now = Date.now()) => {
  const time = new Date(expiresAt).getTime();
  if (Number.isNaN(time)) return '';
  const left = time - now;
  if (left <= 0) return 'Expired';
  if (left < HOUR) return 'Expires in under an hour';
  if (left < DAY) {
    const hours = Math.round(left / HOUR);
    return `Expires in ${hours} hour${hours === 1 ? '' : 's'}`;
  }
  const days = Math.round(left / DAY);
  return `Expires in ${days} day${days === 1 ? '' : 's'}`;
};

/** "9 Nov 2026" in the reader's locale. */
export const formatDate = (iso, locale = undefined) => {
  const time = new Date(iso);
  if (Number.isNaN(time.getTime())) return '';
  return time.toLocaleDateString(locale, { day: 'numeric', month: 'short', year: 'numeric' });
};

/** What an invite link lets someone do, in one sentence. */
export const inviteSentence = (role, expiresAt, locale = undefined) => {
  const date = formatDate(expiresAt, locale);
  const who = role === 'editor' ? 'an editor' : 'a viewer';
  return `Anyone signed in with this link can join as ${who}${date ? ` until ${date}` : ''}.`;
};

/**
 * The still-active invite link a member joined with, or null. Removing or
 * demoting a member does not switch that link off: it keeps working for
 * anyone who has it (another account included) until it expires or is revoked,
 * so the owner has to be told and offered the revoke.
 */
export const inviteJoinedWith = (invites, userId) => {
  if (!userId) return null;
  return (invites || []).find((invite) => (invite?.joined_by || []).some((person) => person?.user_id === userId)) || null;
};

/** The question in the confirm row before a member is removed. */
export const removeConfirmText = (label, invite = null) => (invite
  ? `Remove ${label}? They lose access right away, but the invite link ending …${invite.token_hint} they joined with still works for anyone who has it.`
  : `Remove ${label}? They lose access right away.`);

/** What the owner is told after removing a member. */
export const removedDescription = (repoName, invite = null) => (invite
  ? `They can no longer open ${repoName} with that account. The invite link ending …${invite.token_hint} they joined with still works for anyone who has it.`
  : `They can no longer open ${repoName}.`);

/**
 * Whether an editor link outlives a demotion: an editor made a viewer joined
 * with an editor link that is still active, so the link still lets in editors.
 */
export const linkOutlivesDemotion = (member, nextRole, invite) => Boolean(
  invite && invite.role === 'editor' && member?.role === 'editor' && nextRole === 'viewer',
);

/** What the owner is told after such a demotion. */
export const demotedDescription = (invite) => `The editor invite link ending …${invite.token_hint} they joined with still works: anyone who has it can join as an editor.`;

/**
 * The title and next step for an invite link the server refused, from the
 * response status and its X-Error-Code header.
 */
const plain = (text) => text.replace(/[’']/g, "'").toLowerCase();

/**
 * A server message shown under `title`. The message stands alone for API
 * clients, so it may start with the title; under that heading the sentence
 * would only repeat it, so it is dropped (and `fallback` used if nothing is left).
 */
export const detailUnder = (title, detail, fallback = '') => {
  const text = String(detail || '').trim();
  const first = text.match(/^[^.]*\.\s*/)?.[0] || '';
  const rest = first && plain(first).startsWith(plain(title)) ? text.slice(first.length) : text;
  return rest || fallback;
};

/**
 * Whether a failed request is worth trying again as it is: the server never
 * answered (offline, timeout, waking up), or it answered 5xx, 408 or 429.
 * A refusal the server explained with an X-Error-Code, and any other 4xx,
 * is final: asking again gives the same answer.
 */
export const isTransientFailure = (error) => {
  const response = error?.response;
  if (!response) return true;
  if (response.headers?.['x-error-code']) return false;
  const status = Number(response.status) || 0;
  return status >= 500 || status === 408 || status === 429;
};

export const inviteProblem = (status, code, detail = '') => {
  const problem = (title, fallback) => ({ title, detail: detailUnder(title, detail, fallback) });
  if (code === 'invite_expired') return problem('This invite link has expired', 'Ask the person who shared it for a new link.');
  if (code === 'invite_revoked') return problem('This invite link was revoked', 'Ask the person who shared it for a new link.');
  if (code === 'share_removed') return problem('Your access was removed', 'Ask the owner for a new invite link if you still need this repository.');
  if (status === 404 || code === 'invite_invalid') {
    return problem('This invite link isn’t valid', 'Check that you copied the whole link, or ask for a new one.');
  }
  return problem('This invite couldn’t be opened', 'Check your connection and try again.');
};
