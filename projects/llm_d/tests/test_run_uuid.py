from __future__ import annotations

import uuid

import pytest

from projects.llm_d.orchestration import test_phase


class _FakeProject:
    def __init__(self, values: dict) -> None:
        self.values = values
        self.config = values

    def get_config(self, key: str, default=None, **kwargs):
        return self.values.get(key, default)

    def set_config(self, key: str, value, **kwargs) -> None:
        self.values[key] = value


@pytest.fixture
def project(monkeypatch):
    def _install(run_uuid: str | None) -> _FakeProject:
        fake = _FakeProject({"runtime.run_uuid": run_uuid})
        monkeypatch.setattr(test_phase.config, "project", fake, raising=False)
        return fake

    return _install


def test_run_uuid_is_generated_once_per_job(project) -> None:
    fake = project(None)

    first = test_phase.get_run_uuid()

    assert uuid.UUID(first)
    assert fake.values["runtime.run_uuid"] == first
    assert test_phase.get_run_uuid() == first


def test_run_uuid_uses_the_configured_value(project) -> None:
    project("configured-uuid")

    assert test_phase.get_run_uuid() == "configured-uuid"


def test_test_labels_carry_the_job_run_uuid(project, monkeypatch, tmp_path) -> None:
    project("configured-uuid")
    monkeypatch.setattr(test_phase.env, "ARTIFACT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(test_phase.runtime_config, "get_model_name", lambda: "model")
    monkeypatch.setattr(test_phase.runtime_config, "get_deployment_profile_name", lambda: "prof")
    monkeypatch.setattr(test_phase.runtime_config, "get_benchmark_keys", lambda: [])
    monkeypatch.setattr(test_phase, "extract_kpi_labels_from_config", lambda: {})
    created = {}

    def _create_test_metadata(artifact_dir, labels, **kwargs) -> None:
        created["labels"] = labels

    monkeypatch.setattr(test_phase, "create_test_metadata", _create_test_metadata)

    test_phase.create_test_labels()

    assert created["labels"]["run_uuid"] == "configured-uuid"
