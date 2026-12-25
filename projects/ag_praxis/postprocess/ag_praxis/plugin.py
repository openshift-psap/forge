from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from projects.caliper.engine.model import (
    BaseTestNode,
    ReportFile,
    UnifiedResultRecord,
    UnifiedRunModel,
)
from projects.caliper.postprocess.prometheus.parser import parse_capture_group
from projects.caliper.postprocess.prometheus.report import generate_group_report
from projects.guidellm.postprocess.guidellm.plugin import PLOT_REGISTRY, GuideLLMPlugin
from projects.guidellm.postprocess.guidellm.plugin import analysis_config as analysis_config

# `analysis_config` is re-exported (redundant alias on purpose) for the KPI
# regression-analyze step: caliper loads the analysis configuration from the
# module declared in caliper.postprocess.plugin_module
# (projects.caliper.engine.kpi.analyze._load_analysis_config) and fails when
# it is missing. GuideLLM's config keeps `product_version` as a comparison
# label, so nightly runs across RHOAI catalog builds are compared against
# each other instead of being match-keyed on the version.

logger = logging.getLogger(__name__)

PROMETHEUS_REPORT_ID = "report_prometheus_metrics"
RESOURCE_REPORT_ID = "report_payload_resources"
OVERHEAD_REPORT_ID = "report_overhead_analysis"
RPS_SCALING_REPORT_ID = "report_endpoint_rps_scaling"
AUTH_SATURATION_REPORT_ID = "report_auth_saturation"
CLIFF_REPORT_ID = "report_500_cliff"
# Registered by the guidellm plugin; intercepted here so the composed report
# (guidellm + generic prometheus + praxis sections) is generated instead of
# the guidellm-only one — the registry entry stays for discovery/listing.
TEST_STATUS_REPORT_ID = "report_test_status"


class AgPraxisPlugin(GuideLLMPlugin):
    def __init__(self):
        super().__init__()
        PLOT_REGISTRY[PROMETHEUS_REPORT_ID] = {
            "function": None,
            "type": "report",
            "description": "Prometheus metrics time-series reports from capture artifacts",
        }
        PLOT_REGISTRY[RESOURCE_REPORT_ID] = {
            "function": None,
            "type": "report",
            "description": "CPU/memory usage vs limits and requests for every captured target",
        }
        PLOT_REGISTRY[OVERHEAD_REPORT_ID] = {
            "function": None,
            "type": "report",
            "description": "Endpoint overhead analysis comparing svc, maas/default, maas/ipp, and maas/praxis",
        }
        PLOT_REGISTRY[RPS_SCALING_REPORT_ID] = {
            "function": None,
            "type": "report",
            "description": (
                "RPS scaling by endpoint: measured request rate per endpoint, with the "
                "slowdown percentage of every endpoint against the svc reference"
            ),
        }
        PLOT_REGISTRY[AUTH_SATURATION_REPORT_ID] = {
            "function": None,
            "type": "report",
            "description": "Authorino auth-path saturation: gateway 200/500 rates, authorino CPU plateau, 500 deadline pinning, and Kubernetes review rates on one timeline",
        }
        PLOT_REGISTRY[CLIFF_REPORT_ID] = {
            "function": None,
            "type": "report",
            "description": "Per-test 500-cliff analysis: observed ext_proc budget and identity metrics (from captured cluster state) against gateway 500 rates, the Envoy-local failure split and ext_proc occupancy",
        }

    def visualize(
        self,
        model: UnifiedRunModel,
        output_dir: Path,
        report_ids: list[str] | None,
        group_id: str | None,
        visualize_config: dict[str, Any] | None,
        plugin_settings: dict[str, Any] | None = None,
    ) -> list[ReportFile]:
        """Generate the ag_praxis visualization reports.

        Accepted plugin_settings keys:
            skip_prometheus_report: bool
                When true, skip the generic Prometheus metrics reports
                (``report_prometheus_metrics``) even when requested. The
                focused reports built from the same captures (resource usage
                vs limits, auth saturation, 500-cliff) are not affected.
            error_ratio_text_threshold / error_ratio_cutoff: float | None
                Passed through to the guidellm performance plots, and the
                cutoff also drives the curve truncation of the endpoint RPS
                scaling report. None uses the plugin defaults
                (ERROR_RATIO_TEXT_THRESHOLD / ERROR_RATIO_CUTOFF).
        """
        wanted = list(dict.fromkeys(report_ids or ()))
        our_ids = {
            PROMETHEUS_REPORT_ID,
            RESOURCE_REPORT_ID,
            OVERHEAD_REPORT_ID,
            RPS_SCALING_REPORT_ID,
            AUTH_SATURATION_REPORT_ID,
            CLIFF_REPORT_ID,
            TEST_STATUS_REPORT_ID,
        }
        prom_requested = PROMETHEUS_REPORT_ID in wanted
        resource_requested = RESOURCE_REPORT_ID in wanted
        overhead_requested = OVERHEAD_REPORT_ID in wanted
        rps_scaling_requested = RPS_SCALING_REPORT_ID in wanted
        saturation_requested = AUTH_SATURATION_REPORT_ID in wanted
        cliff_requested = CLIFF_REPORT_ID in wanted
        status_requested = TEST_STATUS_REPORT_ID in wanted
        parent_ids = [r for r in wanted if r not in our_ids] or None

        reports = super().visualize(
            model,
            output_dir,
            parent_ids,
            group_id,
            visualize_config,
            plugin_settings=plugin_settings,
        )

        if status_requested:
            # The report number mirrors the parent's counter for the report-type
            # entries dispatched before this one, so the NNN__ prefix stays stable
            # whether or not the composed report replaces the guidellm-only one.
            report_number = sum(
                1
                for r in wanted[: wanted.index(TEST_STATUS_REPORT_ID)]
                if r not in our_ids and PLOT_REGISTRY.get(r, {}).get("type") == "report"
            )
            status_report = _generate_test_status_report(
                model, output_dir, plugin_settings, report_number
            )
            if status_report:
                reports.append(status_report)
            else:
                logger.info("No test status data found in test artifacts")

        if prom_requested:
            if _skip_prometheus_report(plugin_settings):
                logger.info(
                    "Skipping the Prometheus metrics reports (plugin setting "
                    "'skip_prometheus_report')"
                )
            else:
                prom_reports = _generate_prometheus_reports(model, output_dir)
                reports.extend(prom_reports)
                if not prom_reports:
                    logger.info("No Prometheus capture data found in test artifacts")

        if resource_requested:
            resource_reports = _generate_resource_reports(model, output_dir)
            reports.extend(resource_reports)
            if not resource_reports:
                logger.info("No resource usage/limits capture data found in test artifacts")

        if saturation_requested:
            saturation_reports = _generate_auth_saturation_reports(model, output_dir)
            reports.extend(saturation_reports)
            if not saturation_reports:
                logger.info("No auth saturation capture data found in test artifacts")

        if cliff_requested:
            cliff_reports = _generate_500_cliff_reports(model, output_dir)
            reports.extend(cliff_reports)
            if not cliff_reports:
                logger.info("No 500-cliff data found in test artifacts")

        if overhead_requested:
            overhead_reports = _generate_overhead_reports(model, output_dir)
            reports.extend(overhead_reports)
            if not overhead_reports:
                logger.info("No overhead analysis data found in test artifacts")

        if rps_scaling_requested:
            rps_scaling_report = _generate_rps_scaling_report(model, output_dir, plugin_settings)
            if rps_scaling_report:
                reports.append(rps_scaling_report)
            else:
                logger.info("No endpoint RPS scaling data found in test artifacts")

        return reports


def _generate_test_status_report(
    model: UnifiedRunModel,
    output_dir: Path,
    plugin_settings: dict[str, Any] | None,
    report_number: int | None,
) -> ReportFile | None:
    """Generate the composed test status report (guidellm + prometheus + praxis)."""
    from projects.ag_praxis.postprocess.ag_praxis.test_status import (
        generate_composed_test_status_report,
    )

    try:
        report_path = generate_composed_test_status_report(
            model, output_dir, plugin_settings, report_number=report_number
        )
    except ValueError:
        # Configuration error (eg an unknown test_status_thresholds key):
        # fail loudly instead of degrading to "no report generated".
        raise
    except Exception:
        logger.exception("Failed to generate test status report")
        return None

    if not report_path:
        return None

    rel_path = str(Path(report_path).relative_to(output_dir))
    return ReportFile(
        source="guidellm",
        scope="global",
        title="Test Status Report",
        path=rel_path,
    )


def _generate_auth_saturation_reports(model: UnifiedRunModel, output_dir: Path) -> list[ReportFile]:
    from projects.ag_praxis.postprocess.ag_praxis.auth_saturation_report import (
        generate_auth_saturation_report,
    )

    reports: list[ReportFile] = []

    for node in model.test_nodes:
        capture_dirs = find_prometheus_capture_dirs(node)
        if not capture_dirs:
            continue

        node_scope = str(node.test_path)
        source_dir = output_dir / node.test_path / "auth_saturation"

        group_results = []
        for capture_dir in capture_dirs:
            try:
                group_results.append(parse_capture_group(capture_dir))
            except Exception:
                logger.warning("Failed to parse Prometheus capture %s", capture_dir, exc_info=True)

        if not group_results:
            continue

        try:
            report_path = generate_auth_saturation_report(group_results, source_dir)
        except Exception:
            logger.warning(
                "Failed to generate auth saturation report for %s", node_scope, exc_info=True
            )
            continue

        if report_path:
            logger.info("Generated auth saturation report: %s", report_path)
            rel_path = str(Path(report_path).relative_to(output_dir))
            reports.append(
                ReportFile(
                    source="auth_saturation",
                    scope=node_scope,
                    title="Auth Path Saturation",
                    path=rel_path,
                )
            )

    return reports


def _generate_500_cliff_reports(model: UnifiedRunModel, output_dir: Path) -> list[ReportFile]:
    from projects.ag_praxis.postprocess.ag_praxis.cliff_report import generate_500_cliff_report
    from projects.ag_praxis.postprocess.ag_praxis.k8s_state import load_praxis_k8s_state

    reports: list[ReportFile] = []

    for node in model.test_nodes:
        k8s_state = load_praxis_k8s_state(node)
        capture_dirs = find_prometheus_capture_dirs(node)
        if k8s_state is None and not capture_dirs:
            continue

        node_scope = str(node.test_path)
        source_dir = output_dir / node.test_path / "500_cliff"

        group_results = []
        for capture_dir in capture_dirs:
            try:
                group_results.append(parse_capture_group(capture_dir))
            except Exception:
                logger.warning("Failed to parse Prometheus capture %s", capture_dir, exc_info=True)

        try:
            report_path = generate_500_cliff_report(group_results, k8s_state, source_dir)
        except Exception:
            logger.warning("Failed to generate 500-cliff report for %s", node_scope, exc_info=True)
            continue

        if report_path:
            logger.info("Generated 500-cliff report: %s", report_path)
            rel_path = str(Path(report_path).relative_to(output_dir))
            reports.append(
                ReportFile(
                    source="500_cliff",
                    scope=node_scope,
                    title="Gateway 500 Cliff",
                    path=rel_path,
                )
            )

    return reports


def _endpoint_records_by_test(model: UnifiedRunModel) -> dict[str, list[UnifiedResultRecord]]:
    """Endpoint-labeled guidellm records grouped per matrix combination.

    One entry per test: endpoint nodes (svc, maas_ipp, maas_praxis, ...) are
    siblings under their matrix-combination directory, so records are grouped
    by their parent directory.
    """
    records_by_test: dict[str, list[UnifiedResultRecord]] = {}
    for record in model.unified_result_records:
        if not record.run_identity.get("guidellm") or record.metrics.get("no_benchmarks_found"):
            continue
        if not record.distinguishing_labels.get("endpoint"):
            continue
        test_scope = str(Path(record.test_base_path).parent)
        records_by_test.setdefault(test_scope, []).append(record)
    return records_by_test


def _generate_overhead_reports(model: UnifiedRunModel, output_dir: Path) -> list[ReportFile]:
    from projects.ag_praxis.postprocess.ag_praxis.overhead_report import (
        generate_overhead_report,
    )

    records_by_test = _endpoint_records_by_test(model)

    reports: list[ReportFile] = []
    for test_scope, test_records in sorted(records_by_test.items()):
        source_dir = output_dir / test_scope / "overhead_analysis"
        try:
            report_path = generate_overhead_report(
                test_records, source_dir, base_directory=model.base_directory
            )
        except Exception:
            logger.warning("Failed to generate overhead report for %s", test_scope, exc_info=True)
            continue

        if report_path:
            logger.info("Generated overhead report: %s", report_path)
            rel_path = str(Path(report_path).relative_to(output_dir))
            reports.append(
                ReportFile(
                    source="overhead_analysis",
                    scope=test_scope,
                    title="Overhead Analysis",
                    path=rel_path,
                )
            )

    return reports


def _generate_rps_scaling_report(
    model: UnifiedRunModel,
    output_dir: Path,
    plugin_settings: dict[str, Any] | None,
) -> ReportFile | None:
    """Generate the global endpoint RPS scaling report.

    A single global plot: endpoint records from every test of the run are
    gathered together, so the comparison works even when each endpoint was
    benchmarked in its own test directory.
    """
    from projects.ag_praxis.postprocess.ag_praxis.rps_scaling_report import (
        generate_rps_scaling_report,
    )

    endpoint_records = [
        record
        for record in model.unified_result_records
        if record.run_identity.get("guidellm")
        and not record.metrics.get("no_benchmarks_found")
        and record.distinguishing_labels.get("endpoint")
    ]
    if not endpoint_records:
        return None

    error_ratio_cutoff = (plugin_settings or {}).get("error_ratio_cutoff")
    legend_keys = (plugin_settings or {}).get("legend_keys")
    source_dir = output_dir / "global" / "ag_praxis"

    try:
        report_path = generate_rps_scaling_report(
            endpoint_records,
            source_dir,
            error_ratio_cutoff=error_ratio_cutoff,
            legend_keys=legend_keys,
        )
    except Exception:
        logger.warning("Failed to generate the RPS scaling report", exc_info=True)
        return None

    if not report_path:
        return None

    logger.info("Generated RPS scaling report: %s", report_path)
    rel_path = str(Path(report_path).relative_to(output_dir))
    return ReportFile(
        source="rps_scaling",
        scope="global",
        title="Endpoint RPS Scaling",
        path=rel_path,
    )


def _generate_resource_reports(model: UnifiedRunModel, output_dir: Path) -> list[ReportFile]:
    from projects.ag_praxis.postprocess.ag_praxis.resource_report import (
        generate_resource_report,
    )

    reports: list[ReportFile] = []

    for node in model.test_nodes:
        capture_dirs = find_prometheus_capture_dirs(node)
        if not capture_dirs:
            continue

        node_scope = str(node.test_path)
        source_dir = output_dir / node.test_path / "resource_usage_vs_limits"

        group_results = []
        for capture_dir in capture_dirs:
            try:
                group_results.append(parse_capture_group(capture_dir))
            except Exception:
                logger.warning("Failed to parse Prometheus capture %s", capture_dir, exc_info=True)

        if not group_results:
            continue

        try:
            report_path = generate_resource_report(group_results, source_dir)
        except Exception:
            logger.warning("Failed to generate resource report for %s", node_scope, exc_info=True)
            continue

        if report_path:
            rel_path = str(Path(report_path).relative_to(output_dir))
            reports.append(
                ReportFile(
                    source="resource_usage_vs_limits",
                    scope=node_scope,
                    title="Resource Usage vs Limits",
                    path=rel_path,
                )
            )
            logger.info("Generated resource report: %s", report_path)

    return reports


def _skip_prometheus_report(plugin_settings: dict[str, Any] | None) -> bool:
    """Honor the ``skip_prometheus_report`` plugin setting (default: false)."""
    return bool((plugin_settings or {}).get("skip_prometheus_report", False))


def _generate_prometheus_reports(model: UnifiedRunModel, output_dir: Path) -> list[ReportFile]:
    reports: list[ReportFile] = []

    for node in model.test_nodes:
        capture_dirs = find_prometheus_capture_dirs(node)
        if not capture_dirs:
            continue

        node_scope = str(node.test_path)
        source_dir = output_dir / node.test_path / "prometheus_metrics"

        for capture_dir in capture_dirs:
            try:
                group_result = parse_capture_group(capture_dir)
                report_path = generate_group_report(group_result, source_dir)
                rel_path = str(Path(report_path).relative_to(output_dir))
                reports.append(
                    ReportFile(
                        source="prometheus_metrics",
                        scope=node_scope,
                        title=group_result.group_name,
                        path=rel_path,
                    )
                )
                logger.info("Generated Prometheus report: %s", report_path)
            except Exception:
                logger.warning(
                    "Failed to generate Prometheus report for %s",
                    capture_dir,
                    exc_info=True,
                )

    return reports


def find_prometheus_capture_dirs(test_node: BaseTestNode) -> list[Path]:
    seen = set()
    results = []

    for artifact_path in test_node.artifact_paths:
        path = Path(artifact_path)
        if path.name != "metrics_metadata.yaml":
            continue
        if path.parent.name != "prometheus_metrics":
            continue

        capture_dir = path.parent.parent
        profiles_dir = capture_dir / "src" / "metric_profiles"
        if not profiles_dir.is_dir():
            continue

        if capture_dir not in seen:
            seen.add(capture_dir)
            results.append(capture_dir)

    return sorted(results)


def get_plugin() -> AgPraxisPlugin:
    return AgPraxisPlugin()
