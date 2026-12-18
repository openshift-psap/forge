"""GuideLLM test status report — red-flag indicators from benchmark results.

Builds the guidellm part of the test status report: per-rate error rates,
throughput, TTFT/TPOT peaks and the dominant error categories, rendered as
StatusSection tables by the shared
``projects.caliper.postprocess.prometheus.status`` module.

Projects extending the GuideLLM plugin (ag_praxis, llm_d, ...) compose these
sections with their own to produce a single composed test status report.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from projects.caliper.engine.model import BaseTestNode, UnifiedResultRecord
from projects.caliper.postprocess.prometheus.status import (
    STATUS_OK,
    RateWindow,
    StatusIndicator,
    StatusSection,
    classify,
    render_status_report,
    resolve_thresholds,
)

from ..dashboard import is_benchmarks_artifact
from .request_status import _extract_status_data, _shorten_error, create_error_ratio_plot

logger = logging.getLogger(__name__)

REPORT_TITLE = "Test Status Report"


def build_guidellm_status_sections(
    records: list[UnifiedResultRecord],
    thresholds: dict[str, float | None] | None = None,
    legend_keys: list[str] | None = None,
) -> list[StatusSection]:
    """One section per guidellm record: per-rate error rate + latency/throughput peaks."""
    thresholds = resolve_thresholds(thresholds)

    sections = []
    entries = _extract_status_data(records, legend_keys)
    # One figure covering all records, attached to the first section.
    ratio_fig = create_error_ratio_plot(records, "", legend_keys=legend_keys) if entries else None

    for entry in entries:
        section = StatusSection(
            id=f"guidellm_{_slug(entry['legend_name'])}", title=entry["legend_name"]
        )

        for conc, errored, successful in zip(
            entry["concurrency"], entry["errored"], entry["successful"], strict=False
        ):
            errored = errored or 0
            successful = successful or 0
            total = errored + successful
            if total <= 0:
                continue
            ratio = errored / total
            section.indicators.append(
                StatusIndicator(
                    id="error_rate",
                    label="Request error rate",
                    value=ratio,
                    unit="fraction",
                    status=classify(
                        ratio, thresholds["error_rate_warn"], thresholds["error_rate_red"]
                    ),
                    threshold=f"warn > {thresholds['error_rate_warn']:.1%}, "
                    f"red > {thresholds['error_rate_red']:.1%}",
                    detail=f"{errored} errored / {successful} successful requests",
                    scope=f"rate {conc}",
                )
            )

        _add_record_level_indicators(entry, section, thresholds, records, legend_keys)

        if ratio_fig is not None and not sections:
            section.figures.append(("Error ratio by concurrency", ratio_fig))

        sections.append(section)

    return sections


def _add_record_level_indicators(
    entry: dict[str, Any],
    section: StatusSection,
    thresholds: dict[str, float | None],
    records: list[UnifiedResultRecord],
    legend_keys: list[str] | None,
) -> None:
    record = _record_for_entry(entry, records, legend_keys)
    if record is None:
        return
    curves = record.metrics.get("performance_curves", {})

    for curve_key, indicator_id, label, unit in (
        ("ttft_p95", "ttft_p95_peak", "TTFT p95 peak", "s"),
        ("tpot_p95", "tpot_p95_peak", "TPOT p95 peak", "s"),
    ):
        values = [v for v in curves.get(curve_key, []) if v is not None]
        if not values:
            continue
        peak = max(values)
        section.indicators.append(
            StatusIndicator(
                id=indicator_id,
                label=label,
                value=peak,
                unit=unit,
                status=classify(
                    peak, thresholds[f"{curve_key}_warn"], thresholds[f"{curve_key}_red"]
                ),
                threshold=_optional_threshold(curve_key, thresholds),
                detail=f"peak over all rate points of {entry['legend_name']}",
            )
        )

    throughput = [v for v in curves.get("output_tok_per_sec", []) if v is not None]
    if throughput:
        section.indicators.append(
            StatusIndicator(
                id="output_throughput_peak",
                label="Output token throughput peak",
                value=max(throughput),
                unit="tokens/s",
                status=STATUS_OK,
                detail=f"peak over all rate points of {entry['legend_name']}",
            )
        )

    # Top error categories across all rate points of this record.
    totals: dict[str, int] = {}
    for point_errors in entry["error_breakdown"]:
        for msg, count in point_errors.items():
            totals[msg] = totals.get(msg, 0) + count
    worst_status = max(
        (i.status for i in section.indicators if i.id == "error_rate"),
        key=lambda s: {"ok": 0, "unknown": 1, "warn": 2, "red": 3}.get(s, 1),
        default="ok",
    )
    for msg, count in sorted(totals.items(), key=lambda kv: -kv[1])[:3]:
        section.indicators.append(
            StatusIndicator(
                id="error_category",
                label="Dominant error category",
                value=float(count),
                unit="requests",
                status=worst_status,
                detail=_shorten_error(msg),
            )
        )


def _record_for_entry(
    entry: dict[str, Any],
    records: list[UnifiedResultRecord],
    legend_keys: list[str] | None,
) -> UnifiedResultRecord | None:
    """Find the record whose extracted status data matches this entry."""
    from projects.caliper.engine.parameter_matrix import create_legend_name, get_varying_parameters

    varying_params = get_varying_parameters(records, priority_keys=legend_keys)
    for record in records:
        if not record.run_identity.get("guidellm") or record.metrics.get("no_benchmarks_found"):
            continue
        if create_legend_name(record, varying_params) == entry["legend_name"]:
            return record
    return None


def _optional_threshold(curve_key: str, thresholds: dict[str, float | None]) -> str:
    warn = thresholds.get(f"{curve_key}_warn")
    red = thresholds.get(f"{curve_key}_red")
    if warn is None and red is None:
        return "informational (no threshold configured)"
    parts = []
    if warn is not None:
        parts.append(f"warn > {warn:g} s")
    if red is not None:
        parts.append(f"red > {red:g} s")
    return ", ".join(parts)


def extract_rate_windows(node: BaseTestNode) -> list[RateWindow]:
    """Per-rate benchmark time windows from a test node's guidellm result JSONs.

    Windows of replicas of the same rate are merged (min start, max end).
    Missing or unreadable files yield an empty list — callers fall back to
    whole-capture-window aggregates.
    """
    windows: dict[str, list[datetime]] = {}

    for path in node.artifact_paths:
        try:
            if not is_benchmarks_artifact(path):
                continue
            with Path(path).open("r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Skipping unreadable benchmark artifact %s: %s", path, exc)
            continue

        for benchmark in payload.get("benchmarks", []):
            label = _rate_label(benchmark)
            start, end = _benchmark_window(benchmark)
            if label is None or start is None or end is None:
                continue
            bounds = windows.setdefault(label, [start, end])
            bounds[0] = min(bounds[0], start)
            bounds[1] = max(bounds[1], end)

    return [
        RateWindow(label=label, start=bounds[0], end=bounds[1])
        for label, bounds in sorted(windows.items())
    ]


def _rate_label(benchmark: dict[str, Any]) -> str | None:
    config = benchmark.get("config", {}) or {}
    strategy = config.get("strategy", {}) or {}
    streams = strategy.get("streams")
    if streams is None:
        scheduler = benchmark.get("scheduler_state", {}) or {}
        streams = (scheduler.get("strategy", {}) or {}).get("streams")
    if streams is None:
        return None
    return f"rate {streams}"


def _benchmark_window(benchmark: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    scheduler = benchmark.get("scheduler_state", {}) or {}
    start = scheduler.get("start_time", benchmark.get("start_time"))
    end = scheduler.get("end_time", benchmark.get("end_time"))
    return _epoch_to_utc(start), _epoch_to_utc(end)


def _epoch_to_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")


def generate_test_status_report(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    report_title: str = REPORT_TITLE,
    report_number: int | None = None,
    legend_keys: list[str] | None = None,
    group_keys: list[str] | None = None,
    thresholds: dict[str, float | None] | None = None,
) -> str | None:
    """Registry entry point: the guidellm-only test status report."""
    guidellm_records = [
        r
        for r in records
        if r.run_identity.get("guidellm") and not r.metrics.get("no_benchmarks_found")
    ]
    if not guidellm_records:
        return None

    sections = build_guidellm_status_sections(guidellm_records, thresholds, legend_keys)
    if not sections:
        return None

    report_path = render_status_report(sections, output_dir, report_title, report_number)
    return str(report_path)
