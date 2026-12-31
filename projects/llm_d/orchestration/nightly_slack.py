"""Slack completion and KPI change messages for the EPP nightly."""

import os

from projects.core.ci_entrypoint.prepare_ci import CI_METADATA_DIRNAME
from projects.core.library import config
from projects.core.notifications.caliper_slack import (
    CaliperSlackProvider,
    interesting_results,
    load_analyze_report,
)
from projects.core.notifications.helpers import (
    extract_mlflow_url,
    format_kpi_delta,
    format_kpi_value,
    get_test_artifacts_root,
    read_test_duration,
)
from projects.core.notifications.provider import (
    FINISH_REASON_COMPLETED,
    FINISH_REASON_COMPLETED_WITH_CENSORING,
    NotificationContext,
    collect_step_failure_summaries,
    format_notification_content,
)
from projects.llm_d.orchestration.profiler_phase import EPP_S3_WARNING_NOTIFICATION


def _changes(report: dict) -> list[dict]:
    changes = interesting_results(report)
    for row in report.get("results", []):
        if row["verdict"] != "PASS" or row.get("details", {}).get("baseline_mean") != 0:
            continue
        if row["current_value"]["value"] > 0 and row["higher_is_better"]:
            changes.append(row)
    return changes


class EppNightlySlackProvider(CaliperSlackProvider):
    def get_thread_anchor(self, context: NotificationContext) -> None:
        """Use the completion message as the parent of this run's replies."""
        return None

    def format_message(self, context: NotificationContext) -> str:
        report = load_analyze_report(context) or {}
        changes = _changes(report)
        completed = context.finish_reason in {
            FINISH_REASON_COMPLETED,
            FINISH_REASON_COMPLETED_WITH_CENSORING,
        }
        regressions = sum(row["verdict"] == "REGRESSION" for row in changes)
        artifact_root = get_test_artifacts_root(context)
        upload_warnings = (
            sorted(
                artifact_root.rglob(
                    f"{CI_METADATA_DIRNAME}/notifications/*__{EPP_S3_WARNING_NOTIFICATION}.txt"
                )
            )
            if artifact_root
            else []
        )
        if not completed:
            headline = ":x: *llm-d-router nightly failed*"
        elif regressions:
            headline = ":warning: *llm-d-router nightly completed with KPI warnings*"
        elif context.finish_reason == FINISH_REASON_COMPLETED_WITH_CENSORING:
            headline = ":warning: *llm-d-router nightly completed with artifact censoring*"
        elif upload_warnings:
            headline = ":warning: *llm-d-router nightly completed with a profiler upload warning*"
        else:
            headline = ":white_check_mark: *llm-d-router nightly succeeded*"

        lines = [headline]
        if not completed:
            lines.extend(collect_step_failure_summaries(artifact_root))
        for warning in upload_warnings:
            content = warning.read_text(encoding="utf-8").strip()[:1500]
            lines.append(format_notification_content(content))
        if job := os.environ.get("FJOB_NAME"):
            lines.append(f"*Job:* `{job}`")
        results = report.get("results") or []
        keys = results[0]["current_value"]["comparison_keys"] if results else {}
        digest = keys.get("epp_image_digest") or config.project.get_config(
            "runtime.requested_epp_digest", None, warn=False, print=False
        )
        if digest:
            lines.append(f"*EPP digest:* `{digest}`")
        if duration := read_test_duration(context):
            lines.append(f"*Duration:* {duration}")
        if url := extract_mlflow_url(context):
            lines.append(f"*MLflow:* <{url}|View run>")

        verdict = report.get("overall", {}).get("verdict")
        if changes:
            lines.append(f"*KPI comparison:* {len(changes)} significant change(s). See thread.")
        elif verdict == "PASS":
            compared = sum(row["verdict"] == "PASS" for row in results)
            lines.append(
                f"*KPI comparison:* {compared} KPI(s) compared with no significant changes."
            )
        elif verdict in {"NO_BASELINE", "NO_TEST_PERFORMED"}:
            lines.append("*KPI comparison:* Skipped. No comparable baseline KPIs.")
        else:
            lines.append("*KPI comparison:* No report available.")
        return "\n".join(lines)

    def format_thread_replies(self, context: NotificationContext) -> list[str]:
        changes = _changes(load_analyze_report(context) or {})
        if not changes:
            return []

        baseline = changes[0]["baseline_values"][0]
        digest = baseline["comparison_keys"].get("epp_image_digest")
        lines = [f"*KPI changes vs `{digest}`*" if digest else "*KPI changes*"]
        for row in changes:
            previous = row["baseline_values"][0]["value"]
            current = row["current_value"]["value"]
            unit = row.get("unit", "")
            suffix = f" {unit}" if unit in {"tokens", "tokens/s"} else ""
            delta = format_kpi_delta(current, previous) if previous else "increase from zero"
            name = row["kpi_id"].replace("_", " ")
            if row["kpi_id"] in {"mean_prompt_tokens", "mean_output_tokens"}:
                change_type = ":warning: Workload change"
            elif row["verdict"] == "REGRESSION":
                change_type = ":red_circle: Regression"
            else:
                change_type = ":large_green_circle: Improvement"
            old = format_kpi_value(previous, unit) + suffix
            new = format_kpi_value(current, unit) + suffix
            lines.append(f"{change_type} · *{name}* · {old} → {new} ({delta})")
        return ["\n".join(lines)]
