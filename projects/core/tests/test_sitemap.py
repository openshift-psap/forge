"""Tests for the artifact sitemap: type registry, writer, framework seeding, runtime flush."""

from pathlib import Path

import pytest
import yaml

import projects.core.library.env as env
from projects.core import sitemap
from projects.core.dsl import execute_tasks, task
from projects.core.dsl.runtime import TaskExecutionError
from projects.core.dsl.script_manager import reset_script_manager
from projects.core.sitemap import types as sitemap_types
from projects.core.sitemap import writer

REGISTRY_FILE = Path(sitemap_types.__file__).parent / "sitemap_types.yaml"


def _artifact_dir() -> Path:
    return Path(env.ARTIFACT_DIR)


def _flushed() -> dict:
    path = sitemap.flush()
    assert path is not None
    return yaml.safe_load(path.read_text())


def _entry(document: dict, rel: str) -> dict:
    return document["entries"][rel]


# --------------------------------------------------------------------------------------
# Type registry
# --------------------------------------------------------------------------------------


def test_registry_file_is_in_sync():
    """sitemap_types.yaml is generated from types.py — regenerate when it drifts."""
    assert yaml.safe_load(REGISTRY_FILE.read_text()) == sitemap_types.registry_data(), (
        "projects/core/sitemap/sitemap_types.yaml is out of sync with types.py — "
        "regenerate with: python -m projects.core.sitemap "
        "> projects/core/sitemap/sitemap_types.yaml"
    )


def test_type_name_derivation():
    assert sitemap_types._type_name(type("PrometheusDatabase", (), {})) == "prometheus_database"
    assert sitemap_types._type_name(type("KpiTable", (), {})) == "kpi_table"


def test_duplicate_type_rejected():
    import dataclasses

    def make_dup():
        @dataclasses.dataclass(frozen=True)
        class DupVersionMarker:
            pass

        return DupVersionMarker

    first, second = make_dup(), make_dup()
    assert first is not second  # two distinct classes deriving the same YAML name

    sitemap_types.sitemap_type(first)
    try:
        sitemap_types.sitemap_type(second)
        raise AssertionError("expected a ValueError for the duplicate type")
    except ValueError as e:
        assert "dup_version_marker" in str(e)
    finally:
        sitemap_types._REGISTRY.pop("dup_version_marker", None)


def test_sitemap_type_requires_frozen_dataclass():
    class NotADataclass:
        pass

    try:
        sitemap_types.sitemap_type(NotADataclass)
        raise AssertionError("expected a TypeError")
    except TypeError:
        pass


def test_mandatory_metadata_enforced_at_construction():
    try:
        sitemap.PrometheusDatabase()
        raise AssertionError("expected a TypeError for the missing time_range")
    except TypeError:
        pass


# --------------------------------------------------------------------------------------
# Entry validation
# --------------------------------------------------------------------------------------


def test_entry_level_coercion():
    assert (
        sitemap.Entry(type=sitemap.LogFile(component="test"), level="warning").level
        is sitemap.Level.WARNING
    )

    try:
        sitemap.Entry(type=sitemap.LogFile(component="test"), level="loud")
        raise AssertionError("expected a ValueError for the unknown level")
    except ValueError:
        pass


def test_entry_category_lint():
    for bad in ("Result", "re sult", "1result", "", "result\n"):  # \n: $-anchor trap
        try:
            sitemap.Entry(type=sitemap.LogFile(component="test"), category=bad)
            raise AssertionError(f"expected a ValueError for the category {bad!r}")
        except ValueError:
            pass

    assert (
        sitemap.Entry(type=sitemap.LogFile(component="test"), category="result").category
        == "result"
    )


def test_entry_rejects_unregistered_type_instance():
    class RogueLogFile(sitemap.LogFile):  # subclass: not the class owning the name
        pass

    try:
        sitemap.Entry(type=RogueLogFile(component="test"))
        raise AssertionError("expected a TypeError for the unregistered subclass")
    except TypeError:
        pass


def test_required_metadata_field_cannot_be_none():
    try:
        sitemap.Entry(type=sitemap.PrometheusDatabase(time_range=None))
        raise AssertionError("expected a ValueError for the None required field")
    except ValueError as e:
        assert "time_range" in str(e)


def test_entry_requires_sitemap_type_instance():
    for bad in (None, "log_file", sitemap.LogFile):
        try:
            sitemap.Entry(type=bad)
            raise AssertionError("expected a TypeError")
        except TypeError:
            pass


# --------------------------------------------------------------------------------------
# register()
# --------------------------------------------------------------------------------------


def test_register_resolves_relative_and_absolute():
    relative = sitemap.register(
        "rules.yaml", type=sitemap.ManifestBundle(resource="prometheusrule", origin="source")
    )
    absolute = sitemap.register(
        _artifact_dir() / "rules.yaml",
        type=sitemap.ManifestBundle(resource="prometheusrule", origin="source"),
    )

    assert relative == absolute == _artifact_dir() / "rules.yaml"


def test_register_rejects_escape_from_artifact_dir():
    try:
        sitemap.register(
            "../../outside.yaml",
            type=sitemap.ManifestBundle(resource="prometheusrule", origin="source"),
        )
        raise AssertionError("expected a ValueError")
    except ValueError as e:
        assert "outside the artifact dir" in str(e)


def test_register_trailing_slash_normalized():
    sitemap.register(
        "prometheus_data/",
        type=sitemap.PrometheusDatabase(
            time_range=("2026-12-01T10:00:00+00:00", "2026-12-01T10:20:00+00:00")
        ),
    )
    sitemap.register(
        "prometheus_data",
        type=sitemap.PrometheusDatabase(
            time_range=("2026-12-01T10:00:00+00:00", "2026-12-01T10:20:00+00:00")
        ),
    )  # same entry, idempotent

    assert list(writer._BUFFER[_artifact_dir().resolve()]) == ["prometheus_data"]


def test_register_idempotent_and_conflicting():
    entry_args = {"type": sitemap.KpiTable(metrics=("tps",))}

    first = sitemap.register("kpi.csv", **entry_args)
    again = sitemap.register("kpi.csv", **entry_args)
    assert first == again  # no-op on identical re-registration (retry-safe)

    try:
        sitemap.register("kpi.csv", type=sitemap.KpiTable(metrics=("p99",)))
        raise AssertionError("expected a ValueError for the conflicting registration")
    except ValueError as e:
        assert "Conflicting sitemap registrations" in str(e)


def test_register_producer_is_call_site():
    sitemap.register("kpi.csv", type=sitemap.KpiTable(metrics=("tps",)))
    producer = writer._BUFFER[_artifact_dir().resolve()]["kpi.csv"][1]

    assert producer.startswith("projects/core/tests/test_sitemap.py:")
    line = int(producer.rsplit(":", 1)[1])
    assert line > 0


# --------------------------------------------------------------------------------------
# flush()
# --------------------------------------------------------------------------------------


def _seed_framework_files():
    _artifact_dir().joinpath("task.log").write_text("log\n")
    _artifact_dir().mkdir(parents=True, exist_ok=True)
    meta = _artifact_dir() / "_meta"
    meta.mkdir(exist_ok=True)
    meta.joinpath("metadata.yaml").write_text("execution_metadata: {}\n")
    meta.joinpath("restart.sh.txt").write_text("#!/bin/bash\n")
    meta.joinpath("env.txt").write_text("A=b\n")


def test_flush_seeds_framework_entries():
    _seed_framework_files()

    document = _flushed()

    assert document["schema_version"] == 1
    task_log = _entry(document, "task.log")
    assert task_log["type"] == "log_file"
    assert task_log["format"] == "text"
    assert task_log["level"] == "info"
    assert task_log["category"] == "diagnostic"
    assert task_log["metadata"] == {"component": "command"}

    assert _entry(document, "_meta/metadata.yaml")["level"] == "debug"
    assert _entry(document, "_meta/restart.sh.txt")["type"] == "script"
    # only existing files are seeded
    assert "task-always.log" not in document["entries"]
    assert "FAILURE.txt" not in document["entries"]


def test_flush_seeds_failure_and_always_logs_when_present():
    _seed_framework_files()
    _artifact_dir().joinpath("task-always.log").write_text("always\n")
    _artifact_dir().joinpath("FAILURE.txt").write_text("failed\n")

    document = _flushed()

    assert _entry(document, "task-always.log")["optional"] is True
    failure = _entry(document, "FAILURE.txt")
    assert failure["level"] == "critical"
    assert failure["optional"] is True  # absent on healthy runs, the verdict when present


def test_flush_validates_existence():
    _seed_framework_files()
    sitemap.register("never-written.csv", type=sitemap.KpiTable(metrics=("tps",)))

    try:
        sitemap.flush()
        raise AssertionError("expected a ValueError for the missing file")
    except ValueError as e:
        assert "never-written.csv" in str(e)


def test_flush_degrades_when_task_failed():
    """The sitemap of a failed run is the most valuable one: publish what exists."""
    _seed_framework_files()
    sitemap.register("never-written.csv", type=sitemap.KpiTable(metrics=("tps",)))
    sitemap.register("partial.csv", type=sitemap.KpiTable(metrics=("tps",)), optional=True)
    (_artifact_dir() / "partial.csv").write_text("tps\n")

    document = yaml.safe_load(sitemap.flush(task_failed=True).read_text())

    assert "never-written.csv" not in document["entries"]
    assert _entry(document, "partial.csv")["optional"] is True
    assert _entry(document, "task.log")["type"] == "log_file"


def test_flush_allows_optional_missing():
    _seed_framework_files()
    sitemap.register("partial-results.csv", type=sitemap.KpiTable(metrics=("tps",)), optional=True)

    document = _flushed()

    assert _entry(document, "partial-results.csv")["optional"] is True


def test_flush_materializes_derived_fields():
    _seed_framework_files()
    (_artifact_dir() / "prometheus_data").mkdir(exist_ok=True)
    sitemap.register(
        "prometheus_data/",
        type=sitemap.PrometheusDatabase(
            time_range=("2026-12-01T10:00:00+00:00", "2026-12-01T10:20:00+00:00")
        ),
        description="Cluster metrics scraped during the capture window",
    )

    entry = _entry(_flushed(), "prometheus_data")

    assert entry["type"] == "prometheus_database"
    assert entry["description"] == "Cluster metrics scraped during the capture window"
    assert entry["format"] == "prometheus-tsdb"  # type default
    assert entry["level"] == "info"  # type default
    assert entry["category"] == "telemetry"  # type default
    assert entry["metadata"] == {
        "time_range": ["2026-12-01T10:00:00+00:00", "2026-12-01T10:20:00+00:00"]
    }
    assert "scrape_interval" not in entry["metadata"]  # None-valued fields omitted
    assert entry["producer"].startswith("projects/core/tests/test_sitemap.py:")


def test_flush_format_falls_back_to_suffix():
    _seed_framework_files()
    (_artifact_dir() / "summary.json").write_text("{}\n")
    sitemap.register("summary.json", type=sitemap.ConfigFile())  # no default_format

    assert _entry(_flushed(), "summary.json")["format"] == "json"


def test_flush_pops_the_buffer():
    _seed_framework_files()
    payload = sitemap.register("kpi.csv", type=sitemap.KpiTable(metrics=("tps",)))
    payload.write_text("tps\n")

    assert "kpi.csv" in writer._BUFFER[_artifact_dir().resolve()]  # buffered, not yet published

    document = _flushed()

    assert _entry(document, "kpi.csv")["type"] == "kpi_table"
    # this command's registrations were consumed by the successful publication;
    # other tests' dirs may hold their own residue
    assert _artifact_dir().resolve() not in writer._BUFFER


def test_flush_keeps_the_buffer_when_publication_fails(monkeypatch):
    _seed_framework_files()
    payload = sitemap.register("kpi.csv", type=sitemap.KpiTable(metrics=("tps",)))
    payload.write_text("tps\n")

    real_dump = writer._dump

    def failing_dump(*dump_args, **dump_kwargs):
        monkeypatch.setattr(writer, "_dump", real_dump)  # fail once, then behave
        raise RuntimeError("dump failed")

    monkeypatch.setattr(writer, "_dump", failing_dump)
    try:
        sitemap.flush()
        raise AssertionError("expected the dump failure to propagate")
    except RuntimeError:
        pass

    # the registrations survive a failed publication, and are consumed by the retry
    assert "kpi.csv" in writer._BUFFER[_artifact_dir().resolve()]
    document = _flushed()
    assert _entry(document, "kpi.csv")["type"] == "kpi_table"
    assert _artifact_dir().resolve() not in writer._BUFFER


def test_dump_failure_preserves_the_previous_sitemap(monkeypatch):
    _seed_framework_files()
    first_path = sitemap.flush()
    assert first_path is not None  # a valid sitemap is already on disk
    first_document = yaml.safe_load(first_path.read_text())

    def broken_dump(document, handle, **kwargs):
        handle.write("schema_version: 1\nentries: {par")  # crash mid-serialization
        raise RuntimeError("crashed mid-dump")

    monkeypatch.setattr(writer.yaml, "safe_dump", broken_dump)
    payload = sitemap.register("kpi.csv", type=sitemap.KpiTable(metrics=("tps",)))
    payload.write_text("tps\n")
    try:
        sitemap.flush()
        raise AssertionError("expected the dump failure to propagate")
    except RuntimeError:
        pass

    # the previous sitemap is intact, not truncated, and no temporary file leaks
    sitemap_path = _artifact_dir() / writer.SITEMAP_RELPATH
    assert yaml.safe_load(sitemap_path.read_text()) == first_document
    assert not list(sitemap_path.parent.glob("*.tmp"))


def test_user_notification_registers_its_files():
    from projects.core.dsl import user_notification

    _seed_framework_files()
    user_notification.warning("maas-api-key-too-long", "the key is too long")
    user_notification.error("token-refresh-failed", "boom")

    document = _flushed()

    warning = _entry(document, "_user_notification/000__warning__maas-api-key-too-long.txt")
    assert warning["type"] == "notification_file"
    assert warning["level"] == "warning"
    assert (
        _entry(document, "_user_notification/001__error__token-refresh-failed.txt")["level"]
        == "critical"
    )
    # the directory entry is a directory: no text parse hint on it
    directory = _entry(document, "_user_notification")
    assert directory["type"] == "notification_directory"
    assert "format" not in directory


def test_user_notification_registers_with_a_relative_artifact_dir(tmp_path, monkeypatch):
    """A relative ARTIFACT_DIR must not make the registration path double itself."""
    from projects.core.dsl import user_notification

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(env, "_GLOBAL_ARTIFACT_DIR", Path("artifact"))
    _seed_framework_files()

    result = user_notification.warning("relative-dir", "the artifact dir is relative")
    assert result is not None

    buffered = writer._BUFFER[(tmp_path / "artifact").resolve()]
    assert list(buffered) == ["_user_notification/000__warning__relative-dir.txt"]


# --------------------------------------------------------------------------------------
# DSL runtime integration
# --------------------------------------------------------------------------------------


def _flushed_by_runtime() -> dict:
    """The sitemap written by execute_tasks in its nested command artifact dir."""
    candidates = list(_artifact_dir().glob("*__*/_meta/sitemap.yaml"))
    assert candidates, "expected the runtime to write a nested _meta/sitemap.yaml"
    sitemap_path = max(candidates, key=lambda p: p.stat().st_mtime)
    return yaml.safe_load(sitemap_path.read_text())


def test_execute_tasks_flushes_the_sitemap():
    reset_script_manager()

    @task
    def write_payload(args, ctx):
        payload = sitemap.register("kpi.csv", type=sitemap.KpiTable(metrics=("tps",)))
        payload.write_text("tps\n")

    execute_tasks({"write_payload": write_payload})

    document = _flushed_by_runtime()

    entry = _entry(document, "kpi.csv")
    assert entry["type"] == "kpi_table"
    assert entry["metadata"] == {"metrics": ["tps"]}
    # the framework-seeded entries ride along
    assert _entry(document, "task.log")["type"] == "log_file"
    assert _entry(document, "_meta/metadata.yaml")["type"] == "config_file"


def test_execute_tasks_flushes_the_sitemap_on_failure():
    reset_script_manager()

    @task
    def failing(args, ctx):
        sitemap.register("partial.csv", type=sitemap.KpiTable(metrics=("tps",)), optional=True)
        raise RuntimeError("boom")

    with pytest.raises(TaskExecutionError):
        execute_tasks({"failing": failing})

    document = _flushed_by_runtime()

    assert _entry(document, "partial.csv")["optional"] is True
    assert _entry(document, "task.log")["type"] == "log_file"


def test_execute_tasks_surfaces_a_sitemap_flush_failure(monkeypatch):
    """A sitemap failure must not mask the command result, but must be visible."""
    from projects.core.dsl import runtime

    reset_script_manager()

    @task
    def ok(args, ctx):
        return "fine"

    def broken_flush(*args, **kwargs):
        raise RuntimeError("sitemap flush exploded")

    monkeypatch.setattr(runtime.sitemap, "flush", broken_flush)
    execute_tasks({"ok": ok})  # the command result is preserved

    notifications = list(_artifact_dir().glob("*__*/_user_notification/*sitemap*"))
    assert notifications, "expected a user notification for the sitemap flush failure"


# --------------------------------------------------------------------------------------
# write()
# --------------------------------------------------------------------------------------


def test_write_standalone(tmp_path):
    step_dir = tmp_path / "step"
    step_dir.mkdir()
    (step_dir / "config.yaml").write_text("a: b\n")
    (step_dir / "kpi.csv").write_text("tps\n1\n")

    path = sitemap.write(
        step_dir,
        {
            "config.yaml": sitemap.ConfigFile(),
            "kpi.csv": sitemap.Entry(
                type=sitemap.KpiTable(metrics=("tps",)), description="bench results"
            ),
        },
    )

    document = yaml.safe_load(path.read_text())
    assert path == step_dir / "_meta" / "sitemap.yaml"
    assert document["schema_version"] == 1
    assert _entry(document, "config.yaml")["type"] == "config_file"
    assert _entry(document, "kpi.csv")["description"] == "bench results"
    # producer attributed to this call site, not the sitemap package
    assert _entry(document, "kpi.csv")["producer"].startswith(
        "projects/core/tests/test_sitemap.py:"
    )


def test_write_validates_existence(tmp_path):
    step_dir = tmp_path / "step"
    step_dir.mkdir()

    try:
        sitemap.write(step_dir, {"gone.yaml": sitemap.ConfigFile()})
        raise AssertionError("expected a ValueError for the missing file")
    except ValueError as e:
        assert "gone.yaml" in str(e)


def test_write_rejects_absolute_entry_path(tmp_path):
    step_dir = tmp_path / "step"
    step_dir.mkdir()
    elsewhere = tmp_path / "elsewhere.yaml"
    elsewhere.write_text("a: b\n")

    try:
        sitemap.write(step_dir, {str(elsewhere): sitemap.ConfigFile()})
        raise AssertionError("expected a ValueError for the absolute entry path")
    except ValueError as e:
        assert "relative" in str(e)


def test_write_rejects_escaping_entry_path(tmp_path):
    step_dir = tmp_path / "step"
    step_dir.mkdir()
    (tmp_path / "outside.yaml").write_text("a: b\n")

    try:
        sitemap.write(step_dir, {"../outside.yaml": sitemap.ConfigFile()})
        raise AssertionError("expected a ValueError for the escaping entry path")
    except ValueError as e:
        assert "outside the sitemap directory" in str(e)


def test_write_rejects_empty(tmp_path):
    try:
        sitemap.write(tmp_path, {})
        raise AssertionError("expected a ValueError")
    except ValueError as e:
        assert "empty" in str(e)
