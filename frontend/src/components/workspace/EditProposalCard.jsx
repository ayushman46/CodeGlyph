import {
  AlertTriangle, CircleSlash, Download, ExternalLink, FileDiff, GitPullRequest, RefreshCw,
} from 'lucide-react';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { buildToolChips } from '../../lib/ai/toolChips';
import { downloadText, proposalPatch, slugify } from '../../lib/patch';
import {
  ciStateLabel, ciStateTone, issueLabel, pullRequestFor, qualityNote, qualitySummary, safeGithubUrl, subscribePullRequests,
} from '../../lib/proposal';
import useArtifacts, {
  PROPOSAL_PANEL_ID, artifactCardId, proposalArtifactStatus, proposalArtifactSummary,
} from '../../store/useArtifacts';
import useStore from '../../store/useStore';
import { ArtifactCard } from '../ai/ArtifactPanel';
import { ToolChips } from '../ai/ToolChips';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import ProposalNotices, { RevisionNote, usePullRequestStatus } from './ProposalNotices';

/*
 * The code-change part of an Edit & PR answer:
 * - `ProposalToolChips`: the editor's run (its stored `tool_calls`, a failed
 *   validation as an error call) and one chip per changed file with the diff
 *   of its real hunks in a popover. Rendered above the answer text.
 * - `EditProposalCard` (default): the proposal it revises (if any), its
 *   warnings and "Tests not run" note, then an Artifact Card that opens the
 *   proposal in the Artifact Panel (useArtifacts), next to the review / pull
 *   request entry point and the .patch download.
 */

/**
 * An Edit & PR answer: live ones carry `workflow`, stored ones only `mode`
 * (or a proposal id from their code_edit call).
 *
 * @param {object} message
 */
export const isEditRun = (message) => message?.role === 'assistant' && (
  message.workflow === 'editing' || message.mode === 'editing' || Boolean(message.edit_suggestion || message.proposal_id)
);

const hasProposal = (message) => Boolean(message.edit_suggestion || message.proposal_id);

/** The one name of the review / pull request action (beside the card and in the panel). */
export const REVIEW_LABEL = 'Review & open PR';

/**
 * The run ended without a proposal: the editor explained why in the answer
 * ("I couldn't produce a safe patch …").
 *
 * @param {object} message
 */
const validationFailed = (message) => !message.streaming && message.mode === 'editing' && !hasProposal(message);

const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

/**
 * The card's note: "2 files · +2 −1", plus the quality gates ("· tests not
 * run · static checks passed", "· tests not run · 2 warnings", "· syntax
 * errors") when the proposal has them, plus "· Fixes #7" when the change
 * names an issue. The quality comes before the issue so a narrow card never
 * cuts off "tests not run". (Tool Chips above already say "N files changed".)
 */
export const describeProposal = (proposal) => {
  if (!proposal) return undefined;
  const files = proposal.files || [];
  const stats = proposal.stats || {};
  const count = Number.isFinite(stats.files) ? stats.files : files.length;
  const added = stats.additions ?? files.reduce((sum, file) => sum + (file.additions || 0), 0);
  const removed = stats.deletions ?? files.reduce((sum, file) => sum + (file.deletions || 0), 0);
  const issue = issueLabel(proposal);
  const quality = qualityNote(qualitySummary(proposal));
  return `${plural(count, 'file')} · +${added} −${removed}${quality ? ` · ${quality}` : ''}${issue ? ` · ${issue}` : ''}`;
};

// A check that warned or was skipped stays a finished step, with a quieter sign.
const OUTCOME_ICONS = {
  warn: <AlertTriangle className="text-warning" />,
  skipped: <CircleSlash />,
};

/** Why a finished run has no change (the card's error note). */
const errorNote = (message) => {
  if (message.mode === 'editing') return 'No safe patch was produced.';
  if (message.mode === 'retrieval_fallback') return 'The model was unavailable, so no change was written.';
  return undefined;
};

/**
 * The editor's tool calls and changed files as Tool Chips; nothing when the
 * run has neither (a stopped run, or a stored answer from an older server).
 *
 * @param {{ message: object, className?: string }} props
 */
export const ProposalToolChips = ({ message, className }) => {
  const proposal = message.edit_suggestion || null;
  const failure = validationFailed(message) ? message.content : null;
  const { summary, calls, changes } = useMemo(() => {
    const run = buildToolChips({ toolCalls: message.tool_calls, proposal, failure });
    return { ...run, calls: run.calls.map((call) => (OUTCOME_ICONS[call.outcome] ? { ...call, icon: OUTCOME_ICONS[call.outcome] } : call)) };
  }, [message.tool_calls, proposal, failure]);
  if (!calls.length && !changes.length) return null;
  return <ToolChips summary={summary} calls={calls} changes={changes} className={className} />;
};

/**
 * The pull request opened from this proposal (remembered in this browser):
 * its number, linked, and a CI badge loaded once the card is seen, with a
 * refresh button.
 *
 * @param {{ entry: object, repoName: string, visible: boolean }} props
 */
const PullRequestRow = ({ entry, repoName, visible }) => {
  const { data, error, loading, refresh } = usePullRequestStatus({ repoName, prNumber: entry.pr_number, enabled: visible });
  const label = data ? ciStateLabel(data.state) : error ? 'CI status unavailable' : 'Loading CI status';
  const url = safeGithubUrl(entry.pr_url);
  if (!url) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 text-[12.5px]" data-slot="proposal-pr">
      <a href={url} target="_blank" rel="noreferrer noopener" className="inline-flex items-center gap-1 font-medium text-accent hover:underline">
        <GitPullRequest className="h-3.5 w-3.5" aria-hidden="true" />
        {entry.pr_number ? `PR #${entry.pr_number}` : 'Pull request'}
        <ExternalLink className="h-3 w-3" aria-hidden="true" />
      </a>
      {(visible || data || error) && (
        <span title={error ? error.message : data?.summary || undefined}>
          <Badge tone={data ? ciStateTone(data.state) : 'neutral'} dot data-slot="proposal-ci">{label}</Badge>
        </span>
      )}
      <Button size="icon-sm" variant="ghost" aria-label="Refresh CI status" loading={loading} disabled={!visible} onClick={() => { void refresh(); }}>
        {!loading && <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />}
      </Button>
    </div>
  );
};

/**
 * Warnings, the Artifact Card for the proposal, and the review entry point.
 *
 * @param {{ message: object }} props
 */
const EditProposalCard = ({ message }) => {
  const openReview = useStore((state) => state.openReview);
  const loadProposal = useStore((state) => state.loadProposal);
  const selectedRepo = useStore((state) => state.selectedRepo);
  const isOpen = useArtifacts((state) => state.artifact?.kind === 'proposal' && state.artifact.messageId === message.id);
  const openProposal = useArtifacts((state) => state.openProposal);
  const closeArtifact = useArtifacts((state) => state.close);

  const proposal = message.edit_suggestion || null;
  const status = proposalArtifactStatus(message);
  const { title } = proposalArtifactSummary(message);
  const cardId = artifactCardId(message.id);
  const files = proposal?.files || [];
  const canDownload = files.length > 0 && files.every((file) => file.after != null);
  const reviewable = status === 'complete';
  const note = status === 'error' ? errorNote(message) : undefined;
  const proposalId = proposal?.id || message.proposal_id || '';
  const pullRequest = useSyncExternalStore(subscribePullRequests, () => pullRequestFor(proposalId));
  // Once a pull request exists, viewing it is the next step; reviewing again
  // (which would push a new branch) steps back to a secondary action.
  const prUrl = pullRequest ? safeGithubUrl(pullRequest.pr_url) : '';

  // A reply from history carries only its proposal's id. Load the proposal
  // once the reply comes into view, so its file chips and the card's note
  // are there without opening the panel (one request per proposal; a failed
  // load is tried again when the panel opens).
  const rootRef = useRef(null);
  const needsProposal = status === 'complete' && !proposal && Boolean(message.proposal_id);
  useEffect(() => {
    const node = rootRef.current;
    if (!needsProposal || !node) return undefined;
    const load = () => { loadProposal(message.id).catch(() => {}); };
    if (typeof IntersectionObserver !== 'function') {
      load();
      return undefined;
    }
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return;
      observer.disconnect();
      load();
    }, { rootMargin: '200px 0px' });
    observer.observe(node);
    return () => observer.disconnect();
  }, [needsProposal, message.id, loadProposal]);

  // The pull request's CI status is fetched once the card is seen.
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    const node = rootRef.current;
    if (!pullRequest || seen || !node) return undefined;
    if (typeof IntersectionObserver !== 'function') {
      setSeen(true);
      return undefined;
    }
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return;
      observer.disconnect();
      setSeen(true);
    }, { rootMargin: '200px 0px' });
    observer.observe(node);
    return () => observer.disconnect();
  }, [pullRequest, seen]);

  return (
    <div ref={rootRef} data-slot="proposal" className="mt-4 space-y-3">
      {proposal && <RevisionNote proposal={proposal} />}
      {proposal && <ProposalNotices proposal={proposal} />}
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-0 max-w-sm flex-1 basis-64">
          <ArtifactCard
            id={cardId}
            title={title}
            description={describeProposal(proposal)}
            status={status}
            isOpen={isOpen}
            icon={<FileDiff />}
            labels={note ? { error: note } : undefined}
            aria-controls={isOpen ? PROPOSAL_PANEL_ID : undefined}
            // Pressing the card of the open panel closes it (aria-expanded).
            onClick={() => (isOpen ? closeArtifact() : openProposal(message.id, cardId))}
          />
        </div>
        {reviewable && (
          <div className="flex flex-wrap items-center gap-2">
            {prUrl && (
              <Button
                size="sm"
                variant="primary"
                icon={GitPullRequest}
                iconRight={ExternalLink}
                href={prUrl}
                target="_blank"
                rel="noreferrer noopener"
                data-slot="proposal-view-pr"
              >
                {pullRequest.pr_number ? `View PR #${pullRequest.pr_number}` : 'View pull request'}
              </Button>
            )}
            <Button
              size="sm"
              variant={prUrl ? 'secondary' : 'primary'}
              icon={prUrl ? undefined : GitPullRequest}
              onClick={() => openReview(message.id)}
            >
              {prUrl ? 'Review again' : REVIEW_LABEL}
            </Button>
            {canDownload && (
              <Button
                size="sm"
                variant="ghost"
                icon={Download}
                onClick={() => downloadText(`${slugify(selectedRepo)}-${slugify(proposal.title)}.patch`, proposalPatch(proposal))}
              >
                .patch
              </Button>
            )}
          </div>
        )}
      </div>
      {/* Keyed by its pull request: a second push must not show the first one's CI status. */}
      {pullRequest && <PullRequestRow key={pullRequest.pr_url} entry={pullRequest} repoName={pullRequest.repo_name || selectedRepo} visible={seen} />}
    </div>
  );
};

export default EditProposalCard;
