"""Unit tests for shared Caliper PostgreSQL dashboard publisher and reader."""

from __future__ import annotations

import csv
import sys
import types
from datetime import UTC, datetime

import pytest

from projects.caliper.cli import postgres_dashboard as pg_dash


def _install_fake_psycopg(monkeypatch, fake_conn) -> None:
    """Register minimal stub psycopg/psycopg.sql modules for offline unit tests."""
    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda *a, **kw: fake_conn  # type: ignore[attr-defined]

    class _SqlPart:
        def __init__(self, text: str) -> None:
            self.text = text

        def format(self, **kwargs) -> _SqlPart:
            rendered = self.text
            for k, v in kwargs.items():
                rendered = rendered.replace("{" + k + "}", str(v))
            return _SqlPart(rendered)

        def join(self, items) -> _SqlPart:
            return _SqlPart(self.text.join(str(x) for x in items))

        def __add__(self, other) -> _SqlPart:
            return _SqlPart(self.text + str(other))

        def __str__(self) -> str:
            return self.text

    fake_sql = types.ModuleType("psycopg.sql")
    fake_sql.SQL = _SqlPart  # type: ignore[attr-defined]
    fake_sql.Identifier = lambda name: _SqlPart(f'"{name}"')  # type: ignore[attr-defined]
    fake_sql.Placeholder = lambda: _SqlPart("%s")  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.sql", fake_sql)


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self.rowcount = 0
        self.description: list[types.SimpleNamespace] = []
        self._next_rows: list[tuple] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args) -> None:
        return None

    def execute(self, query, params=None) -> None:
        sql_text = str(query)
        self._conn.executed.append((sql_text, params))

        if sql_text.startswith("SELECT DISTINCT uuid FROM"):
            requested = set(params[0]) if params else set()
            self._next_rows = [(u,) for u in sorted(self._conn.existing_uuids & requested)]
            self.rowcount = len(self._next_rows)
            return

        if sql_text.startswith("INSERT INTO") and "dataset_ingestion_log" not in sql_text:
            row_hash = params[0]
            if row_hash in self._conn.inserted_hashes:
                self.rowcount = 0
            else:
                self._conn.inserted_hashes.add(row_hash)
                self._conn.inserted_rows.append(params)
                self.rowcount = 1
            return

        if "dataset_ingestion_log" in sql_text:
            self._conn.log_rows.append(params)
            self.rowcount = 1
            return

        if sql_text.startswith("SELECT * FROM"):
            self.description = [types.SimpleNamespace(name=c) for c in self._conn.export_columns]
            self._next_rows = list(self._conn.export_rows)
            self.rowcount = len(self._next_rows)
            return

    def fetchall(self) -> list[tuple]:
        return list(self._next_rows)


class _FakeTx:
    def __enter__(self) -> _FakeTx:
        return self

    def __exit__(self, *args) -> None:
        return None


class _FakeConn:
    def __init__(
        self,
        *,
        existing_uuids: set[str] | None = None,
        export_columns: list[str] | None = None,
        export_rows: list[tuple] | None = None,
    ) -> None:
        self.existing_uuids = set(existing_uuids or ())
        self.inserted_hashes: set[str] = set()
        self.inserted_rows: list[tuple] = []
        self.log_rows: list[tuple] = []
        self.executed: list[tuple[str, object]] = []
        self.export_columns = export_columns or []
        self.export_rows = export_rows or []

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *args) -> None:
        return None

    def transaction(self) -> _FakeTx:
        return _FakeTx()

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


def test_load_postgres_credentials_supports_profiles_and_flat_yaml(monkeypatch, tmp_path) -> None:
    profile_file = tmp_path / "postgres.yaml"
    profile_file.write_text(
        "staging:\n"
        "  host: postgresql.perf-aidashboard.svc\n"
        "  port: 5432\n"
        "  dbname: perf_dashboard_staging\n"
        "  user: perf_staging\n"
        "  password: secret-staging\n"
        "prod:\n"
        "  host: postgresql.perf-aidashboard.svc\n"
        "  port: 5432\n"
        "  dbname: perf_dashboard_prod\n"
        "  user: perf_prod\n"
        "  password: secret-prod\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pg_dash.vault_lib, "get_vault_content_path", lambda *_: profile_file)

    staging = pg_dash.load_postgres_credentials("pg-vault", instance="staging")
    assert staging is not None
    assert staging["dbname"] == "perf_dashboard_staging"
    assert staging["user"] == "perf_staging"
    assert "secret" not in staging["display_target"]

    prod = pg_dash.load_postgres_credentials("pg-vault", instance="prod")
    assert prod is not None
    assert prod["dbname"] == "perf_dashboard_prod"

    assert pg_dash.load_postgres_credentials("pg-vault", instance="missing") is None

    flat_file = tmp_path / "flat.yaml"
    flat_file.write_text("url: postgresql://u:pw@pg:5432/db\n", encoding="utf-8")
    monkeypatch.setattr(pg_dash.vault_lib, "get_vault_content_path", lambda *_: flat_file)
    flat = pg_dash.load_postgres_credentials("pg-vault", "flat.yaml")
    assert flat is not None
    assert flat["conninfo"] == "postgresql://u:pw@pg:5432/db"
    assert "pw" not in flat["display_target"]


def test_prepare_csv_rows_normalizes_types_deduplicates_and_preserves_extras(tmp_path) -> None:
    csv_path = tmp_path / "dashboard.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "run",
                "accelerator",
                "model",
                "version",
                "prompt toks",
                "output toks",
                "TP",
                "output_tok/sec",
                "uuid",
                "env_vars",
                "turns",
                "turn_index",
            ],
        )
        writer.writeheader()
        row = {
            "run": "r1",
            "accelerator": "H200",
            "model": "org/m1",
            "version": "RHOAI-3.6",
            "prompt toks": "1000.0",
            "output toks": "512",
            "TP": "4.0",
            "output_tok/sec": "1234.5",
            "uuid": "uuid-1",
            "env_vars": '{"B":"2","A":"1"}',
            "turns": "5",
            "turn_index": "0",
        }
        writer.writerow(row)
        writer.writerow(row)  # Exact duplicate

    cols, rows, rows_read, local_dups = pg_dash.prepare_csv_rows(csv_path, "llmd")
    assert rows_read == 2
    assert local_dups == 1
    assert len(rows) == 1
    assert "row_hash" in cols and "extra_metadata" in cols
    assert rows[0]["prompt_toks"] == 1000
    assert rows[0]["output_toks"] == 512
    assert rows[0]["tp"] == 4
    assert rows[0]["output_tok_per_sec"] == 1234.5
    # llm_d multi-turn & unknown columns preserved in extra_metadata JSONB
    assert '"turn_index":"0"' in rows[0]["extra_metadata"]
    assert '"turns":"5"' in rows[0]["extra_metadata"]


def test_sync_csv_to_postgres_inserts_idempotently_and_logs_batch(monkeypatch, tmp_path) -> None:
    csv_path = tmp_path / "dashboard.csv"
    csv_path.write_text(
        "run,accelerator,model,version,prompt toks,output toks,TP,output_tok/sec,uuid,env_vars\n"
        'r1,H200,org/m1,RHAIIS-3.6,1000,1000,4,555.5,u1,"{""VLLM_A"":""1""}"\n'
        'r2,H200,org/m1,RHAIIS-3.6,1000,1000,4,666.6,u2,""\n',
        encoding="utf-8",
    )

    fake_conn = _FakeConn()
    _install_fake_psycopg(monkeypatch, fake_conn)
    monkeypatch.setattr(
        pg_dash,
        "load_postgres_credentials",
        lambda *a, **kw: {
            "host": "pg",
            "port": 5432,
            "dbname": "perf_dashboard_staging",
            "user": "perf_staging",
            "password": "pw",
            "display_target": "postgresql://pg:5432/perf_dashboard_staging",
        },
    )

    # Dry run does not write
    dry = pg_dash.sync_csv_to_postgres(csv_path, dataset="rhaiis", vault_name="v", dry_run=True)
    assert dry["dry_run"] is True
    assert fake_conn.inserted_rows == []

    # Pass 1 inserts both rows and logs ingestion batch
    res1 = pg_dash.sync_csv_to_postgres(csv_path, dataset="rhaiis", vault_name="v")
    assert res1["status"] == "success"
    assert res1["rows_read"] == 2
    assert res1["rows_inserted"] == 2
    assert res1["rows_skipped"] == 0
    assert len(fake_conn.log_rows) == 1

    # Pass 2 is idempotent (0 new inserts)
    res2 = pg_dash.sync_csv_to_postgres(csv_path, dataset="rhaiis", vault_name="v")
    assert res2["rows_inserted"] == 0
    assert res2["rows_skipped"] == 2


def test_sync_csv_to_postgres_skips_existing_uuids_for_llmd(monkeypatch, tmp_path) -> None:
    csv_path = tmp_path / "llmd.csv"
    csv_path.write_text(
        "run,accelerator,model,version,TP,uuid\n"
        "r1,H200,org/m1,RHOAI-3.6,2,existing-uuid\n"
        "r2,H200,org/m1,RHOAI-3.6,2,new-uuid\n",
        encoding="utf-8",
    )

    fake_conn = _FakeConn(existing_uuids={"existing-uuid"})
    _install_fake_psycopg(monkeypatch, fake_conn)
    monkeypatch.setattr(
        pg_dash,
        "load_postgres_credentials",
        lambda *a, **kw: {
            "host": "pg",
            "port": 5432,
            "dbname": "perf_dashboard_staging",
            "user": "perf_staging",
            "password": "pw",
            "display_target": "postgresql://pg:5432/perf_dashboard_staging",
        },
    )

    res = pg_dash.sync_csv_to_postgres(
        csv_path,
        dataset="llmd",
        vault_name="v",
        skip_existing_uuids=True,
    )
    assert res["rows_inserted"] == 1
    assert res["rows_skipped"] == 1

    # Missing uuid fails when skip_existing_uuids=True
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("run,uuid\nr1,\n", encoding="utf-8")
    with pytest.raises(pg_dash.PostgresDashboardError, match="without a 'uuid'"):
        pg_dash.sync_csv_to_postgres(
            bad_csv, dataset="llmd", vault_name="v", skip_existing_uuids=True
        )


def test_export_table_to_csv_restores_headers_and_filters(monkeypatch, tmp_path) -> None:
    fake_conn = _FakeConn(
        export_columns=[
            "id",
            "row_hash",
            "model",
            "version",
            "accelerator",
            "prompt_toks",
            "output_toks",
            "tp",
            "output_tok_per_sec",
            "env_vars",
            "ingested_at",
            "extra_metadata",
        ],
        export_rows=[
            (
                1,
                "h" * 64,
                "org/m1",
                "RHAIIS-3.5",
                "H200",
                1000,
                512,
                4,
                999.5,
                {"VLLM_FLAG": "1"},
                datetime(2026, 12, 30, 12, 0, tzinfo=UTC),
                {},
            )
        ],
    )
    _install_fake_psycopg(monkeypatch, fake_conn)
    monkeypatch.setattr(
        pg_dash,
        "load_postgres_credentials",
        lambda *a, **kw: {
            "host": "pg",
            "port": 5432,
            "dbname": "perf_dashboard_staging",
            "user": "perf_staging",
            "password": "pw",
            "display_target": "postgresql://pg:5432/perf_dashboard_staging",
        },
    )

    out_csv = tmp_path / "baseline.csv"
    count = pg_dash.export_table_to_csv(
        out_csv,
        dataset="rhaiis",
        vault_name="v",
        versions=["RHAIIS-3.5"],
        model="org/m1",
        accelerator="H200",
    )
    assert count == 1
    with out_csv.open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["prompt toks"] == "1000"
    assert rows[0]["output toks"] == "512"
    assert rows[0]["TP"] == "4"
    assert rows[0]["output_tok/sec"] == "999.5"
    assert rows[0]["env_vars"] == '{"VLLM_FLAG":"1"}'
    assert "row_hash" not in rows[0]
    assert "id" not in rows[0]
