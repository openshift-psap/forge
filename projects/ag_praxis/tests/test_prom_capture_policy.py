"""Tests for the Prometheus capture failure policy of the ag_praxis test phase."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from projects.ag_praxis.orchestration import test_phase


def _mock_prom_capture(monkeypatch, *, fail_on_error, capture=None):
    """Mock the prom capture, notification and config lookups.

    Returns the list of (name, message) notifications that were published.
    """
    notifications = []

    if capture is None:

        def capture(start_time, end_time):
            raise RuntimeError("dump truncated")

    monkeypatch.setattr("projects.cluster.library.prom.collection.capture_prometheus", capture)
    monkeypatch.setattr(test_phase.env, "NextArtifactDir", lambda name: nullcontext())
    monkeypatch.setattr(
        test_phase.ci,
        "add_notification_file",
        lambda name, message: notifications.append((name, message)),
    )
    # Patch the 'project' attribute on the config module: config.project is None
    # until config.init() runs, which never happens in the test process.
    monkeypatch.setattr(
        test_phase.config,
        "project",
        SimpleNamespace(get_config=lambda key: {"prom.capture.fail_on_error": fail_on_error}[key]),
    )

    return notifications


def test_prom_capture_failure_continues_and_notifies(monkeypatch):
    """A capture failure publishes a notification and the test keeps going."""
    notifications = _mock_prom_capture(monkeypatch, fail_on_error=False)

    test_phase._capture_prom_metrics("start", "end", "maas/default")

    assert len(notifications) == 1
    name, message = notifications[0]
    assert name == "prom-capture-failed"
    assert "maas/default" in message
    assert "prom.capture.fail_on_error" in message


def test_prom_capture_failure_raises_when_configured(monkeypatch):
    """prom.capture.fail_on_error restores the hard failure."""
    notifications = _mock_prom_capture(monkeypatch, fail_on_error=True)

    with pytest.raises(RuntimeError, match="dump truncated"):
        test_phase._capture_prom_metrics("start", "end", "maas/ipp")

    assert notifications == []


def test_prom_capture_success_does_not_notify(monkeypatch):
    """A successful capture publishes nothing."""
    notifications = _mock_prom_capture(
        monkeypatch, fail_on_error=False, capture=lambda start_time, end_time: None
    )

    test_phase._capture_prom_metrics("start", "end", "maas/default")

    assert notifications == []
