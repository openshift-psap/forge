"""Default Slack notification provider driven by Caliper analyze output.

Projects only need ``notifications.slack.channel_id`` in config. Message body
is built from ``kpi_analyze.json`` plus status, metadata labels, and MLflow link.
Set ``notifications.slack.allow_chai`` with ``chai_user_id`` and ``chai_prompt``
to add a Chai investigation request to the results thread when a regression is
present.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from projects.core.notifications.helpers import (
    extract_mlflow_url,
    format_kpi_value,
    get_label_value,
    get_test_artifacts_root,
    read_test_duration,
)
from projects.core.notifications.provider import (
    FINISH_REASON_COMPLETED,
    FINISH_REASON_COMPLETED_WITH_CENSORING,
    FINISH_REASON_SKIPPED,
    NotificationContext,
    SlackNotificationProvider,
)

logger = logging.getLogger(__name__)

# Relative improvement beyond threshold is reported as improvement.
# Matches Caliper max_relative_regression semantics (fraction → percent).
_DEFAULT_INTERESTING_PCT = 10.0

_GROUP_LABEL_KEYS = (
    "num_servers",
    "users",
    "target",
    "preset",
    "protocol_mode",
    "profile",
    "model",
    "accelerator",
)


def _slack_setting(key: str, default=None):
    from projects.core.library import config

    if config.project is None:
        return default
    return config.project.get_config(f"notifications.slack.{key}", default, print=False, warn=False)


def _always_send() -> bool:
    enabled = _slack_setting("always_send")
    return _slack_setting("notify_always", False) if enabled is None else enabled


def _has_regression(report: dict[str, Any]) -> bool:
    return any(row.get("verdict") == "REGRESSION" for row in report.get("results") or [])


class CaliperSlackProvider(SlackNotificationProvider):
    """Config-driven Slack provider: channel_id + Caliper analyze report."""

    def get_channel_id(self) -> str:
        channel_id = _slack_setting("channel_id")
        if not channel_id:
            raise ValueError("notifications.slack.channel_id must be set in config.yaml")
        if not isinstance(channel_id, str):
            raise ValueError(
                f"notifications.slack.channel_id must be a string, got {type(channel_id).__name__}"
            )
        return channel_id

    def should_notify(self, context: NotificationContext) -> bool:
        if context.finish_reason != FINISH_REASON_COMPLETED:
            # Failures and completed-with-censoring runs should always be
            # visible, but censoring is a warning rather than a test failure.
            return True
        if _always_send():
            return True
        report = load_analyze_report(context)
        if not report:
            return True
        return bool(interesting_results(report))

    def format_message(self, context: NotificationContext) -> str:
        return format_caliper_slack_message(context)

    def extra_thread_replies(self, context: NotificationContext) -> list[str]:
        """Ask Chai to investigate when the analyze report contains a regression."""
        if not _slack_setting("allow_chai", False):
            return []

        report = load_analyze_report(context)
        if not report or not _has_regression(report):
            return []

        prompt = _slack_setting("chai_prompt", "")
        user_id = _slack_setting("chai_user_id", "")
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or not isinstance(user_id, str)
            or not user_id.strip()
        ):
            logger.warning(
                "Skipping Chai reply because notifications.slack.chai_prompt and "
                "notifications.slack.chai_user_id must be set when "
                "notifications.slack.allow_chai is true"
            )
            return []
        return [f"{prompt.strip()}\n\n<@{user_id.strip()}>"]


def format_caliper_slack_message(context: NotificationContext) -> str:
    """Build RHAIIS-style Slack body from export context + kpi_analyze.json."""
    report = load_analyze_report(context)
    interesting = interesting_results(report) if report else []

    if context.finish_reason == FINISH_REASON_SKIPPED:
        icon = ":fast_forward:"
        headline = f"{context.project_name} test skipped"
    elif context.finish_reason not in {
        FINISH_REASON_COMPLETED,
        FINISH_REASON_COMPLETED_WITH_CENSORING,
    }:
        icon = ":x:"
        headline = f"{context.project_name} test failed"
    elif context.finish_reason == FINISH_REASON_COMPLETED_WITH_CENSORING:
        icon = ":warning:"
        headline = f"{context.project_name} test completed with artifact censoring"
    elif interesting:
        has_reg = any(r.get("verdict") == "REGRESSION" for r in interesting)
        has_imp = any(_is_improvement(r) for r in interesting)
        if has_reg and has_imp:
            icon = ":warning:"
            headline = "Performance regressions and improvements detected"
        elif has_reg:
            icon = ":warning:"
            headline = "Performance regressions detected"
        else:
            icon = ":large_green_circle:"
            headline = "Performance improvements detected"
    else:
        icon = ":done-circle-check:"
        headline = f"{context.project_name} test finished"

    parts = [f"{icon} *{headline}*"]

    meta = _format_metadata(context, report)
    if meta:
        parts.append(meta)

    mlflow_url = extract_mlflow_url(context)
    if mlflow_url:
        parts.append(f"*MLflow:* <{mlflow_url}|View Run>")

    dimension = _slack_setting("dimension")
    if interesting:
        parts.append("*Changes:*\n" + format_interesting_changes(interesting, dimension))

    if report and context.finish_reason in {
        FINISH_REASON_COMPLETED,
        FINISH_REASON_COMPLETED_WITH_CENSORING,
    }:
        rows = report.get("results") or []
        unmatched = [row for row in rows if row.get("verdict") == "NO_BASELINE"]
        verdict = (report.get("overall") or {}).get("verdict") or (
            report.get("analysis") or {}
        ).get("status", "")
        if not interesting and verdict in ("PASS", "no_regression"):
            tested = sum(row.get("verdict") == "PASS" for row in rows)
            noun = "KPI" if tested == 1 else "KPIs"
            parts.append(f"_No significant KPI changes ({tested} {noun} compared)._")
        if unmatched and _always_send():
            parts.append(
                "*Current KPIs (no comparable baseline):*\n"
                + format_interesting_changes(unmatched, dimension)
            )
        elif not interesting and verdict == "NO_BASELINE":
            parts.append("_No historical baseline for regression comparison._")

    return "\n".join(parts)


def load_analyze_report(context: NotificationContext) -> dict[str, Any] | None:
    """Load Caliper ``kpi_analyze.json`` from artifacts or config path.

    Returns None when no report file exists yet. Raises if a report file is
    present but unreadable or not a JSON object.
    """
    from projects.core.library import config

    root = get_test_artifacts_root(context)
    candidates: list[Path] = []

    configured = None
    if config.project is not None:
        configured = config.project.get_config(
            "caliper.postprocess.analyze.output", None, print=False, warn=False
        )

    if configured and root:
        candidates.append(root / configured)
    if root:
        candidates.append(root / "regression_analyze" / "kpi_analyze.json")
        candidates.append(root / "kpi_analyze.json")
        candidates.extend(sorted(root.glob("**/kpi_analyze.json")))
    if context.artifact_dir:
        candidates.append(context.artifact_dir / "regression_analyze" / "kpi_analyze.json")
        candidates.extend(sorted(context.artifact_dir.glob("**/kpi_analyze.json")))

    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError as exc:
            raise FileNotFoundError(f"Cannot resolve analyze report path {path}") from exc
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        return _read_analyze_json(resolved)

    return None


def _read_analyze_json(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Analyze report is not valid JSON: {path}") from exc
    except OSError as exc:
        raise FileNotFoundError(f"Failed to read analyze report: {path}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Analyze report must be a JSON object, got {type(data).__name__}: {path}")
    return data


def interesting_results(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Return regression + improvement rows from a Caliper analyze report."""
    results = report.get("results") or []
    out: list[dict[str, Any]] = []
    for row in results:
        if not isinstance(row, dict):
            continue
        if row.get("verdict") == "REGRESSION" or _is_improvement(row):
            out.append(row)
    return out


def format_interesting_changes(rows: list[dict[str, Any]], dimension: str | None = None) -> str:
    """Format grouped KPI changes for Slack."""
    by_group: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = _group_key(row.get("labels") or {}, dimension)
        by_group.setdefault(key, []).append(row)

    lines: list[str] = []
    for group in sorted(by_group, key=_group_order):
        lines.append(f"\n*{group}:*")
        for row in by_group[group]:
            if row.get("verdict") == "NO_BASELINE":
                value = _unwrap_scalar(row.get("current_value"))
                lines.append(f"  {_kpi_name(row)}: {_display_value(row, value)}")
            else:
                lines.append(_format_change_line(row))
    return "\n".join(lines).lstrip("\n")


def _is_improvement(row: dict[str, Any]) -> bool:
    if row.get("verdict") in {"REGRESSION", "NO_BASELINE", "SKIPPED"}:
        return False
    higher_is_better = bool(row.get("higher_is_better", True))
    details = row.get("details") or {}
    limits = details.get("config") or {}
    if "max_absolute_regression" in limits:
        delta = details.get("absolute_change", 0)
        return (delta if higher_is_better else -delta) > limits["max_absolute_regression"]
    pct = _relative_change_pct(row)
    threshold = _DEFAULT_INTERESTING_PCT
    if higher_is_better:
        return pct > threshold
    return pct < -threshold


def _group_order(group: str):
    value = group.partition("=")[2]
    return (0, int(value)) if value.isdecimal() else (1, group)


def _group_key(labels: dict[str, Any], dimension: str | None) -> str:
    labels = {**labels, **labels.get("comparison_keys", {}), **labels.get("distinct_keys", {})}
    if dimension and labels.get(dimension) not in (None, ""):
        return f"{dimension}={labels[dimension]}"
    parts: list[str] = []
    for key in _GROUP_LABEL_KEYS:
        if key in labels and labels[key] not in (None, ""):
            parts.append(f"{key}={labels[key]}")
    return " / ".join(parts) if parts else "default"


def _kpi_name(row: dict[str, Any]) -> str:
    return str(row.get("kpi_id") or "kpi").removeprefix("mcp_gw_").replace("_", " ")


def _display_value(row: dict[str, Any], value: float | None) -> str:
    if value is None:
        return "n/a"
    # Caliper reports values in the declared unit, including percentages on a 0–100 scale.
    unit = row.get("unit")
    if not unit:
        return format_kpi_value(value, _guess_unit(row.get("kpi_id", "")))
    if unit == "%":
        return f"{value:.2f}%"
    if unit == "ms":
        return format_kpi_value(value, unit)
    return f"{value:.5g} {unit}"


def _format_change_line(row: dict[str, Any]) -> str:
    details = row.get("details") or {}
    baseline = _unwrap_scalar(details.get("baseline_median", details.get("baseline_mean")))
    if baseline is None:
        baseline = _unwrap_scalar(row.get("baseline_mean"))
    current = _unwrap_scalar(row.get("current_value"))
    pct = _relative_change_pct(row)
    delta = details.get("absolute_change")
    absolute = "max_absolute_regression" in (details.get("config") or {})
    if delta is not None and (absolute or details.get("relative_change") is None):
        amount = f"{abs(delta):g} pp" if row.get("unit") == "%" else _display_value(row, abs(delta))
        decrease = delta < 0
    else:
        amount = f"{abs(pct):.1f}%"
        decrease = pct < 0

    if row.get("verdict") == "REGRESSION":
        icon = ":red_circle:"
        direction = "dropped" if decrease else "increased"
    else:
        icon = ":large_green_circle:"
        direction = "improved"
    return (
        f"  {icon} *{_kpi_name(row)}*: {direction} {amount} "
        f"({_display_value(row, baseline)} → {_display_value(row, current)})"
    )


def _unwrap_scalar(value: Any) -> float | None:
    """Unwrap either a scalar KPI value or the current nested value shape."""
    if isinstance(value, dict):
        value = value.get("value")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _relative_change_pct(row: dict[str, Any]) -> float:
    """Return relative change as a percentage for current or legacy rows."""
    details = row.get("details")
    if isinstance(details, dict):
        fraction = _unwrap_scalar(details.get("relative_change"))
        if fraction is not None:
            return fraction * 100.0
    # Older reports store the percentage directly on the result row.
    return _unwrap_scalar(row.get("relative_change_pct")) or 0.0


def _guess_unit(kpi_id: str) -> str:
    if kpi_id.endswith("_ms"):
        return "ms"
    if kpi_id.endswith("_rate") and "failure" in kpi_id:
        return "%"
    if kpi_id.endswith("_rps") or "per_second" in kpi_id:
        return "req/s"
    if kpi_id.endswith("_bytes"):
        return "bytes"
    if kpi_id.endswith("_cores"):
        return "cores"
    return ""


def _format_metadata(context: NotificationContext, report: dict[str, Any] | None) -> str:
    from projects.core.library import config

    lines: list[str] = []
    job_id = os.environ.get("FJOB_NAME") or os.environ.get("JOB_NAME_SAFE") or ""
    if job_id:
        lines.append(f"*Job:* `{job_id}`")

    root = get_test_artifacts_root(context)
    version = os.environ.get("MCP_GATEWAY_VERSION") or get_label_value(root, "mcp_gateway_version")
    preset = os.environ.get("MCP_GATEWAY_PRESET") or get_label_value(root, "preset")
    if not preset:
        preset = get_label_value(root, "selected_preset")

    compare_keys = []
    if report:
        compare_keys = (report.get("analysis") or {}).get("config", {}).get("comparison_keys") or []

    if report and not version:
        refs = {
            ref
            for row in report.get("results", [])
            if (ref := (row.get("labels") or {}).get("comparison_keys", {}).get("upstream_ref"))
        }
        if len(refs) == 1:
            lines.append(f"*Upstream:* `{refs.pop()}`")

    if version:
        baseline_hint = _baseline_version_hint(report, compare_keys)
        if baseline_hint:
            lines.append(f"*Versions:* `{version}` vs `{baseline_hint}` (baseline)")
        else:
            lines.append(f"*Version:* `{version}`")
    if preset:
        lines.append(f"*Preset:* `{preset}`")

    duration = read_test_duration(context)
    if duration:
        lines.append(f"*Duration:* {duration}")

    slack_user = ""
    if config.project is not None:
        slack_user = (
            config.project.get_config("notifications.slack.user", "", print=False, warn=False) or ""
        )
    if slack_user and re.match(r"^[UW][A-Z0-9]+$", slack_user):
        lines.insert(0, f"*Triggered by:* <@{slack_user}>")
    elif slack_user:
        lines.insert(0, f"*Triggered by:* {slack_user}")

    return "\n".join(lines)


def _baseline_version_hint(report: dict[str, Any] | None, compare_keys: list[str]) -> str | None:
    if not report or not compare_keys:
        return None
    results = report.get("results") or []
    if not results:
        return None
    baseline_values = results[0].get("baseline_values") or {}
    if not isinstance(baseline_values, dict) or not baseline_values:
        return None
    # Keys look like "mcp_gateway_version=0.6.2"
    first_flag = next(iter(baseline_values))
    if "=" in first_flag:
        return first_flag.split("=", 1)[1]
    return first_flag
