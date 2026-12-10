"""Tests for the failure-notification name collector (ci.get_failure_notification_names).

Notification files whose name ends with '-failed' report a soft-failed
subsystem; the collector is what lets a phase fail on them without
discarding the run's results.
"""

import pytest

from projects.core.library import ci as ci_lib
from projects.core.library import env


@pytest.fixture(autouse=True)
def _isolated_artifact_base(tmp_path, monkeypatch):
    # BASE_ARTIFACT_DIR is immutable after the first env.init() in a session,
    # which would leak notifications between tests: point it at a fresh dir.
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", tmp_path / "artifacts")


def test_no_notifications_dir_returns_empty():
    assert ci_lib.get_failure_notification_names() == []


def test_collects_failure_notification_name():
    ci_lib.add_notification_file("profiler-failed", "Profiler phase failed")

    assert ci_lib.get_failure_notification_names() == ["profiler-failed"]


def test_ignores_non_failure_notifications():
    ci_lib.add_notification_file("profiler-failed", "Profiler phase failed")
    ci_lib.add_notification_file("MISSING_CRDS", "some CRDs are missing")
    ci_lib.add_notification_file("nightly-triggered", "nightly job triggered")
    ci_lib.add_notification_file("DASHBOARD_CSV_SYNC_FAILED", "sync failed")

    assert ci_lib.get_failure_notification_names() == ["profiler-failed"]


def test_collects_and_sorts_multiple_failures():
    ci_lib.add_notification_file("comparison-notification-failed", "analysis failed")
    ci_lib.add_notification_file("profiler-failed", "Profiler phase failed")

    # The 000__/001__ index prefixes must be stripped from the names.
    assert ci_lib.get_failure_notification_names() == [
        "comparison-notification-failed",
        "profiler-failed",
    ]
