"""AG Praxis Slack notification provider for nightly pipeline completion.

Posted from the export-artifacts step (see ci.py) to the channel configured
in ``notifications.slack.channel_id`` (config.d/notifications.yaml):

- the nightly *test* run -- the ephemeral-cluster child job spawned by the
  recurring nightly job (identified by the ``nightly`` preset,
  ``test.sweep == "nightly"``): every run, success or failure;
- the nightly *status* run -- the recurring parent job itself (identified by
  ``ci_job.pipeline == "nightly"``): failures only, so the frequent no-op
  nights (no new RHOAI version) stay silent;
- PR-triggered runs: never -- they already report on their GitHub PR, and a
  manual run with the ``nightly`` preset is treated as a nightly test run.
"""

from __future__ import annotations

import logging
import os

from projects.core.library import env
from projects.core.notifications.helpers import extract_mlflow_url, read_test_duration
from projects.core.notifications.provider import (
    NotificationContext,
    SlackNotificationProvider,
    collect_failure_errors,
    collect_notification_files,
    collect_step_failure_summaries,
)

logger = logging.getLogger(__name__)

_FAILED_FINISH_REASONS = ("failed", "export failed", "aborted")


def _run_failed(context: NotificationContext) -> bool:
    status = context.status or {}
    return context.finish_reason in _FAILED_FINISH_REASONS or not status.get("success", False)


class PraxisSlackProvider(SlackNotificationProvider):
    """Sends ag_praxis nightly pipeline completion notifications to Slack."""

    def get_channel_id(self) -> str:
        from projects.core.library import config

        channel_id = config.project.get_config(
            "notifications.slack.channel_id", "", print=False, warn=False
        )
        if not channel_id:
            raise ValueError(
                "notifications.slack.channel_id is not set -- cannot post the ag_praxis "
                "Slack notification (declare it in "
                "projects/ag_praxis/orchestration/config.d/notifications.yaml)"
            )
        return channel_id

    def _is_nightly_test_run(self) -> bool:
        """The child job of the nightly pipeline: the actual test run."""
        from projects.core.library import config

        return config.project.get_config("test.sweep") == "nightly"

    def _is_nightly_status_run(self) -> bool:
        """The parent job of the nightly pipeline: the version-status check."""
        from projects.core.library import config

        return config.project.get_config("ci_job.pipeline") == "nightly"

    def should_notify(self, context: NotificationContext) -> bool:
        if self._is_nightly_test_run():
            return True

        if self._is_nightly_status_run():
            return _run_failed(context)

        return False

    def reply_broadcast(self, context: NotificationContext) -> bool:
        return False

    def format_message(self, context: NotificationContext) -> str:
        status_run = self._is_nightly_status_run()

        if status_run:
            emoji, title = ":x:", "AG Praxis nightly status check failed"
        elif _run_failed(context):
            emoji, title = ":x:", "AG Praxis nightly failed"
        else:
            emoji, title = ":white_check_mark:", "AG Praxis nightly succeeded"

        parts = [f"{emoji} *{title}*\n"]

        step_failures = collect_step_failure_summaries(env.BASE_ARTIFACT_DIR.parent)
        if step_failures:
            parts.extend(step_failures)
            parts.append("")

        test_desc, _regular_notifs, _failure_reviews = collect_notification_files(
            env.BASE_ARTIFACT_DIR.parent
        )
        if test_desc:
            parts.append(test_desc)
            parts.append("")

        parts.append(self._format_metadata(context, status_run))

        return "\n".join(parts).rstrip("\n")

    def _format_metadata(self, context: NotificationContext, status_run: bool) -> str:
        from projects.core.library import config

        lines = []

        if job_id := os.environ.get("FJOB_NAME", ""):
            lines.append(f"*Job:* `{job_id}`")

        if not status_run:
            # Human-readable RHOAI version, overridden by the nightly handler
            # from the resolved catalog image (nightly.forge.version_key and
            # the receiver overrides, see projects/core/nightly/handler.py).
            version = config.project.get_config(
                "cpt.kpi.labels.product_version", "", print=False, warn=False
            )
            if version:
                lines.append(f"*Version:* {version}")

            if duration := read_test_duration(context):
                lines.append(f"*Duration:* {duration}")

        if mlflow_url := extract_mlflow_url(context):
            lines.append(f"*MLflow:* <{mlflow_url}|View Run>")

        return "\n".join(lines)

    def format_thread_replies(self, context: NotificationContext) -> list[str]:
        _test_desc, regular_notifs, failure_reviews = collect_notification_files(
            env.BASE_ARTIFACT_DIR.parent
        )

        replies = []

        if regular_notifs:
            notif_parts = ["*Notifications:*"]
            for notif in regular_notifs:
                notif_parts.append("")
                notif_parts.append(notif)
            replies.append("\n".join(notif_parts).rstrip("\n"))

        if not _run_failed(context):
            return replies

        collected_errors = collect_failure_errors(env.BASE_ARTIFACT_DIR.parent)
        if not collected_errors:
            logger.warning(
                "No failure errors collected, falling back to finish_reason=%r",
                context.finish_reason,
            )
            collected_errors = context.finish_reason
        error_text = "```\n" + collected_errors + "\n```"

        error_parts = ["*Error:*"]
        for review in failure_reviews:
            error_parts.append("")
            error_parts.append(review)
            error_parts.append("")
        error_parts.append(error_text)
        replies.append("\n".join(error_parts).rstrip("\n"))

        return replies
