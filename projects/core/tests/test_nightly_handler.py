"""Tests for nightly Fournos job setup."""

from projects.core.nightly.handler import _get_forge_job_env


def test_explicit_sha_takes_precedence(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _get_forge_job_env("configured-sha", 456) == {"PULL_PULL_SHA": "configured-sha"}


def test_explicit_pr_number_takes_precedence_over_parent_sha(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")

    assert _get_forge_job_env(None, 456) == {"PULL_NUMBER": "456"}


def test_inherits_parent_resolved_sha(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _get_forge_job_env(None, None) == {"PULL_PULL_SHA": "parent-sha"}


def test_inherits_parent_pr_number_if_sha_is_unavailable(monkeypatch):
    monkeypatch.delenv("PULL_PULL_SHA", raising=False)
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _get_forge_job_env(None, None) == {"PULL_NUMBER": "123"}


def test_uses_image_commit_when_no_ref_is_configured_or_inherited(monkeypatch):
    monkeypatch.delenv("PULL_PULL_SHA", raising=False)
    monkeypatch.delenv("PULL_NUMBER", raising=False)

    assert _get_forge_job_env(None, None) == {}
