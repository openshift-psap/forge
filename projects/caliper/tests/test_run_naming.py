from pathlib import Path

import pytest
import yaml

from projects.caliper.engine.constants import METADATA_FILE
from projects.caliper.orchestration import export


class _FakeConfig:
    def __init__(self, values):
        self.values = values

    def get_config(self, key, default=None, print=True, warn=True):
        return self.values.get(key, default)


def _write_labels(directory: Path, labels: dict[str, str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / METADATA_FILE).write_text(
        yaml.safe_dump({"version": "1", "labels": labels}, sort_keys=False),
        encoding="utf-8",
    )


def test_shared_fields_include_fjob_and_pull_request(monkeypatch):
    monkeypatch.setenv("FJOB_NAME", "forge-mlflow-20261228-143012")
    monkeypatch.setenv("PULL_NUMBER", "642")
    monkeypatch.setattr(
        export.config,
        "project",
        _FakeConfig(
            {
                "ci_job.display_name": "MLflow PR 642",
                "ci_job.owner": "alice",
            }
        ),
    )

    fields = export._shared_run_naming_fields()

    assert fields["fjob_name"] == "forge-mlflow-20261228-143012"
    assert fields["fjob_display_name"] == "MLflow PR 642"
    assert fields["fjob_owner"] == "alice"
    assert fields["pull_number"] == "642"
    assert export._run_naming_timestamp() == "20261228-143012"


def test_timestamp_falls_back_to_current_utc(monkeypatch):
    monkeypatch.delenv("FJOB_NAME", raising=False)
    monkeypatch.setattr(export, "_current_timestamp", lambda: "20261228-120000")

    assert export._run_naming_timestamp() == "20261228-120000"


def test_user_fields_resolve_supported_sources(monkeypatch):
    monkeypatch.setenv("PULL_NUMBER", "642")
    monkeypatch.setattr(
        export.config,
        "project",
        _FakeConfig({"ci_job.owner": "alice"}),
    )
    labels = {"agents": "1024"}
    specs = {
        "pr_number": {"env": "PULL_NUMBER"},
        "owner": {"config": "ci_job.owner"},
        "agent_count": {"label": "agents"},
        "team": {"literal": "performance"},
        "region": "eu",
        "missing": {"env": "NOT_SET", "default": "fallback"},
    }

    assert export._resolve_user_fields(specs, labels) == {
        "pr_number": "642",
        "owner": "alice",
        "agent_count": "1024",
        "team": "performance",
        "region": "eu",
        "missing": "fallback",
    }


def test_user_fields_reject_ambiguous_sources():
    with pytest.raises(ValueError, match="exactly one"):
        export._resolve_user_fields({"bad": {"env": "A", "literal": "x"}}, {})

    with pytest.raises(ValueError, match="must be a mapping"):
        export._resolve_user_fields(["not", "a", "mapping"], {})


def test_existing_templates_remain_backward_compatible(tmp_path, monkeypatch):
    monkeypatch.setenv("FJOB_NAME", "forge-mlflow-20261228-143012")
    first = tmp_path / "002__mlflow-replay_upstream_agents-1024_workers-8"
    second = tmp_path / "003__mlflow-replay_upstream_agents-1024_workers-8"
    labels = {"mode": "upstream", "agents": "1024", "workers": "8"}
    _write_labels(first, labels)
    _write_labels(second, labels)
    config = {
        "run_naming": {
            "prefix": "forge-mlflow-pr",
            "parent_run": "{prefix}-{timestamp}",
            "child_run": ("{prefix}-{mode}-agents-{agents}-workers-{workers}-{timestamp}"),
        }
    }

    result = export.resolve_run_names([first, second], config)

    assert result["parent_run_name"] == "forge-mlflow-pr-20261228-143012"
    assert result["child_run_names"][first] == (
        "002__forge-mlflow-pr-upstream-agents-1024-workers-8-20261228-143012"
    )
    assert result["child_run_names"][second] == (
        "003__forge-mlflow-pr-upstream-agents-1024-workers-8-20261228-143012"
    )


def test_resolve_run_names_supports_shared_and_user_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("FJOB_NAME", "forge-mlflow-20261228-143012")
    monkeypatch.setenv("PULL_NUMBER", "642")
    monkeypatch.setattr(
        export.config,
        "project",
        _FakeConfig({"ci_job.owner": "alice"}),
    )
    first = tmp_path / "002__mlflow-replay_upstream_agents-1024_workers-8_ref-3f12af5a"
    second = tmp_path / "003__mlflow-replay_upstream_agents-1024_workers-8_ref-72b12ed1"
    labels = {"mode": "upstream", "agents": "1024", "workers": "8"}
    _write_labels(first, labels)
    _write_labels(second, labels)
    config = {
        "run_naming": {
            "prefix": "forge-mlflow-pr",
            "fields": {
                "pr_number": {"env": "PULL_NUMBER"},
                "owner": {"config": "ci_job.owner"},
            },
            "parent_run": "{prefix}-{pr_number}-{timestamp}",
            "child_run": ("{prefix}-{pr_number}-{mode}-agents-{agents}-{owner}-{timestamp}"),
        }
    }

    result = export.resolve_run_names([first, second], config)

    assert result["parent_run_name"] == "forge-mlflow-pr-642-20261228-143012"
    assert result["child_run_names"][first] == (
        "002__forge-mlflow-pr-642-upstream-agents-1024-alice-20261228-143012"
    )
    assert result["child_run_names"][second] == (
        "003__forge-mlflow-pr-642-upstream-agents-1024-alice-20261228-143012"
    )


def test_single_run_template_uses_shared_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("FJOB_NAME", raising=False)
    monkeypatch.setenv("PULL_NUMBER", "642")
    monkeypatch.setattr(export, "_current_timestamp", lambda: "20261228-120000")
    run_dir = tmp_path / "002__mlflow-replay_upstream_agents-1024_workers-8"
    _write_labels(run_dir, {"mode": "upstream"})
    config = {
        "run_naming": {
            "prefix": "forge-mlflow-pr",
            "single_run": "{prefix}-{pull_number}-{timestamp}",
        }
    }

    result = export.resolve_run_names([run_dir], config)

    assert result["single_run_name"] == "forge-mlflow-pr-642-20261228-120000"
