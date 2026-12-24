-- Run after the replay counters and snapshots have been saved.
BEGIN;
SET LOCAL statement_timeout = '10s';
SET LOCAL lock_timeout = '2s';

SELECT EXISTS (SELECT FROM spans) AS has_spans
\gset
\if :has_spans
SELECT trace_id, span_id, experiment_id,
       (to_timestamp(start_time_unix_nano / 1000000000.0) AT TIME ZONE 'UTC')::date AS rollup_day
FROM spans
LIMIT 1
\gset

\echo Trace metadata lookup
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS)
SELECT request_id, experiment_id, timestamp_ms
FROM trace_info
WHERE request_id IN (:'trace_id');

\echo Trace finalization marker lookup
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS)
SELECT request_id
FROM trace_request_metadata
WHERE request_id IN (:'trace_id') AND key = 'mlflow.trace.infoFinalized';

\echo Existing span header lookup
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS)
SELECT trace_id, span_id, experiment_id, start_time_unix_nano
FROM spans
WHERE trace_id IN (:'trace_id') AND span_id IN (:'span_id');

\echo Full span content read for one trace
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, SERIALIZE TEXT)
SELECT trace_id, span_id, parent_span_id, content
FROM spans
WHERE trace_id = :'trace_id';

SELECT to_regclass('sql_trace_rollup_rebuild_queue') IS NOT NULL AS has_rollup_queue
\gset
\if :has_rollup_queue
\echo Rollup rebuild queue row lookup and lock
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS)
SELECT experiment_id, rollup_day, rollup_family
FROM sql_trace_rollup_rebuild_queue
WHERE experiment_id = :'experiment_id'
  AND rollup_day = :'rollup_day'
  AND rollup_family = 'assessment'
FOR UPDATE;
\endif

\echo Single span insert using a stored payload, rolled back
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS)
INSERT INTO spans (
    trace_id, experiment_id, span_id, parent_span_id, name, type, status,
    start_time_unix_nano, end_time_unix_nano, content
)
SELECT trace_id, experiment_id, left(replace(gen_random_uuid()::text, '-', ''), 16),
       parent_span_id, name, type, status, start_time_unix_nano, end_time_unix_nano, content
FROM spans
WHERE trace_id = :'trace_id' AND span_id = :'span_id';
\else
\echo No stored spans were available for representative execution plans.
\endif

ROLLBACK;
