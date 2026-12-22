"""Reset and capture PostgreSQL diagnostics for one replay cell."""

from __future__ import annotations

import gzip
import json
import logging
import shutil
import subprocess
import tempfile
import zlib
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)

_CHUNK_BYTES = 1024 * 1024
_COPY_ATTEMPTS = 3

# Use query IDs for correlation with pg_stat_statements_detail.csv. Live SQL text
# can contain trace payloads, and a blocker's current query may not own the lock.
_LIVE_LOCKS = """
SELECT json_build_object(
    'sampled_at', statement_timestamp(),
    'waits', coalesce(json_agg(waits), '[]'::json)
)
FROM (
    SELECT a.pid AS blocked_pid, a.query_id::text AS blocked_query_id,
           a.wait_event, l.mode, l.relation::regclass AS relation,
           round(extract(epoch FROM clock_timestamp() - l.waitstart) * 1000) AS wait_ms,
           blocker.pid AS blocking_pid, b.query_id::text AS blocking_query_id,
           b.state AS blocking_state,
           round(extract(epoch FROM clock_timestamp() - b.xact_start) * 1000) AS blocking_tx_ms
    FROM pg_stat_activity a
    LEFT JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted
    LEFT JOIN LATERAL unnest(pg_blocking_pids(a.pid)) AS blocker(pid) ON true
    LEFT JOIN pg_stat_activity b ON b.pid = blocker.pid
    WHERE a.datname = current_database() AND a.wait_event_type = 'Lock'
    ORDER BY l.waitstart
    LIMIT 50
) AS waits
"""


def sample_locks(namespace: str, output_dir: Path) -> None:
    """Append a timestamped snapshot, including empty samples during quiet periods."""
    from projects.core.dsl.utils.k8s import oc

    result = oc(
        "exec",
        "-n",
        namespace,
        "deployment/postgresql",
        "-c",
        "postgresql",
        "--",
        "psql",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "mlflow",
        "-c",
        "SET statement_timeout = '2s'",
        "-c",
        _LIVE_LOCKS,
        log_stdout=False,
        timeout_seconds=5,
    )
    snapshot = json.loads(result.stdout)
    pg_dir = output_dir / "postgresql_stats"
    pg_dir.mkdir(exist_ok=True)
    with (pg_dir / "pg_live_locks.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(snapshot) + "\n")


_QUERIES: dict[str, str] = {
    "pg_stat_statements_info.txt": "SELECT * FROM pg_stat_statements_info;",
    "pg_stat_statements.txt": (
        "SELECT calls, round(total_exec_time::numeric, 2) AS total_ms,"
        " round((total_exec_time / NULLIF(calls, 0))::numeric, 2) AS avg_ms,"
        " round(max_exec_time::numeric, 2) AS max_ms,"
        " round(min_exec_time::numeric, 2) AS min_ms,"
        " round(stddev_exec_time::numeric, 2) AS stddev_ms,"
        " left(query, 200) AS query_preview FROM pg_stat_statements"
        " WHERE userid = (SELECT usesysid FROM pg_user WHERE usename = 'mlflow')"
        " ORDER BY total_exec_time DESC LIMIT 30;"
    ),
    "pg_stat_statements_detail.csv": (
        "COPY (SELECT queryid, calls, rows, total_exec_time, min_exec_time, mean_exec_time,"
        " max_exec_time, shared_blks_hit, shared_blks_read, shared_blks_dirtied,"
        " shared_blks_written, shared_blk_read_time, shared_blk_write_time, temp_blks_read,"
        " temp_blks_written, temp_blk_read_time, temp_blk_write_time, wal_records, wal_fpi,"
        " wal_bytes, query FROM pg_stat_statements"
        " WHERE userid = (SELECT oid FROM pg_roles WHERE rolname = 'mlflow')"
        " AND dbid = (SELECT oid FROM pg_database WHERE datname = current_database())"
        " ORDER BY total_exec_time DESC) TO STDOUT WITH (FORMAT CSV, HEADER);"
    ),
    "pg_span_content_reads.txt": (
        "SELECT coalesce(sum(calls), 0) AS calls, coalesce(sum(rows), 0) AS rows_returned,"
        " coalesce(sum(shared_blks_read), 0) AS shared_blks_read,"
        " round(coalesce(sum(total_exec_time), 0)::numeric, 2) AS total_ms"
        " FROM pg_stat_statements"
        " WHERE userid = (SELECT usesysid FROM pg_user WHERE usename = 'mlflow')"
        " AND starts_with(query, 'SELECT spans.trace_id AS spans_trace_id,"
        " spans.span_id AS spans_span_id, spans.parent_span_id AS spans_parent_span_id,"
        " spans.content AS spans_content');"
    ),
    "pg_stat_activity.txt": (
        "SELECT state, wait_event_type, wait_event, count(*) AS count FROM pg_stat_activity"
        " WHERE datname = 'mlflow' GROUP BY state, wait_event_type, wait_event"
        " ORDER BY count DESC;"
    ),
    "pg_lock_waits.txt": (
        "SELECT blocked.pid AS blocked_pid, blocked.query AS blocked_query,"
        " blocking.pid AS blocking_pid, blocking.query AS blocking_query,"
        " blocked.wait_event_type, blocked.wait_event, blocked.state AS blocked_state,"
        " waiting.locktype, waiting.relation::regclass AS locked_relation,"
        " owner.relname AS toast_owner FROM pg_stat_activity AS blocked"
        " JOIN pg_locks AS waiting ON waiting.pid = blocked.pid AND NOT waiting.granted"
        " JOIN pg_stat_activity AS blocking ON blocking.pid = ANY(pg_blocking_pids(blocked.pid))"
        " LEFT JOIN pg_class AS owner ON owner.reltoastrelid = waiting.relation"
        " WHERE blocked.datname = current_database() AND blocked.wait_event_type = 'Lock'"
        " LIMIT 50;"
    ),
    "pg_lock_summary.txt": (
        "SELECT wait_event_type, wait_event, state, count(*) AS waiting_count"
        " FROM pg_stat_activity WHERE datname = 'mlflow' AND wait_event_type = 'Lock'"
        " GROUP BY wait_event_type, wait_event, state ORDER BY waiting_count DESC;"
    ),
    "pg_stat_io.txt": "SELECT * FROM pg_stat_io ORDER BY backend_type, object, context;",
    "pg_io_settings.txt": (
        "SELECT name, setting, source FROM pg_settings WHERE name IN"
        " ('track_io_timing', 'track_wal_io_timing', 'shared_buffers', 'max_wal_size',"
        " 'checkpoint_timeout') ORDER BY name;"
    ),
    "pg_stat_user_tables.txt": (
        "SELECT relname AS table, seq_scan, idx_scan, n_tup_ins AS inserts,"
        " n_tup_upd AS updates, n_tup_del AS deletes, n_live_tup AS live_rows,"
        " n_dead_tup AS dead_rows FROM pg_stat_user_tables ORDER BY n_tup_ins DESC;"
    ),
    "pg_statio_user_tables.txt": (
        "SELECT relname AS table, heap_blks_read, heap_blks_hit,"
        " round(100.0 * heap_blks_hit / NULLIF(heap_blks_hit + heap_blks_read, 0), 2)"
        " AS heap_hit_pct, idx_blks_read, idx_blks_hit,"
        " round(100.0 * idx_blks_hit / NULLIF(idx_blks_hit + idx_blks_read, 0), 2)"
        " AS idx_hit_pct, toast_blks_read, toast_blks_hit, tidx_blks_read, tidx_blks_hit"
        " FROM pg_statio_user_tables ORDER BY heap_blks_read + idx_blks_read DESC;"
    ),
    "pg_table_sizes.txt": (
        "SELECT relname AS table, pg_total_relation_size(relid) AS total_bytes,"
        " pg_relation_size(relid) AS table_bytes, pg_indexes_size(relid) AS index_bytes"
        " FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC;"
    ),
    "pg_database_stats.txt": (
        "SELECT xact_commit AS commits, xact_rollback AS rollbacks,"
        " round(100.0 * xact_rollback / NULLIF(xact_commit + xact_rollback, 0), 2)"
        " AS rollback_pct, blks_hit, blks_read,"
        " round(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2) AS cache_hit_pct,"
        " temp_files, temp_bytes, deadlocks, pg_database_size('mlflow') AS db_size_bytes"
        " FROM pg_stat_database WHERE datname = 'mlflow';"
    ),
    "pg_block_io_time.txt": (
        "SELECT blk_read_time AS read_time_ms, blk_write_time AS write_time_ms,"
        " blks_read, blks_hit,"
        " round((blk_read_time / NULLIF(blks_read, 0))::numeric, 4) AS avg_read_ms"
        " FROM pg_stat_database WHERE datname = 'mlflow';"
    ),
    "pg_stat_bgwriter.txt": (
        "SELECT buffers_clean, maxwritten_clean, buffers_alloc, stats_reset FROM pg_stat_bgwriter;"
    ),
    "pg_stat_checkpointer.txt": (
        "SELECT num_timed AS scheduled_checkpoints, num_requested AS requested_checkpoints,"
        " num_done AS completed_checkpoints, round(write_time::numeric, 2) AS checkpoint_write_ms,"
        " round(sync_time::numeric, 2) AS checkpoint_sync_ms, buffers_written, stats_reset"
        " FROM pg_stat_checkpointer;"
    ),
    "pg_stat_wal.txt": (
        "SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full, io.wal_write, io.wal_sync,"
        " io.wal_write_ms, io.wal_sync_ms FROM pg_stat_wal CROSS JOIN ("
        " SELECT coalesce(sum(writes), 0) AS wal_write, coalesce(sum(fsyncs), 0) AS wal_sync,"
        " round(coalesce(sum(write_time), 0)::numeric, 2) AS wal_write_ms,"
        " round(coalesce(sum(fsync_time), 0)::numeric, 2) AS wal_sync_ms"
        " FROM pg_stat_io WHERE object = 'wal') AS io;"
    ),
}


def reset(namespace: str, database: str = "mlflow") -> None:
    """Reset PostgreSQL counters before the replay."""
    from projects.core.dsl.utils.k8s import oc

    for label, statement in (
        (
            "pg_stat_statements extension",
            "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;",
        ),
        ("pg_stat_statements", "SELECT pg_stat_statements_reset();"),
        ("database", "SELECT pg_stat_reset();"),
        ("background writer", "SELECT pg_stat_reset_shared('bgwriter');"),
        ("checkpointer", "SELECT pg_stat_reset_shared('checkpointer');"),
        ("WAL", "SELECT pg_stat_reset_shared('wal');"),
        ("I/O", "SELECT pg_stat_reset_shared('io');"),
    ):
        result = oc(
            "exec",
            "-n",
            namespace,
            "deployment/postgresql",
            "--",
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            database,
            "-c",
            statement,
            check=False,
            log_stdout=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Could not reset PostgreSQL {label} counters: {result.stderr}")
        logger.info("Reset PostgreSQL %s counters", label)


def _capture_statement_csv(namespace: str, database: str, statement: str, target: Path) -> None:
    """Stage one snapshot so retries cannot mix rows from different database states."""
    from projects.core.dsl.utils.k8s import oc_exec

    pod = dict(namespace=namespace, pod="deployment/postgresql", container="postgresql")
    remote = f"/tmp/forge-statements-{uuid4().hex}.csv.gz"
    stage = """
        umask 077
        psql -Xq -v ON_ERROR_STOP=1 -U postgres -d "$1" -c "$2" | gzip -1 > "$3"
        gzip -t "$3"
        stat -c %s "$3"
    """
    try:
        result = oc_exec(
            "bash",
            "-eo",
            "pipefail",
            "-c",
            stage,
            "export-csv",
            database,
            statement,
            remote,
            **pod,
        )
        size = int(result.stdout.strip())
        if size <= 0:
            raise RuntimeError("Empty PostgreSQL statement archive")
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            archive = Path(tmp) / "statements.gz"
            chunk = Path(tmp) / "chunk"
            with archive.open("wb") as output:
                for index, offset in enumerate(range(0, size, _CHUNK_BYTES)):
                    expected = min(_CHUNK_BYTES, size - offset)
                    _copy_csv_chunk(pod, remote, index, expected, chunk)
                    with chunk.open("rb") as source:
                        shutil.copyfileobj(source, output)

            # Reading through EOF verifies gzip's CRC before publishing the CSV.
            csv = Path(tmp) / target.name
            with gzip.open(archive, "rb") as source, csv.open("wb") as output:
                shutil.copyfileobj(source, output)
            if not csv.stat().st_size:
                raise RuntimeError("PostgreSQL statement CSV is missing its header")
            csv.replace(target)
            logger.info("Transferred %s as %d gzip bytes", target.name, size)
    finally:
        try:
            oc_exec("rm", "-f", remote, timeout_seconds=15, **pod)
        except subprocess.SubprocessError:
            logger.exception("Could not remove temporary PostgreSQL archive %s", remote)


def _copy_csv_chunk(pod: dict, remote: str, index: int, expected: int, chunk: Path) -> None:
    """Read a bounded binary range without a tar stream or remote chunk files."""
    from projects.core.dsl.utils.k8s import oc_exec

    for attempt in range(1, _COPY_ATTEMPTS + 1):
        try:
            result = oc_exec(
                "dd",
                f"if={remote}",
                f"bs={_CHUNK_BYTES}",
                f"skip={index}",
                "count=1",
                "status=none",
                check=False,
                text=False,
                stdout_dest=chunk,
                timeout_seconds=90,
                **pod,
            )
            received = chunk.stat().st_size
            if result.returncode == 0 and received == expected:
                return
            reason = (
                f"exit {result.returncode}, received {received} of {expected} bytes "
                f"{result.stderr.strip()}"
            )
        except subprocess.SubprocessError as error:
            reason = str(error)
        logger.warning("CSV chunk %d attempt %d/%d: %s", index + 1, attempt, _COPY_ATTEMPTS, reason)
    raise RuntimeError(
        f"Failed to copy CSV chunk {index + 1} after {_COPY_ATTEMPTS} attempts: {reason}"
    )


def capture(namespace: str, output_dir: Path, database: str = "mlflow") -> None:
    """Write PostgreSQL statement, I/O, lock, table, and WAL snapshots."""
    from projects.core.dsl.utils.k8s import oc

    pg_dir = output_dir / "postgresql_stats"
    pg_dir.mkdir(parents=True, exist_ok=True)
    failures = []
    for filename, statement in _QUERIES.items():
        if filename == "pg_stat_statements_detail.csv":
            try:
                _capture_statement_csv(namespace, database, statement, pg_dir / filename)
            except (
                subprocess.SubprocessError,
                OSError,
                ValueError,
                RuntimeError,
                EOFError,
                zlib.error,
            ) as error:
                logger.exception("PostgreSQL CSV capture failed")
                detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else None
                (pg_dir / f"{filename}.stderr.txt").write_text(
                    detail or str(error), encoding="utf-8"
                )
                failures.append(filename)
            continue
        result = oc(
            "exec",
            "-n",
            namespace,
            "deployment/postgresql",
            "--",
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            database,
            "-c",
            statement,
            check=False,
            log_stdout=False,
            stdout_dest=pg_dir / filename,
        )
        if result.returncode != 0:
            (pg_dir / f"{filename}.stderr.txt").write_text(result.stderr, encoding="utf-8")
            failures.append(filename)

    script = Path(__file__).with_name("pg_explain_analyze.sql").read_text(encoding="utf-8")
    result = oc(
        "exec",
        "-i",
        "-n",
        namespace,
        "deployment/postgresql",
        "--",
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        database,
        "-f",
        "-",
        input_text=script,
        check=False,
        log_stdout=False,
        stdout_dest=pg_dir / "pg_explain_analyze.txt",
    )
    if result.returncode != 0:
        (pg_dir / "pg_explain_analyze.stderr.txt").write_text(result.stderr, encoding="utf-8")
        failures.append("pg_explain_analyze.txt")
    if failures:
        raise RuntimeError(f"PostgreSQL diagnostic captures failed: {', '.join(failures)}")
