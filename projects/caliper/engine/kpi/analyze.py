"""Run Caliper KPI analysis and publish the verdict and report."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from projects.caliper.public import KpiAnalysisStatus, StatusLevel
from projects.caliper.public.status_models import create_failure_status, create_success_status

from .analysis_config import AnalysisConfig as AnalysisConfig
from .analysis_config import _load_analysis_config
from .analysis_report import (
    _build_report,
    _sort_results,
    _summarize_label_sets,
    _write_no_baseline_report,
    summarize_baseline_sources,
)
from .analysis_report import create_analysis_summary as create_analysis_summary
from .baseline_history import (
    _build_baseline_index,
    _log_baseline_miss,
    _match_key,
    select_baselines,
)
from .baseline_history import find_baseline_kpis as find_baseline_kpis
from .dataclasses import HierarchicalKpiFormat
from .regression import evaluate_kpi as _run_regression_test
from .report_dataclasses import OverallStatus, RegressionReport, RegressionTestResult
from .report_dataclasses import Verdict as Verdict

logger = logging.getLogger(__name__)


def run_kpi_analysis(
    current_kpi_file: Path,
    historical_data_dir: Path,
    output_file: Path,
    plugin_module: str,
) -> tuple[KpiAnalysisStatus, RegressionReport | None]:
    """Run KPI regression analysis and generate a JSON report.

    Args:
        current_kpi_file: Path to current KPI JSON file (hierarchical schema v2)
        historical_data_dir: Directory containing historical KPI files (kpis.json)
        output_file: Path where JSON analysis report will be written
        plugin_module: Plugin module name (for loading analysis config)

    Returns:
        Tuple of (KpiAnalysisStatus, analysis_report)
    """
    try:
        logger.info("Running KPI regression analysis")
        logger.info("  current_kpi_file: %s", current_kpi_file)
        logger.info("  historical_data_dir: %s", historical_data_dir)
        logger.info("  output_file: %s", output_file)
        logger.info("  plugin_module: %s", plugin_module)

        if not current_kpi_file.exists():
            logger.error("Current KPI file not found: %s", current_kpi_file)
            return (
                create_failure_status(
                    KpiAnalysisStatus,
                    error=f"Current KPI file not found: {current_kpi_file}",
                    exit_code=1,
                ),
                None,
            )

        if not historical_data_dir.exists():
            logger.error("Historical data directory not found: %s", historical_data_dir)
            return (
                create_failure_status(
                    KpiAnalysisStatus,
                    error=f"Historical data directory not found: {historical_data_dir}",
                    exit_code=1,
                ),
                None,
            )

        try:
            config = _load_analysis_config(plugin_module)
        except ValueError as exc:
            logger.error("Failed to load analysis config: %s", exc)
            return (
                create_failure_status(
                    KpiAnalysisStatus,
                    error=f"Analysis configuration error: {exc}",
                    exit_code=1,
                ),
                None,
            )

        logger.info(
            "  config: comparison_labels=%s, ignored_labels=%s",
            config.comparison_labels,
            config.ignored_labels,
        )

        # Load current KPIs using dataclasses
        with open(current_kpi_file) as f:
            current_raw_data = json.load(f)

        if current_raw_data.get("schema_version") != "2":
            logger.error("Current KPI file must be schema_version 2 (hierarchical)")
            return (
                create_failure_status(
                    KpiAnalysisStatus,
                    error="Current KPI file must be schema_version 2 (hierarchical)",
                    exit_code=1,
                ),
                None,
            )

        try:
            current_data = HierarchicalKpiFormat.from_dict(current_raw_data)
        except Exception as e:
            logger.error("Failed to parse current KPI data: %s", e)
            return (
                create_failure_status(
                    KpiAnalysisStatus,
                    error=f"Invalid current KPI data: {e}",
                    exit_code=1,
                ),
                None,
            )

        # A plugin may export additional diagnostics without scoring them.
        if (selected := config.regression_config.get("kpis")) is not None:
            for test in current_data.tests:
                test.kpis = [kpi for kpi in test.kpis if kpi.kpi_id in selected]

        # Count total KPI records
        total_current_records = sum(len(test.kpis) for test in current_data.tests)
        if total_current_records == 0:
            logger.warning("No KPI records found in current file")
            return (
                create_failure_status(
                    KpiAnalysisStatus,
                    error="No KPI records found in current file",
                    exit_code=1,
                ),
                None,
            )

        # Load baseline KPIs
        baseline_kpi_data = find_baseline_kpis(historical_data_dir)
        if not baseline_kpi_data:
            _write_no_baseline_report(output_file, current_kpi_file, current_data, config)
            return (
                KpiAnalysisStatus(
                    status=StatusLevel.WARNING,
                    success=True,
                    message="no historical KPI found for regression testing",
                    output_file=str(output_file),
                    exit_code=2,
                    completed_at=time.time(),
                    total_kpis=total_current_records,
                    baseline_files_count=0,
                ),
                None,
            )

        # Build label universe from current data for baseline filtering
        current_keys: dict[str, set[str]] = {}
        current_comparison_combinations: set[frozenset] = set()

        for test in current_data.tests:
            labels = test.labels
            for k, v in labels.items():
                current_keys.setdefault(k, set()).add(str(v))

            # Build comparison key combinations from current data
            if config.comparison_labels and not config.uses_otava:
                comparison_combo = frozenset(
                    (k, str(labels[k])) for k in config.comparison_labels if k in labels
                )
                current_comparison_combinations.add(comparison_combo)

        # Build baseline index (irrelevant entries are filtered out)
        baseline_index = _build_baseline_index(baseline_kpi_data, config, current_keys)

        # Run regression tests
        results: list[RegressionTestResult] = []

        for test in current_data.tests:
            workload_key = _match_key(test.labels, config.ignored_labels, config.comparison_labels)
            for kpi in test.kpis:
                candidates = baseline_index.get((kpi.kpi_id, workload_key), {})
                baselines = select_baselines(kpi, test, candidates, config)
                if not baselines:
                    _log_baseline_miss(kpi.kpi_id, workload_key, baseline_index)
                results.append(_run_regression_test(kpi, test, baselines, config))

        # Sort results
        results = _sort_results(results, config.sorting_labels)

        relevant_sources, irrelevant_sources = summarize_baseline_sources(
            baseline_kpi_data, config, current_keys, current_comparison_combinations
        )
        current_source = {
            "path": str(current_kpi_file),
            **_summarize_label_sets(current_data, config, None, None).to_dict(),
        }

        if (irr_count := current_source.pop("irrelevant_count")) != 0:
            logger.error(f"Found {irr_count} irrelevant entries in the current_source. Expected 0.")
        logger.info(f"Found {len(relevant_sources)} relevant files")

        overall_status, report = _build_report(
            results=results,
            config=config,
            current_source=current_source,
            relevant_sources=relevant_sources,
            irrelevant_sources=irrelevant_sources,
            baseline_skipped={},
        )

        # Write JSON report using dataclass serialization
        output_file.parent.mkdir(parents=True, exist_ok=True)
        with open(output_file, "w") as f:
            json.dump(report.to_dict(), f, indent=2, ensure_ascii=False)

        regressions = report.overall.regression_count
        total = report.overall.total_tested
        logger.info(
            "Analysis complete: %d/%d KPIs tested, %d regressions",
            total,
            total_current_records,
            regressions,
        )

        # Return status based on the overall verdict from the enum
        baseline_files_count = len(baseline_kpi_data)
        total_kpis = total_current_records

        if overall_status == OverallStatus.REGRESSION_DETECTED:
            return (
                KpiAnalysisStatus(
                    status=StatusLevel.REGRESSION_DETECTED,
                    success=False,
                    regressions_detected=True,
                    output_file=str(output_file),
                    exit_code=3,
                    completed_at=time.time(),
                    regression_count=regressions,
                    total_kpis=total_kpis,
                    baseline_files_count=baseline_files_count,
                ),
                report,
            )
        elif overall_status == OverallStatus.NO_TEST_PERFORMED:
            return (
                KpiAnalysisStatus(
                    status=StatusLevel.WARNING,
                    success=True,
                    message="all KPIs were skipped, no regression test performed",
                    output_file=str(output_file),
                    exit_code=2,
                    completed_at=time.time(),
                    total_kpis=total_kpis,
                    baseline_files_count=baseline_files_count,
                ),
                report,
            )
        else:  # "success"
            return (
                create_success_status(
                    KpiAnalysisStatus,
                    output_file=str(output_file),
                    total_kpis=total_kpis,
                    regression_count=0,
                    baseline_files_count=baseline_files_count,
                ),
                report,
            )

    except Exception as e:
        logger.exception("KPI analysis failed")
        return (
            create_failure_status(
                KpiAnalysisStatus,
                error=f"KPI analysis failed: {e}",
                exit_code=1,
            ),
            None,
        )


def run_analyze(
    *,
    current_path: Any,
    baseline_kpis: dict[Path, dict[str, Any]],
    output_path: Any,
    plugin: Any = None,
) -> dict[str, Any]:
    """Run KPI analysis against ALL baseline files (CLI interface)."""
    if not baseline_kpis:
        return {
            "status": "failed",
            "error": "No baseline KPI files provided",
            "completed_at": time.time(),
        }

    first_baseline_path = next(iter(baseline_kpis.keys()))
    historical_dir = first_baseline_path.parent

    plugin_module = getattr(plugin, "__module__", "unknown") if plugin else "unknown"

    return run_kpi_analysis(
        current_kpi_file=Path(current_path),
        historical_data_dir=historical_dir,
        output_file=Path(output_path),
        plugin_module=plugin_module,
    )


def analyze_kpis(
    current_kpis_file: Path,
    historical_kpis_dir: Path,
    output_file: Path,
    plugin_module: str,
) -> tuple[KpiAnalysisStatus, dict[str, Any]]:
    """Analyze KPIs with automatic v1/v2 format conversion.

    This function handles:
    1. Format detection and conversion from v1 (JSONL) to v2 (hierarchical)
    2. Plugin loading
    3. Analysis execution
    4. Temporary file cleanup
    5. Result formatting

    Args:
        current_kpis_file: Path to current KPIs file (v1 or v2 format)
        historical_kpis_dir: Directory containing historical KPI files
        output_file: Path where analysis results will be written
        plugin_module: Plugin module name for KPI definitions and analysis rules

    Returns:
        Dictionary with status information:
        - success: bool - whether analysis completed successfully
        - output_file: str - path to analysis results (if successful)
        - error: str - error message (if failed)
    """

    try:
        return run_kpi_analysis(
            current_kpi_file=current_kpis_file,
            historical_data_dir=historical_kpis_dir,
            output_file=output_file,
            plugin_module=plugin_module,
        )

    except Exception as e:
        logger.exception("KPI analysis with format conversion failed")
        return (
            create_failure_status(
                KpiAnalysisStatus,
                error=str(e),
                exit_code=1,
            ),
            {},
        )
