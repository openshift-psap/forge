"""Shared PostgreSQL dashboard CSV publisher and reader for Caliper postprocessing.

Replaces consolidated S3 CSV download/concat/re-upload flows with atomic,
idempotent PostgreSQL upserts into the PSAP Performance Dashboard database
(``rhaiis_benchmarks``, ``llmd_benchmarks``, ``cpu_benchmarks``,
``omni_benchmarks``) while keeping per-run ``dashboard.csv`` generation intact.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from projects.core.library import vault as vault_lib

logger = logging.getLogger(__name__)

DEFAULT_CREDENTIALS_FILE = "postgres.yaml"
DEFAULT_CONNECT_TIMEOUT = 10

_INTERNAL_COLUMNS = frozenset({"id", "row_hash", "ingested_at", "extra_metadata"})

_RHAIIS_CSV_TO_DB: dict[str, str] = {
    "run": "run",
    "accelerator": "accelerator",
    "model": "model",
    "version": "version",
    "prompt toks": "prompt_toks",
    "output toks": "output_toks",
    "TP": "tp",
    "DP": "dp",
    "uuid": "uuid",
    "image_tag": "image_tag",
    "guidellm_version": "guidellm_version",
    "runtime_args": "runtime_args",
    "env_vars": "env_vars",
    "dataset": "dataset",
    "spec_decoding": "spec_decoding",
    "prefix_caching": "prefix_caching",
    "turns": "turns",
    "prefix_tokens": "prefix_tokens",
    "prefix_count": "prefix_count",
    "request_type": "request_type",
    "turn_index": "turn_index",
    "measured concurrency": "measured_concurrency",
    "intended concurrency": "intended_concurrency",
    "measured rps": "measured_rps",
    "output_tok/sec": "output_tok_per_sec",
    "total_tok/sec": "total_tok_per_sec",
    "prompt_token_count_mean": "prompt_token_count_mean",
    "prompt_token_count_p99": "prompt_token_count_p99",
    "output_token_count_mean": "output_token_count_mean",
    "output_token_count_p99": "output_token_count_p99",
    "ttft_mean": "ttft_mean",
    "ttft_median": "ttft_median",
    "ttft_p1": "ttft_p1",
    "ttft_p95": "ttft_p95",
    "ttft_p99": "ttft_p99",
    "ttft_p999": "ttft_p999",
    "tpot_mean": "tpot_mean",
    "tpot_median": "tpot_median",
    "tpot_p1": "tpot_p1",
    "tpot_p95": "tpot_p95",
    "tpot_p99": "tpot_p99",
    "tpot_p999": "tpot_p999",
    "itl_mean": "itl_mean",
    "itl_median": "itl_median",
    "itl_p1": "itl_p1",
    "itl_p95": "itl_p95",
    "itl_p99": "itl_p99",
    "itl_p999": "itl_p999",
    "request_latency_min": "request_latency_min",
    "request_latency_median": "request_latency_median",
    "request_latency_max": "request_latency_max",
    "successful_requests": "successful_requests",
    "errored_requests": "errored_requests",
    "guidellm_start_time_ms": "guidellm_start_time_ms",
    "guidellm_end_time_ms": "guidellm_end_time_ms",
    "mlflow_run_id": "mlflow_run_id",
    "mlflow_experiment_id": "mlflow_experiment_id",
}

_LLMD_CSV_TO_DB: dict[str, str] = {
    "run": "run",
    "accelerator": "accelerator",
    "model": "model",
    "version": "version",
    "prompt toks": "prompt_toks",
    "output toks": "output_toks",
    "TP": "tp",
    "DP": "dp",
    "EP": "ep",
    "replicas": "replicas",
    "prefill_pod_count": "prefill_pod_count",
    "decode_pod_count": "decode_pod_count",
    "router_config": "router_config",
    "uuid": "uuid",
    "image_tag": "image_tag",
    "guidellm_version": "guidellm_version",
    "runtime_args": "runtime_args",
    "notes": "notes",
    "measured concurrency": "measured_concurrency",
    "intended concurrency": "intended_concurrency",
    "measured rps": "measured_rps",
    "output_tok/sec": "output_tok_per_sec",
    "total_tok/sec": "total_tok_per_sec",
    "prompt_token_count_mean": "prompt_token_count_mean",
    "prompt_token_count_p99": "prompt_token_count_p99",
    "output_token_count_mean": "output_token_count_mean",
    "output_token_count_p99": "output_token_count_p99",
    "ttft_mean": "ttft_mean",
    "ttft_median": "ttft_median",
    "ttft_p1": "ttft_p1",
    "ttft_p95": "ttft_p95",
    "ttft_p99": "ttft_p99",
    "ttft_p999": "ttft_p999",
    "tpot_mean": "tpot_mean",
    "tpot_median": "tpot_median",
    "tpot_p1": "tpot_p1",
    "tpot_p95": "tpot_p95",
    "tpot_p99": "tpot_p99",
    "tpot_p999": "tpot_p999",
    "itl_mean": "itl_mean",
    "itl_median": "itl_median",
    "itl_p1": "itl_p1",
    "itl_p95": "itl_p95",
    "itl_p99": "itl_p99",
    "itl_p999": "itl_p999",
    "request_latency_min": "request_latency_min",
    "request_latency_median": "request_latency_median",
    "request_latency_max": "request_latency_max",
    "successful_requests": "successful_requests",
    "errored_requests": "errored_requests",
    "guidellm_start_time_ms": "guidellm_start_time_ms",
    "guidellm_end_time_ms": "guidellm_end_time_ms",
    "mlflow_run_id": "mlflow_run_id",
    "mlflow_experiment_id": "mlflow_experiment_id",
}

_CPU_CSV_TO_DB: dict[str, str] = {
    "run": "run",
    "accelerator": "accelerator",
    "model": "model",
    "version": "version",
    "prompt toks": "prompt_toks",
    "output toks": "output_toks",
    "TP": "tp",
    "DP": "dp",
    "core_count": "core_count",
    "cpuset_cpus": "cpuset_cpus",
    "cpuset_mems": "cpuset_mems",
    "omp_num_threads": "omp_num_threads",
    "uuid": "uuid",
    "image_tag": "image_tag",
    "guidellm_version": "guidellm_version",
    "runtime_args": "runtime_args",
    "measured concurrency": "measured_concurrency",
    "intended concurrency": "intended_concurrency",
    "measured rps": "measured_rps",
    "output_tok/sec": "output_tok_per_sec",
    "total_tok/sec": "total_tok_per_sec",
    "prompt_token_count_mean": "prompt_token_count_mean",
    "prompt_token_count_p99": "prompt_token_count_p99",
    "output_token_count_mean": "output_token_count_mean",
    "output_token_count_p99": "output_token_count_p99",
    "ttft_mean": "ttft_mean",
    "ttft_median": "ttft_median",
    "ttft_p1": "ttft_p1",
    "ttft_p95": "ttft_p95",
    "ttft_p99": "ttft_p99",
    "ttft_p999": "ttft_p999",
    "tpot_mean": "tpot_mean",
    "tpot_median": "tpot_median",
    "tpot_p1": "tpot_p1",
    "tpot_p95": "tpot_p95",
    "tpot_p99": "tpot_p99",
    "tpot_p999": "tpot_p999",
    "itl_mean": "itl_mean",
    "itl_median": "itl_median",
    "itl_p1": "itl_p1",
    "itl_p95": "itl_p95",
    "itl_p99": "itl_p99",
    "itl_p999": "itl_p999",
    "request_latency_min": "request_latency_min",
    "request_latency_median": "request_latency_median",
    "request_latency_max": "request_latency_max",
    "successful_requests": "successful_requests",
    "errored_requests": "errored_requests",
    "guidellm_start_time_ms": "guidellm_start_time_ms",
    "guidellm_end_time_ms": "guidellm_end_time_ms",
    "mlflow_run_id": "mlflow_run_id",
    "mlflow_experiment_id": "mlflow_experiment_id",
}

_INT_COLS = frozenset(
    {
        "prompt_toks",
        "output_toks",
        "tp",
        "dp",
        "ep",
        "replicas",
        "prefill_pod_count",
        "decode_pod_count",
        "intended_concurrency",
        "successful_requests",
        "errored_requests",
        "guidellm_start_time_ms",
        "guidellm_end_time_ms",
        "turns",
        "prefix_tokens",
        "prefix_count",
        "mlflow_experiment_id",
        "turn_index",
        "core_count",
        "omp_num_threads",
    }
)

_FLOAT_COLS = frozenset(
    {
        "measured_concurrency",
        "measured_rps",
        "output_tok_per_sec",
        "total_tok_per_sec",
        "prompt_token_count_mean",
        "prompt_token_count_p99",
        "output_token_count_mean",
        "output_token_count_p99",
        "ttft_mean",
        "ttft_median",
        "ttft_p1",
        "ttft_p95",
        "ttft_p99",
        "ttft_p999",
        "tpot_mean",
        "tpot_median",
        "tpot_p1",
        "tpot_p95",
        "tpot_p99",
        "tpot_p999",
        "itl_mean",
        "itl_median",
        "itl_p1",
        "itl_p95",
        "itl_p99",
        "itl_p999",
        "request_latency_min",
        "request_latency_median",
        "request_latency_max",
    }
)

_JSONB_COLS = frozenset({"env_vars"})

DATASET_SPECS: dict[str, dict[str, Any]] = {
    "rhaiis": {
        "table": "rhaiis_benchmarks",
        "csv_to_db": _RHAIIS_CSV_TO_DB,
        "db_to_csv": {v: k for k, v in _RHAIIS_CSV_TO_DB.items()},
    },
    "llmd": {
        "table": "llmd_benchmarks",
        "csv_to_db": _LLMD_CSV_TO_DB,
        "db_to_csv": {v: k for k, v in _LLMD_CSV_TO_DB.items()},
    },
    "cpu": {
        "table": "cpu_benchmarks",
        "csv_to_db": _CPU_CSV_TO_DB,
        "db_to_csv": {v: k for k, v in _CPU_CSV_TO_DB.items()},
    },
}


class PostgresDashboardError(RuntimeError):
    """Raised when dashboard rows cannot be synced to or read from PostgreSQL."""


def load_postgres_credentials(
    vault_name: str,
    credentials_file: str = DEFAULT_CREDENTIALS_FILE,
    *,
    instance: str | None = None,
) -> dict[str, Any] | None:
    """Load PostgreSQL connection settings from a Forge vault YAML file.

    Supports both flat mappings (``host``, ``port``, ``dbname``, ``user``,
    ``password``) and instance-keyed profiles (e.g. ``staging`` / ``prod``).
    """
    creds_path = vault_lib.get_vault_content_path(vault_name, credentials_file)
    if creds_path is None or not creds_path.exists():
        logger.error("PostgreSQL vault credentials not found: %s/%s", vault_name, credentials_file)
        return None

    raw = yaml.safe_load(creds_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        logger.error("Invalid PostgreSQL credentials format in %s", creds_path)
        return None

    profile: Any = raw
    if instance and instance in raw and isinstance(raw[instance], dict):
        profile = raw[instance]
    elif instance and not any(k in raw for k in ("url", "conninfo", "host")):
        logger.error("PostgreSQL instance %r not found in %s", instance, creds_path)
        return None

    if not isinstance(profile, dict):
        return None

    timeout = int(profile.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT))
    dsn = str(profile.get("url") or profile.get("conninfo") or "").strip()
    if dsn:
        return {
            "conninfo": dsn,
            "connect_timeout": timeout,
            "display_target": f"postgresql://<vault:{vault_name}/{instance or 'default'}>",
        }

    host = str(profile.get("host", "")).strip()
    port = int(profile.get("port", 5432))
    dbname = str(profile.get("dbname") or profile.get("database") or "").strip()
    user = str(profile.get("user") or profile.get("username") or "").strip()
    password = str(profile.get("password") or "")
    if not host or not dbname or not user:
        logger.error(
            "Incomplete PostgreSQL credentials in %s/%s (require host, dbname, user)",
            vault_name,
            credentials_file,
        )
        return None

    cfg: dict[str, Any] = {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": user,
        "password": password,
        "connect_timeout": timeout,
        "display_target": f"postgresql://{host}:{port}/{dbname}",
    }
    sslmode = str(profile.get("sslmode") or "").strip()
    if sslmode:
        cfg["sslmode"] = sslmode
    return cfg


def open_postgres_connection(pg_config: dict[str, Any]) -> Any:
    """Open a PostgreSQL connection via ``psycopg``."""
    try:
        import psycopg
    except ImportError as exc:
        raise PostgresDashboardError(
            "psycopg is required for PostgreSQL dashboard sync. "
            "Install with: pip install 'psycopg[binary]'"
        ) from exc

    if "conninfo" in pg_config:
        return psycopg.connect(
            pg_config["conninfo"],
            connect_timeout=pg_config.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT),
        )

    kwargs = {k: v for k, v in pg_config.items() if k not in ("display_target", "conninfo")}
    return psycopg.connect(**kwargs)


def _is_blank(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and math.isnan(val):
        return True
    return isinstance(val, str) and val.strip() == ""


def _coerce_value(col: str, val: Any) -> tuple[Any, str | None]:
    """Return ``(typed_db_value, canonical_hash_string)`` for a CSV cell."""
    if _is_blank(val):
        return None, None

    if col in _INT_COLS:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None, None
        iv = int(round(f))
        return iv, str(iv)

    if col in _FLOAT_COLS:
        f = float(val)
        if math.isnan(f):
            return None, None
        if math.isinf(f):
            return f, ("Infinity" if f > 0 else "-Infinity")
        return f, repr(f)

    if col in _JSONB_COLS:
        text = str(val).strip()
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = {"_raw": text}
        canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
        return canonical, canonical

    if col == "cpuset_mems":
        text = str(val).strip()
        if re.fullmatch(r"\d+\.0", text):
            text = text[:-2]
        return text, text

    text = str(val)
    return text, text


def prepare_csv_rows(
    csv_path: Path,
    dataset: str,
    *,
    require_uuid: bool = False,
) -> tuple[list[str], list[dict[str, Any]], int, int]:
    """Parse ``csv_path`` and normalize rows for PostgreSQL insertion.

    Returns:
        Tuple of ``(db_columns, prepared_rows, rows_read, local_duplicates)``.
        Unknown CSV columns are preserved in ``extra_metadata`` JSONB.
    """
    if dataset not in DATASET_SPECS:
        raise PostgresDashboardError(f"Unsupported dataset: {dataset!r}")

    csv_to_db: dict[str, str] = DATASET_SPECS[dataset]["csv_to_db"]
    db_cols = list(dict.fromkeys(csv_to_db.values()))

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        if require_uuid and "uuid" not in fieldnames:
            raise PostgresDashboardError("Dashboard CSV has no 'uuid' column")
        raw_rows = list(reader)

    extra_csv_cols = [c for c in fieldnames if c not in csv_to_db]
    present_map = {k: v for k, v in csv_to_db.items() if k in fieldnames}

    prepared: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    local_dups = 0

    for raw in raw_rows:
        if require_uuid and _is_blank(raw.get("uuid")):
            raise PostgresDashboardError("Dashboard CSV has rows without a 'uuid'")

        typed_vals: dict[str, Any] = dict.fromkeys(db_cols)
        hash_vals: dict[str, str | None] = dict.fromkeys(db_cols)
        for csv_col, db_col in present_map.items():
            typed_v, hash_v = _coerce_value(db_col, raw.get(csv_col))
            typed_vals[db_col] = typed_v
            hash_vals[db_col] = hash_v

        extra: dict[str, Any] = {}
        for ec in extra_csv_cols:
            v = raw.get(ec)
            if not _is_blank(v):
                extra[ec] = v
        extra_json = json.dumps(extra, sort_keys=True, separators=(",", ":"))

        hash_payload = json.dumps(
            {**{c: hash_vals[c] for c in sorted(db_cols)}, "__extra__": extra_json},
            sort_keys=True,
            separators=(",", ":"),
        )
        row_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()
        if row_hash in seen_hashes:
            local_dups += 1
            continue
        seen_hashes.add(row_hash)

        prepared.append(
            {
                "row_hash": row_hash,
                **typed_vals,
                "extra_metadata": extra_json,
            }
        )

    return ["row_hash", *db_cols, "extra_metadata"], prepared, len(raw_rows), local_dups


def sync_csv_to_postgres(
    csv_path: Path,
    *,
    dataset: str,
    vault_name: str,
    credentials_file: str = DEFAULT_CREDENTIALS_FILE,
    instance: str | None = None,
    source_uri: str | None = None,
    dry_run: bool = False,
    skip_existing_uuids: bool = False,
) -> dict[str, Any]:
    """Insert rows from a generated ``dashboard.csv`` into PostgreSQL idempotently."""
    if dataset not in DATASET_SPECS:
        raise PostgresDashboardError(f"Unsupported dataset: {dataset!r}")

    if not csv_path.exists():
        raise PostgresDashboardError(f"Dashboard CSV not found: {csv_path}")

    columns, rows, rows_read, local_dups = prepare_csv_rows(
        csv_path,
        dataset,
        require_uuid=skip_existing_uuids,
    )
    if rows_read == 0:
        logger.warning("No data rows in generated CSV %s", csv_path)
        return {
            "status": "skipped",
            "reason": "empty CSV",
            "rows_read": 0,
            "rows_inserted": 0,
            "rows_skipped": 0,
        }

    table = DATASET_SPECS[dataset]["table"]

    if dry_run:
        pg_cfg = load_postgres_credentials(vault_name, credentials_file, instance=instance)
        target = pg_cfg["display_target"] if pg_cfg else f"<vault:{vault_name}>"
        logger.info(
            "DRY RUN: Would sync %d rows (%d unique) from %s to %s/%s",
            rows_read,
            len(rows),
            csv_path,
            target,
            table,
        )
        return {
            "status": "success",
            "dry_run": True,
            "table": table,
            "rows_read": rows_read,
            "rows_inserted": 0,
            "rows_skipped": rows_read,
        }

    pg_config = load_postgres_credentials(vault_name, credentials_file, instance=instance)
    if pg_config is None:
        raise PostgresDashboardError(
            f"PostgreSQL credentials not found in vault {vault_name}/{credentials_file}"
        )

    from psycopg import sql as psql

    col_idents = psql.SQL(", ").join(psql.Identifier(c) for c in columns)
    placeholders = psql.SQL(", ").join(psql.Placeholder() for _ in columns)
    insert_stmt = psql.SQL(
        "INSERT INTO {tbl} ({cols}) VALUES ({vals}) ON CONFLICT (row_hash) DO NOTHING"
    ).format(tbl=psql.Identifier(table), cols=col_idents, vals=placeholders)

    inserted = 0
    with open_postgres_connection(pg_config) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                rows_to_insert = rows
                if skip_existing_uuids:
                    uuids = sorted({str(r["uuid"]) for r in rows if r.get("uuid")})
                    if uuids:
                        existing_q = psql.SQL(
                            "SELECT DISTINCT uuid FROM {tbl} WHERE uuid = ANY(%s)"
                        ).format(tbl=psql.Identifier(table))
                        cur.execute(existing_q, (uuids,))
                        existing_uuids = {str(row[0]) for row in cur.fetchall()}
                        if existing_uuids:
                            rows_to_insert = [
                                r for r in rows if str(r.get("uuid")) not in existing_uuids
                            ]

                for row in rows_to_insert:
                    cur.execute(insert_stmt, tuple(row[c] for c in columns))
                    if cur.rowcount == 1:
                        inserted += 1

                skipped = rows_read - inserted
                cur.execute(
                    "INSERT INTO dataset_ingestion_log "
                    "(dataset, source_uri, source_etag, rows_read, rows_inserted, "
                    "rows_updated, rows_skipped, status) "
                    "VALUES (%s, %s, %s, %s, %s, 0, %s, 'success')",
                    (
                        dataset,
                        source_uri or str(csv_path),
                        None,
                        rows_read,
                        inserted,
                        skipped,
                    ),
                )

    logger.info(
        "Synced %s to %s/%s: read=%d inserted=%d skipped=%d (in-csv dups=%d)",
        csv_path,
        pg_config["display_target"],
        table,
        rows_read,
        inserted,
        rows_read - inserted,
        local_dups,
    )
    return {
        "status": "success",
        "action": "inserted" if inserted else "unchanged",
        "table": table,
        "rows_read": rows_read,
        "rows_inserted": inserted,
        "rows_skipped": rows_read - inserted,
    }


def export_table_to_csv(
    output_path: Path,
    *,
    dataset: str,
    vault_name: str,
    credentials_file: str = DEFAULT_CREDENTIALS_FILE,
    instance: str | None = None,
    versions: list[str] | None = None,
    model: str | None = None,
    accelerator: str | None = None,
) -> int:
    """Query benchmark rows from PostgreSQL and write them as a dashboard CSV.

    Used by regression/standalone analysis so baseline lookups query Postgres
    directly without downloading a consolidated CSV from S3.
    """
    if dataset not in DATASET_SPECS:
        raise PostgresDashboardError(f"Unsupported dataset: {dataset!r}")

    pg_config = load_postgres_credentials(vault_name, credentials_file, instance=instance)
    if pg_config is None:
        raise PostgresDashboardError(
            f"PostgreSQL credentials not found in vault {vault_name}/{credentials_file}"
        )

    from psycopg import sql as psql

    spec = DATASET_SPECS[dataset]
    table = spec["table"]
    db_to_csv: dict[str, str] = spec["db_to_csv"]

    where_clauses = []
    params: list[Any] = []
    if versions:
        where_clauses.append(psql.SQL("version = ANY(%s)"))
        params.append(list(versions))
    if model:
        where_clauses.append(psql.SQL("model = %s"))
        params.append(model)
    if accelerator:
        where_clauses.append(psql.SQL("accelerator = %s"))
        params.append(accelerator)

    query = psql.SQL("SELECT * FROM {tbl}").format(tbl=psql.Identifier(table))
    if where_clauses:
        query = query + psql.SQL(" WHERE ") + psql.SQL(" AND ").join(where_clauses)
    query = query + psql.SQL(" ORDER BY id ASC")

    with open_postgres_connection(pg_config) as conn:
        with conn.cursor() as cur:
            cur.execute(query, tuple(params))
            col_names = [desc.name for desc in (cur.description or [])]
            fetched = cur.fetchall()

    # Preserve canonical CSV header order even when 0 rows match
    visible_db_cols = [c for c in col_names if c not in _INTERNAL_COLUMNS]
    csv_headers = [db_to_csv.get(c, c) for c in visible_db_cols]
    col_indices = [col_names.index(c) for c in visible_db_cols]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(csv_headers)
        for db_row in fetched:
            out_row: list[Any] = []
            for db_col, idx in zip(visible_db_cols, col_indices, strict=True):
                val = db_row[idx]
                if val is None:
                    out_row.append("")
                elif db_col in _JSONB_COLS and isinstance(val, (dict, list)):
                    out_row.append(json.dumps(val, sort_keys=True, separators=(",", ":")))
                elif isinstance(val, datetime):
                    out_row.append(val.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
                else:
                    out_row.append(val)
            writer.writerow(out_row)

    logger.info(
        "Exported %d rows from %s/%s to %s",
        len(fetched),
        pg_config["display_target"],
        table,
        output_path,
    )
    return len(fetched)
