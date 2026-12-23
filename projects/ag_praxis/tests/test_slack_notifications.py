"""Tests for the ag_praxis nightly Slack notification provider."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from projects.ag_praxis.orchestration import slack_provider
from projects.core.library import config, env
from projects.core.notifications.provider import NotificationContext

_UNSET = object()


def _setup_config(monkeypatch, values: dict) -> None:
    def get_config(key, default=_UNSET, **_kwargs):
        # Mimic projects.core.library.config.get_config: a default value is
        # returned for missing keys, no default raises.
        if key in values:
            return values[key]
        if default is _UNSET:
            raise KeyError(key)
        return default

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(get_config=get_config),
    )


def _setup_env(monkeypatch, tmp_path, *, notifs=("", [], []), step_failures=None) -> None:
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", tmp_path / "export")
    monkeypatch.setattr(slack_provider, "collect_notification_files", lambda _: notifs)
    monkeypatch.setattr(
        slack_provider, "collect_step_failure_summaries", lambda _: step_failures or []
    )
    monkeypatch.setattr(slack_provider, "extract_mlflow_url", lambda _ctx: "")
    monkeypatch.setattr(slack_provider, "read_test_duration", lambda _ctx: "")


def _context(success: bool, finish_reason: str | None = None) -> NotificationContext:
    return NotificationContext(
        status={"success": success},
        finish_reason=finish_reason or ("completed" if success else "failed"),
        project_name="ag_praxis",
    )


# Keys the provider probes: test.sweep / ci_job.pipeline for the gating,
# cpt.kpi.labels.product_version for the version line (declared in the real
# config by config.d/cpt.yaml).
NIGHTLY_TEST = {
    "test.sweep": "nightly",
    "ci_job.pipeline": None,
    "cpt.kpi.labels.product_version": "RHOAI-3.7.0-nightly.2026-12-22",
}
NIGHTLY_STATUS = {"test.sweep": "smoke", "ci_job.pipeline": "nightly"}
PR_RUN = {"test.sweep": "smoke", "ci_job.pipeline": "forge-full"}


class TestShouldNotify:
    @pytest.mark.parametrize("success", [True, False])
    def test_nightly_test_run_notifies_on_success_and_failure(self, monkeypatch, tmp_path, success):
        _setup_config(monkeypatch, NIGHTLY_TEST)
        _setup_env(monkeypatch, tmp_path)

        assert slack_provider.PraxisSlackProvider().should_notify(_context(success))

    @pytest.mark.parametrize(
        ("success", "expected"),
        [(False, True), (True, False)],
    )
    def test_nightly_status_run_notifies_only_on_failure(
        self, monkeypatch, tmp_path, success, expected
    ):
        _setup_config(monkeypatch, NIGHTLY_STATUS)
        _setup_env(monkeypatch, tmp_path)

        assert slack_provider.PraxisSlackProvider().should_notify(_context(success)) is expected

    def test_pr_run_never_notifies(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, PR_RUN)
        _setup_env(monkeypatch, tmp_path)

        provider = slack_provider.PraxisSlackProvider()
        assert provider.should_notify(_context(success=True)) is False
        assert provider.should_notify(_context(success=False)) is False


class TestFormatMessage:
    def test_success_message(self, monkeypatch, tmp_path):
        _setup_config(
            monkeypatch,
            {**NIGHTLY_TEST, "cpt.kpi.labels.product_version": "RHOAI-3.7.0-nightly.2026-12-22"},
        )
        _setup_env(monkeypatch, tmp_path)
        monkeypatch.setattr(slack_provider, "read_test_duration", lambda _ctx: "1h 02m")
        monkeypatch.setenv("FJOB_NAME", "nightly-ag-praxis-abc12")

        message = slack_provider.PraxisSlackProvider().format_message(_context(success=True))

        assert ":white_check_mark: *AG Praxis nightly succeeded*" in message
        assert "*Job:* `nightly-ag-praxis-abc12`" in message
        assert "*Version:* RHOAI-3.7.0-nightly.2026-12-22" in message
        assert "*Duration:* 1h 02m" in message
        assert "failed" not in message.lower()

    def test_failure_message_includes_step_failures(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, NIGHTLY_TEST)
        _setup_env(
            monkeypatch,
            tmp_path,
            step_failures=["• *02__test* — `test_failure` → _benchmark failed_"],
        )

        message = slack_provider.PraxisSlackProvider().format_message(_context(success=False))

        assert ":x: *AG Praxis nightly failed*" in message
        assert "• *02__test* — `test_failure` → _benchmark failed_" in message

    def test_status_run_failure_message(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, NIGHTLY_STATUS)
        _setup_env(monkeypatch, tmp_path)

        message = slack_provider.PraxisSlackProvider().format_message(_context(success=False))

        assert ":x: *AG Praxis nightly status check failed*" in message

    def test_message_includes_mlflow_link(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, NIGHTLY_TEST)
        _setup_env(monkeypatch, tmp_path)
        monkeypatch.setattr(
            slack_provider,
            "extract_mlflow_url",
            lambda _ctx: "https://mlflow.apps.example.com/run/123",
        )

        message = slack_provider.PraxisSlackProvider().format_message(_context(success=True))

        assert "*MLflow:* <https://mlflow.apps.example.com/run/123|View Run>" in message


class TestThreadReplies:
    def test_failure_reply_carries_collected_errors(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, NIGHTLY_TEST)
        _setup_env(monkeypatch, tmp_path)
        monkeypatch.setattr(
            slack_provider, "collect_failure_errors", lambda _: "02__test: guidellm timeout"
        )

        replies = slack_provider.PraxisSlackProvider().format_thread_replies(
            _context(success=False)
        )

        assert len(replies) == 1
        assert "*Error:*" in replies[0]
        assert "```\n02__test: guidellm timeout\n```" in replies[0]

    def test_failure_reply_falls_back_to_finish_reason(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, NIGHTLY_TEST)
        _setup_env(monkeypatch, tmp_path)
        monkeypatch.setattr(slack_provider, "collect_failure_errors", lambda _: "")

        replies = slack_provider.PraxisSlackProvider().format_thread_replies(
            _context(success=False, finish_reason="aborted")
        )

        assert "```\naborted\n```" in replies[0]

    def test_success_has_no_error_reply(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, NIGHTLY_TEST)
        _setup_env(monkeypatch, tmp_path)

        replies = slack_provider.PraxisSlackProvider().format_thread_replies(_context(success=True))

        assert replies == []


class TestGetChannelId:
    def test_missing_channel_id_raises(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, {})

        with pytest.raises(ValueError, match="notifications.slack.channel_id"):
            slack_provider.PraxisSlackProvider().get_channel_id()

    def test_channel_id_from_config(self, monkeypatch, tmp_path):
        _setup_config(monkeypatch, {"notifications.slack.channel_id": "C0BEBS6929L"})

        assert slack_provider.PraxisSlackProvider().get_channel_id() == "C0BEBS6929L"
