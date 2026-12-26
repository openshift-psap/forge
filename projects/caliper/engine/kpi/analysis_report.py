"""Construction and serialization of KPI regression reports."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .analysis_config import AnalysisConfig
from .baseline_history import _filter_labels_for_matching, _is_relevant_baseline
from .dataclasses import HierarchicalKpiFormat
from .regression import evaluate_kpi
from .report_dataclasses import (
    AnalysisSection,
    AnalysisSummary,
    InputDataSection,
    LabelSetSummary,
    OverallSection,
    OverallStatus,
    RegressionReport,
    RegressionTestResult,
    ResultEntry,
    ResultLabels,
    TestedSection,
    Verdict,
)

logger = logging.getLogger(__name__)


def create_analysis_summary(
    results: list[RegressionTestResult],
    config: AnalysisConfig,
    current_source: dict[str, Any],
    relevant_sources: list[dict[str, Any]],
    irrelevant_sources: list[dict[str, Any]],
    baseline_skipped: dict[str, int],
    improvement_count: int = 0,
    message: str = "",
) -> AnalysisSummary:
    """Create AnalysisSummary from analysis data."""
    from .dataclasses import BaselineSummary, ConfigSummary, TestSummary

    passes = [r for r in results if r.verdict == Verdict.PASS]
    regressions = [r for r in results if r.verdict == Verdict.REGRESSION]
    skipped = [r for r in results if r.verdict in (Verdict.SKIPPED, Verdict.NO_BASELINE)]

    test_summary = TestSummary(
        total_kpis=len(results),
        pass_count=len(passes),
        regression_count=len(regressions),
        skipped_count=len(skipped),
        improvement_count=improvement_count,
    )

    config_summary = ConfigSummary(
        comparison_labels=config.comparison_labels,
        ignored_labels=config.ignored_labels,
        sorting_labels=config.sorting_labels,
        regression_config=config.regression_config,
    )

    baseline_summary = BaselineSummary(
        relevant_sources=relevant_sources,
        irrelevant_sources=irrelevant_sources,
        baseline_source_count=len(relevant_sources) + len(irrelevant_sources),
        baseline_skipped=baseline_skipped,
        current_source=current_source,
    )

    return AnalysisSummary(
        tested=test_summary,
        config=config_summary,
        baseline_info=baseline_summary,
        message=message,
    )


def _sort_results(
    results: list[RegressionTestResult], sorting_labels: list[str]
) -> list[RegressionTestResult]:
    """Sort results by sorting labels extracted from labels, then by kpi_id.
    SKIPPED and NO_BASELINE entries are placed after tested entries."""

    verdict_order = {
        Verdict.PASS: 0,
        Verdict.REGRESSION: 1,
        Verdict.SKIPPED: 2,
        Verdict.NO_BASELINE: 2,
    }

    def sort_key(r: RegressionTestResult) -> tuple:
        label_key = tuple(str(r.labels["distinct_keys"].get(k, "")) for k in sorting_labels)
        return (verdict_order.get(r.verdict, 9), *label_key, r.kpi_id)

    return sorted(results, key=sort_key)


def _summarize_label_sets(
    data: HierarchicalKpiFormat,
    config: AnalysisConfig,
    current_keys: dict[str, set[str]] | None = None,
    current_comparison_combinations: set[frozenset] | None = None,
) -> LabelSetSummary:
    """Summarize label sets found in a hierarchical KPI doc.

    Args:
        data: Hierarchical KPI data
        comparison_labels: List of comparison label keys
        ignored_labels: List of ignored label keys
        current_keys: Universe of label keys and values from current test data
        current_comparison_combinations: Set of frozenset comparison key combinations from current data

    Returns:
      - comparison_labels: unique values per comparison key
      - ignored_labels: unique values per ignored key
      - relevant_common_keys: labels whose value is identical across all test entries (as key=val string)
      - relevant_distinct_keys: per-entry labels that differ (as key=val string), relevant entries only
    """
    all_labels = [test.labels for test in data.tests]

    def _unique_values(key: str) -> list[str]:
        seen: list[str] = []
        for labels in all_labels:
            val = str(labels[key]) if key in labels else None
            if val is not None and val not in seen:
                seen.append(val)
        return sorted(seen)

    seen_all = []
    seen_filtered = []
    irrelevant_keys = []
    total_count = len(all_labels)

    for labels in all_labels:
        # Use unified filtering logic
        filtered = _filter_labels_for_matching(labels, set(config.ignored_labels))
        if filtered and filtered not in seen_all:
            seen_all.append(filtered)
        if current_keys is not None:
            if not _is_relevant_baseline(labels, current_keys, config):
                continue

        # Filter out entries with identical comparison key combinations
        if current_comparison_combinations is not None and config.comparison_labels:
            baseline_comparison_keys = frozenset(
                (k, str(labels[k])) for k in config.comparison_labels if k in labels
            )
            if baseline_comparison_keys in current_comparison_combinations:
                # Add comparison keys to irrelevant_keys instead of counting
                for k, v in baseline_comparison_keys:
                    key_str = f"{k}={v}"
                    if key_str not in irrelevant_keys:
                        irrelevant_keys.append(key_str)
                continue

        if filtered and filtered not in seen_filtered:
            seen_filtered.append(filtered)

    if seen_filtered:
        all_keys = set().union(*seen_filtered)
        common_keys = {
            k for k in all_keys if all(ls.get(k) == seen_filtered[0].get(k) for ls in seen_filtered)
        }
        common = [f"{k}={seen_filtered[0][k]}" for k in sorted(common_keys)]
        distinct_keys = [
            ",".join(f"{k}={v}" for k, v in sorted(ls.items()) if k not in common_keys)
            for ls in seen_filtered
        ]
        distinct_labels: list[str] = []
        for ls in seen_filtered:
            for k in sorted(ls.keys()):
                if k not in common_keys:
                    if k not in distinct_labels:
                        distinct_labels.append(k)
        distinct_labels.sort()

    else:
        common, distinct_keys, distinct_labels = [], [], []

    return LabelSetSummary(
        comparison_keys=sorted(
            f"{k}={v}" for k in config.comparison_labels for v in _unique_values(k)
        ),
        ignored_keys=sorted(f"{k}={v}" for k in config.ignored_labels for v in _unique_values(k)),
        relevant_common_keys=common,
        relevant_distinct_keys=distinct_keys,
        relevant_distinct_labels=distinct_labels,
        irrelevant_keys=sorted(irrelevant_keys),
        relevant_count=len(seen_filtered),
        irrelevant_count=len(seen_all) - len(seen_filtered),
        total_count=total_count,
    )


def _build_report(
    results: list[RegressionTestResult],
    config: AnalysisConfig,
    current_source: dict[str, Any],
    relevant_sources: list[dict[str, Any]],
    irrelevant_sources: list[dict[str, Any]],
    baseline_skipped: dict[str, int],
) -> tuple[OverallStatus, RegressionReport]:
    """Build the final report structure using original format."""
    regressions = [r for r in results if r.verdict == Verdict.REGRESSION]
    passes = [r for r in results if r.verdict == Verdict.PASS]
    skipped = [r for r in results if r.verdict in (Verdict.SKIPPED, Verdict.NO_BASELINE)]

    if regressions:
        overall_status = OverallStatus.REGRESSION_DETECTED
    elif not passes:
        overall_status = OverallStatus.NO_TEST_PERFORMED
    else:
        overall_status = OverallStatus.PASS

    # Build analysis section
    analysis = AnalysisSection(
        status=overall_status, timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    # Build config section (convert AnalysisConfig to dict)
    config_dict = {
        "comparison_labels": config.comparison_labels,
        "ignored_labels": config.ignored_labels,
        "sorting_labels": config.sorting_labels,
        "regression_config": config.regression_config,
    }

    # Build tested section
    tested = TestedSection(
        total_kpis=len(results),
        pass_count=len(passes),
        regression=len(regressions),
        skipped=len(skipped),
    )

    # Build overall section
    overall = OverallSection(
        verdict=overall_status,
        regression_count=len(regressions),
        total_tested=len(results),
        total_skipped=len(skipped),
    )

    # Build input_data section
    input_data = InputDataSection(
        current_source=current_source,
        baseline_sources={
            "relevant_sources": relevant_sources,
            "irrelevant_sources": irrelevant_sources,
            "baseline_source_count": len(relevant_sources) + len(irrelevant_sources),
            "baseline_skipped": baseline_skipped,
        },
    )

    # Build results array
    result_entries = []
    for result in results:
        # Extract values from result details
        details = result.details or {}
        current_value_info = result.current_value

        # Skip KPIs without current value data - this indicates a data problem
        if not current_value_info:
            logger.warning(
                "Skipping KPI %s (run_id=%s) - missing current value data",
                result.kpi_id,
                result.run_id,
            )
            continue

        entry = ResultEntry(
            kpi_id=result.kpi_id,
            verdict=result.verdict,  # Already a Verdict enum
            labels=ResultLabels.from_dict(result.labels),
            run_id=result.run_id,
            is_curve=result.is_curve,
            higher_is_better=result.higher_is_better,
            current_value=current_value_info,
            baseline_values=result.baseline_values,
            baseline_count=result.baseline_count,
            details=details,
            unit=result.unit,
            help=result.help,
            x_unit=result.x_unit,
            x_help=result.x_help,
            y_unit=result.y_unit,
            y_help=result.y_help,
            reason=result.reason,
        )
        result_entries.append(entry)

    report = RegressionReport(
        analysis=analysis,
        config=config_dict,
        tested=tested,
        overall=overall,
        input_data=input_data,
        results=result_entries,
    )

    return overall_status, report


def _write_no_baseline_report(
    output_file: Path,
    current_kpi_file: Path,
    current_data: HierarchicalKpiFormat,
    config: AnalysisConfig,
) -> None:
    """Keep the current values and labels available for first-run notifications."""
    results = [
        evaluate_kpi(kpi, test, [], config) for test in current_data.tests for kpi in test.kpis
    ]
    _, report = _build_report(
        results=_sort_results(results, config.sorting_labels),
        config=config,
        current_source={"file": str(current_kpi_file)},
        relevant_sources=[],
        irrelevant_sources=[],
        baseline_skipped={},
    )
    report.analysis.status = OverallStatus.NO_BASELINE
    report.overall.verdict = OverallStatus.NO_BASELINE
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with open(output_file, "w") as f:
        json.dump(report.to_dict(), f, indent=2, ensure_ascii=False)


def summarize_baseline_sources(
    history: dict[Path, HierarchicalKpiFormat],
    config: AnalysisConfig,
    current_keys: dict[str, set[str]],
    current_comparison_combinations: set[frozenset],
) -> tuple[list[dict], list[dict]]:
    excluded_labels = set(config.ignored_labels) | set(config.comparison_labels)
    relevant_sources = []
    irrelevant_sources = []

    for path, kpi_format in history.items():
        summary = _summarize_label_sets(
            kpi_format,
            config,
            current_keys,
            current_comparison_combinations,
        )

        unexpected_labels: set[str] = set()
        irrelevant_keys: set[str] = set()
        for test in kpi_format.tests:
            for k, v in test.labels.items():
                if k in excluded_labels:
                    continue
                if k not in current_keys:
                    unexpected_labels.add(k)
                    continue
                sv = str(v)
                if sv not in current_keys[k]:
                    entry = f"{k}={sv}"
                    irrelevant_keys.add(entry)

        # Merge irrelevant_keys from summary (includes comparison keys) with local irrelevant_keys
        all_irrelevant_keys = set(summary.irrelevant_keys) | irrelevant_keys

        source_entry = {
            "path": str(path),
            **summary.to_dict(),
            "unexpected_labels": sorted(unexpected_labels),
            "irrelevant_keys": sorted(all_irrelevant_keys),
        }

        if not unexpected_labels:
            source_entry.pop("unexpected_labels")
        if not all_irrelevant_keys:
            source_entry.pop("irrelevant_keys")

        # Split sources based on relevant_count
        if summary.relevant_count > 0:
            relevant_sources.append(source_entry)
        else:
            irrelevant_sources.append(source_entry)

    return relevant_sources, irrelevant_sources
