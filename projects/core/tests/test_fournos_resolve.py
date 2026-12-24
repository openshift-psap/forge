"""Tests for the FournosJob resolver's pipeline selection."""

from __future__ import annotations

import pytest

from projects.core.ci_entrypoint import fournos_resolve
from projects.core.library import config


class _FakeProjectConfig:
    def __init__(self, pipeline):
        self._pipeline = pipeline

    def get_config(self, jsonpath, *args, **kwargs):
        assert jsonpath == "ci_job.pipeline"
        return self._pipeline


@pytest.fixture
def _fake_config(monkeypatch):
    def _install(pipeline):
        monkeypatch.setattr(config, "project", _FakeProjectConfig(pipeline))

    return _install


def test_resolve_pipeline_switches_the_spec_pipeline(_fake_config) -> None:
    _fake_config("nightly")
    spec = {"pipeline": "forge-full"}

    fournos_resolve._resolve_pipeline(spec)

    assert spec["pipeline"] == "nightly"


def test_resolve_pipeline_is_a_noop_when_already_matching(_fake_config) -> None:
    _fake_config("nightly")
    spec = {"pipeline": "nightly"}

    fournos_resolve._resolve_pipeline(spec)

    assert spec["pipeline"] == "nightly"


def test_resolve_pipeline_is_a_noop_without_config_value(_fake_config) -> None:
    _fake_config(None)
    spec = {"pipeline": "forge-full"}

    fournos_resolve._resolve_pipeline(spec)

    assert spec["pipeline"] == "forge-full"


def test_resolve_pipeline_fills_an_empty_spec(_fake_config) -> None:
    """Dry-run/TTY mode resolves without an existing FournosJob."""
    _fake_config("nightly")
    spec = {}

    fournos_resolve._resolve_pipeline(spec)

    assert spec["pipeline"] == "nightly"
