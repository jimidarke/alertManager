-- Alert Manager - Migration 0005: Alert Feed Index
--
-- `GET /api/alerts` (src/gateway/api/feed.py) pages by `alerts.created_at`,
-- the time the database stored the row, not by the sender-supplied
-- `timestamp` the table is partitioned on. That means no partition pruning,
-- and without this index every poll would scan every partition.
--
-- Declared on the partitioned parent, so existing and future partitions all
-- get it. Not CONCURRENTLY: Postgres doesn't support that on a partitioned
-- table, and the migration runner uses a transaction. Inserts block while it
-- builds; database-logger queues them meanwhile.

CREATE INDEX IF NOT EXISTS idx_alerts_created_at ON alerts (created_at);
