import { Check, Copy, Link2 } from 'lucide-react';
import { useState } from 'react';
import { errorMessage, revokeAnswerShare, shareAnswer } from '../../api/client';
import { toast } from '../../hooks/useToasts';
import { answerShareTarget, canShareAnswer, linkUrl } from '../../lib/sharing';
import Button from '../ui/Button';
import Modal from '../ui/Modal';

/**
 * "Share answer" under a finished reply: makes a read-only link to a copy of
 * the question, the answer and its citations. One link is made per answer:
 * while this reply stays on screen the button reopens that link instead of
 * making another. It can be revoked here or later from the account page.
 */
const ShareAnswerButton = ({ message, repo }) => {
  const [busy, setBusy] = useState(false);
  const [share, setShare] = useState(null);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState('');
  const [copied, setCopied] = useState(false);
  const [revoking, setRevoking] = useState(false);
  if (!repo || !canShareAnswer(message)) return null;

  // The link made for this exact answer, if there is one. The server keeps
  // only a hash of the link, so it cannot be fetched again: it is kept here.
  const current = share && share.messageId === message.id && share.content === message.content ? share : null;

  const show = async () => {
    setError('');
    setCopied(false);
    if (current) {
      setOpen(true);
      return;
    }
    setBusy(true);
    try {
      const target = answerShareTarget(message);
      const response = await shareAnswer(repo.repo_name, target.messageId, target.answer);
      setShare({
        ...response.data,
        url: linkUrl(response.data.path, window.location.origin),
        messageId: message.id,
        content: message.content,
      });
      setOpen(true);
    } catch (shareError) {
      toast.error('The answer could not be shared', { description: errorMessage(shareError, 'Try again in a moment.') });
    } finally {
      setBusy(false);
    }
  };

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(share.url);
      setError('');
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setError('Copy failed. Select the link and copy it yourself.');
    }
  };

  const revoke = async () => {
    setRevoking(true);
    setError('');
    try {
      await revokeAnswerShare(share.id);
      setShare(null);
      setOpen(false);
      toast('Stopped sharing the answer', { description: 'Its link no longer opens.' });
    } catch (revokeError) {
      setError(errorMessage(revokeError, 'Sharing could not be stopped. Try again.'));
    } finally {
      setRevoking(false);
    }
  };

  return (
    <>
      <Button size="xs" variant="ghost" icon={Link2} loading={busy} onClick={show} className="mt-2 text-ink-3" data-slot="share-answer">
        Share answer
      </Button>
      <Modal
        open={open && Boolean(share)}
        onClose={() => setOpen(false)}
        busy={revoking}
        size="sm"
        title="Share this answer"
        description="Anyone signed in with the link sees a read-only copy of the question, this answer and its sources, and the name on your account (not your email address). Later changes to your conversation do not change it."
        footer={(
          <>
            <Button key="stop" variant="danger-ghost" size="sm" className="mr-auto" loading={revoking} onClick={revoke}>Stop sharing</Button>
            <Button key="done" variant="secondary" size="sm" onClick={() => setOpen(false)}>Done</Button>
          </>
        )}
      >
        {share && (
          <div className="space-y-2">
            <label htmlFor={`answer-link-${share.id}`} className="text-[12.5px] font-medium text-ink-2">Answer link</label>
            <div className="flex gap-2">
              <input
                id={`answer-link-${share.id}`}
                readOnly
                value={share.url}
                onFocus={(event) => event.target.select()}
                className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-surface px-2.5 font-mono text-[12px] text-ink"
              />
              <Button size="sm" variant="primary" icon={copied ? Check : Copy} onClick={copy}>{copied ? 'Copied' : 'Copy link'}</Button>
            </div>
            <p className="text-[12.5px] leading-relaxed text-ink-3">Copy the link now: once you leave this conversation it cannot be shown again. You can stop sharing later from your account page.</p>
            {error && <p className="text-[12.5px] text-danger" role="alert">{error}</p>}
          </div>
        )}
      </Modal>
    </>
  );
};

export default ShareAnswerButton;
