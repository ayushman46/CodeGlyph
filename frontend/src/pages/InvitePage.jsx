import { ArrowRight, FolderGit2, Link2Off, RotateCcw, Users, WifiOff } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { acceptInvite, errorMessage, previewInvite } from '../api/client';
import GoogleSignInButton from '../components/GoogleSignInButton';
import Badge from '../components/ui/Badge';
import Button from '../components/ui/Button';
import useDocumentTitle from '../hooks/useDocumentTitle';
import { toast } from '../hooks/useToasts';
import { ROLE_DESCRIPTIONS, ROLE_LABELS, formatDate, inviteProblem, isTransientFailure } from '../lib/sharing';
import useStore from '../store/useStore';

const repoPath = (name) => `/app/r/${encodeURIComponent(name)}`;

const Shell = ({ children }) => (
  <main id="main" className="content-shell flex min-h-[calc(100dvh-3.5rem)] items-center justify-center py-16">
    <div className="w-full max-w-md rounded-3xl border border-line bg-surface p-6 shadow-[var(--shadow-soft)] sm:p-8">{children}</div>
  </main>
);

/* `onRetry` is passed only for a failure that may pass on a second try (no answer, 5xx): the link itself may be fine. */
const Problem = ({ problem, onRetry }) => {
  const Icon = onRetry ? WifiOff : Link2Off;
  return (
    <Shell>
      <div role="alert">
        <span className="flex h-11 w-11 items-center justify-center rounded-xl bg-surface-2 text-ink-3"><Icon className="h-5 w-5" aria-hidden="true" /></span>
        <h1 className="section-title mt-4 text-2xl text-ink">{problem.title}</h1>
        <p className="mt-2 text-sm leading-relaxed text-ink-2">{problem.detail}</p>
      </div>
      <div className="mt-6 flex flex-col gap-2 sm:flex-row">
        {onRetry && <Button variant="primary" size="sm" icon={RotateCcw} onClick={onRetry}>Try again</Button>}
        <Button variant="secondary" size="sm" icon={FolderGit2} to="/app">Go to your workspace</Button>
      </div>
    </Shell>
  );
};

/* The invite endpoints need a session, so a signed-out visitor is told what the link is and how to open it. */
const SignedOut = () => (
  <Shell>
    <span className="flex h-11 w-11 items-center justify-center rounded-xl bg-accent-soft text-accent-strong"><Users className="h-5 w-5" aria-hidden="true" /></span>
    <p className="eyebrow mt-5">Invitation</p>
    <h1 className="section-title mt-2 text-[1.75rem] text-ink">Sign in to open this invitation</h1>
    <p className="mt-3 text-sm leading-relaxed text-ink-2">
      This link invites you to a repository on CodeGlyph. Sign in with Google and you come back to this page, where you can see the repository, who shared it and your role before you join.
    </p>
    <GoogleSignInButton className="mt-6 w-full sm:w-auto" />
  </Shell>
);

/**
 * /invite/<token>: what the link shares (repository, who shared it, the
 * role) and a Join button. The repository then opens in the workspace.
 */
const InvitePage = () => {
  const { token = '' } = useParams();
  const navigate = useNavigate();
  const fetchRepos = useStore((state) => state.fetchRepos);
  const user = useStore((state) => state.user);
  const userId = user?.id;
  const signedIn = Boolean(user);
  const [invite, setInvite] = useState(null);
  const [problem, setProblem] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [joining, setJoining] = useState(false);
  const [joinError, setJoinError] = useState('');
  useDocumentTitle(invite ? `Join ${invite.repository}` : 'Invitation');

  useEffect(() => {
    let active = true;
    setInvite(null);
    setProblem(null);
    // Signed out: the sign-in card is shown instead; this runs again once there is a user.
    if (!signedIn) return undefined;
    previewInvite(token)
      .then((response) => { if (active) setInvite(response.data); })
      .catch((error) => {
        if (!active) return;
        if (isTransientFailure(error)) {
          // The link may be fine: say the page did not load and offer another try.
          setProblem({
            retry: true,
            title: 'This invitation didn’t load',
            // A 5xx body is not written for readers; a 408/429 or a failed request has its own reason.
            detail: error?.response?.status >= 500
              ? 'The server had a problem answering. Try again in a few seconds.'
              : errorMessage(error, error?.response
                ? 'The server is busy right now. Try again in a few seconds.'
                : 'The server could not be reached. Check your connection and try again.'),
          });
          return;
        }
        const detail = typeof error?.response?.data?.detail === 'string' ? error.response.data.detail : '';
        setProblem(inviteProblem(error?.response?.status || 0, error?.response?.headers?.['x-error-code'], detail));
      });
    return () => { active = false; };
  }, [token, signedIn, userId, attempt]);

  const join = async () => {
    setJoining(true);
    setJoinError('');
    try {
      const response = await acceptInvite(token);
      await fetchRepos();
      toast.success(`You joined ${response.data.repo_name}`, { description: 'It is in your sidebar under Shared with you.' });
      navigate(repoPath(response.data.repo_name), { replace: true });
    } catch (error) {
      const code = error?.response?.headers?.['x-error-code'];
      if (code) setProblem(inviteProblem(error.response.status, code, error.response.data?.detail));
      else setJoinError(errorMessage(error, 'You could not join right now. Try again.'));
    } finally {
      setJoining(false);
    }
  };

  if (!signedIn) return <SignedOut />;
  if (problem) return <Problem problem={problem} onRetry={problem.retry ? () => setAttempt((count) => count + 1) : undefined} />;
  if (!invite) {
    return (
      <Shell>
        <div role="status" aria-label="Loading the invitation">
          <div className="skeleton h-11 w-11 rounded-xl" />
          <div className="skeleton mt-4 h-6 w-2/3" />
          <div className="skeleton mt-3 h-4 w-full" />
          <div className="skeleton mt-6 h-10 w-full rounded-xl" />
        </div>
      </Shell>
    );
  }
  if (invite.status === 'removed') {
    return <Problem problem={inviteProblem(403, 'share_removed', `${invite.owner_label || 'The owner'} removed your access to ${invite.repository} after this link was created. Ask them for a new link.`)} />;
  }

  const hasAccess = invite.status === 'owner' || invite.status === 'member';
  const shownRole = invite.status === 'member' && invite.access_role ? invite.access_role : invite.role;
  return (
    <Shell>
      <span className="flex h-11 w-11 items-center justify-center rounded-xl bg-accent-soft text-accent-strong"><Users className="h-5 w-5" aria-hidden="true" /></span>
      <p className="eyebrow mt-5">Invitation</p>
      <h1 className="section-title mt-2 text-[1.75rem] text-ink [overflow-wrap:anywhere]">
        {hasAccess ? `You already have ${invite.repository}` : `Join ${invite.repository}`}
      </h1>
      <dl className="mt-4 space-y-2 text-[13.5px]">
        {invite.full_name && (
          <div className="flex gap-2"><dt className="w-24 shrink-0 text-ink-3">Repository</dt><dd className="min-w-0 truncate font-mono text-ink">{invite.full_name}</dd></div>
        )}
        <div className="flex gap-2"><dt className="w-24 shrink-0 text-ink-3">Shared by</dt><dd className="min-w-0 truncate text-ink">{invite.owner_label || 'A teammate'}</dd></div>
        {/* Someone who already has access sees their role, not the link's (they differed after a role change). */}
        <div className="flex items-center gap-2">
          <dt className="w-24 shrink-0 text-ink-3">{hasAccess ? 'Your access' : 'Access'}</dt>
          <dd>
            {invite.status === 'owner'
              ? <Badge tone="accent">Owner</Badge>
              : <Badge tone={shownRole === 'editor' ? 'accent' : 'neutral'}>{ROLE_LABELS[shownRole]}</Badge>}
          </dd>
        </div>
      </dl>
      {hasAccess ? (
        <p className="mt-4 text-sm leading-relaxed text-ink-2">
          {invite.status === 'owner'
            ? 'You own this repository, so there is nothing to join.'
            : `You joined earlier as ${invite.access_role === 'editor' ? 'an editor' : 'a viewer'}. Your role stays as the owner set it.`}
        </p>
      ) : (
        <p className="mt-4 text-sm leading-relaxed text-ink-2">
          {ROLE_DESCRIPTIONS[invite.role]} You ask questions using {invite.owner_label ? `${invite.owner_label}’s` : 'their'} index, so nothing is indexed again and nothing counts toward your storage. Your conversations stay private to you.
        </p>
      )}
      {!hasAccess && invite.role_kept && (
        <p className="mt-3 text-[13px] leading-relaxed text-ink-3">
          You were a member before, and {invite.owner_label || 'the owner'} changed your role after this link was made, so you rejoin as {invite.role === 'editor' ? 'an editor' : 'a viewer'}.
        </p>
      )}
      {joinError && <p className="mt-4 rounded-xl bg-danger-soft px-3 py-2.5 text-[13px] text-danger" role="alert">{joinError}</p>}
      <div className="mt-6 flex flex-col gap-2 sm:flex-row">
        {hasAccess ? (
          <Button variant="primary" size="md" iconRight={ArrowRight} to={repoPath(invite.repo_name)} className="w-full sm:w-auto">Open {invite.repo_name}</Button>
        ) : (
          <Button variant="primary" size="md" loading={joining} onClick={join} className="w-full sm:w-auto">Join</Button>
        )}
        <Button variant="ghost" size="md" to="/app" className="w-full sm:w-auto">Not now</Button>
      </div>
      {!hasAccess && invite.expires_at && (
        <p className="mt-4 text-[12px] text-ink-3">This link works until {formatDate(invite.expires_at)}.</p>
      )}
    </Shell>
  );
};

export default InvitePage;
