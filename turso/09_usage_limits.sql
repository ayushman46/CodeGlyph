-- Additive migration for daily usage limits and proposal retention.
-- The backend applies this automatically at startup (AUTO_MIGRATE=true).
-- Manual alternative: turso db shell YOUR_DATABASE < turso/09_usage_limits.sql
--
-- The backend works without these tables (it logs a warning, applies no daily
-- limit and removes no proposals), so they are not required at startup.

-- When automatic removal of old rows began. Only rows created after this are
-- ever removed, so everything saved before this migration is kept. Filled
-- before the next table exists: a run that stops halfway is repeated.
CREATE TABLE IF NOT EXISTS retention_start (
  kind TEXT PRIMARY KEY,
  started_at TEXT NOT NULL
);

INSERT INTO retention_start (kind, started_at)
VALUES ('edit_proposals', strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
ON CONFLICT(kind) DO NOTHING;

-- Questions (with edits weighted higher) and indexing runs per account and
-- UTC day. Unlike the in-memory limits, this survives restarts and deploys.
CREATE TABLE IF NOT EXISTS usage_counters (
  user_id TEXT NOT NULL,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user_id, day, kind)
);
