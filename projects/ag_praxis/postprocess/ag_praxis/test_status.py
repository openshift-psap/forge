"""ag_praxis test status report — the composed red-flag report.

Extends the guidellm test status report (error rates, throughput, TTFT/TPOT)
with the generic Prometheus cluster sections (control plane, worker nodes,
pod usage) and the praxis-specific red flags: gateway 5xx ratio, Envoy-local
failure share, kuadrant/ext-proc/authorino health.

Everything is rendered into ONE report page by the shared
``projects.caliper.postprocess.prometheus.status`` module.
"""

from __future__ import annotations

import logging
from pathlib import Path
from statistics import fmean
from typing import Any

from projects.caliper.engine.model import BaseTestNode, UnifiedResultRecord, UnifiedRunModel
from projects.caliper.postprocess.prometheus.parser import CaptureGroupResult, parse_capture_group
from projects.caliper.postprocess.prometheus.status import (
    STATUS_OK,
    STATUS_UNKNOWN,
    RateWindow,
    StatusIndicator,
    StatusSection,
    build_control_plane_sections,
    build_pod_resource_sections,
    build_worker_node_sections,
    classify,
    find_metric,
    render_status_report,
    resolve_thresholds,
    series_stat,
    windowed_max,
)
from projects.guidellm.postprocess.guidellm.plotting.test_status import (
    build_guidellm_status_sections,
    extract_rate_windows,
)

from .auth_saturation_report import _find_authorino_cpu
from .cliff_report import _code_values
from .k8s_state import PraxisK8sState, load_praxis_k8s_state
from .plugin import find_prometheus_capture_dirs

logger = logging.getLogger(__name__)

REPORT_TITLE = "Test Status Report"

# Preferred red-flag thresholds for the ag_praxis test status report.
# The project config (orchestration/config.d/caliper.yaml) declares the same
# keys, all null: null means "use the preferred value defined here", a
# non-null value is an explicit override.
PRAXIS_STATUS_THRESHOLDS: dict[str, float | None] = {
    # guidellm benchmarks
    "error_rate_warn": 0.001,  # fraction of requests
    "error_rate_red": 0.01,
    "ttft_p95_warn": None,  # seconds; None = informational only
    "ttft_p95_red": None,
    "tpot_p95_warn": None,
    "tpot_p95_red": None,
    # control plane
    "apiserver_5xx_rate_warn": 0.0,  # req/s, mean over the capture window
    "apiserver_5xx_rate_red": 1.0,
    "apiserver_inflight_warn": 200.0,
    "apiserver_inflight_red": 500.0,
    "control_plane_cpu_warn": 0.70,  # fraction of capacity
    "control_plane_cpu_red": 0.90,
    # worker nodes
    "node_cpu_warn": 0.80,
    "node_cpu_red": 0.90,
    "node_memory_warn": 0.85,
    "node_memory_red": 0.95,
    # pod usage vs limits
    "pod_cpu_limit_warn": 0.80,  # fraction of the pod limit
    "pod_cpu_limit_red": 0.90,
    "pod_memory_limit_warn": 0.80,
    "pod_memory_limit_red": 0.90,
    # gateway / praxis-specific
    "istio_5xx_ratio_warn": 0.001,
    "istio_5xx_ratio_red": 0.01,
    "kuadrant_error_rate_warn": None,
    "kuadrant_error_rate_red": 0.0,
    "shim_reload_failure_warn": None,
    "shim_reload_failure_red": 0.0,
    "flowcontrol_rejected_warn": None,
    "flowcontrol_rejected_red": 0.0,
    "authorino_cpu_warn": 2.0,  # cores per pod (no limits captured)
    "authorino_cpu_red": 4.0,
}


def resolve_praxis_thresholds(overrides: dict[str, float | None] | None) -> dict[str, float | None]:
    """Resolve the report thresholds, ag_praxis flavor.

    Preference order: non-null config override > ``PRAXIS_STATUS_THRESHOLDS``
    > caliper ``DEFAULT_STATUS_THRESHOLDS``. A null value in the config means
    "no override", so the all-null project defaults resolve to the preferred
    values instead of disabling the red flags.
    """
    explicit = {key: value for key, value in (overrides or {}).items() if value is not None}
    return resolve_thresholds({**PRAXIS_STATUS_THRESHOLDS, **explicit})


def build_praxis_status_sections(
    group_results: list[CaptureGroupResult],
    k8s_state: PraxisK8sState | None,
    thresholds: dict[str, float | None],
    rate_windows: list[RateWindow] | None = None,
) -> list[StatusSection]:
    """Praxis-specific red flags: gateway 5xx, Envoy-local failures, ext-proc, authorino."""
    section = StatusSection(id="praxis", title="Praxis gateway path")

    _add_istio_indicators(section, group_results, thresholds, rate_windows)
    _add_kuadrant_indicators(section, group_results, thresholds)
    _add_auth_path_indicators(section, group_results, thresholds)
    _add_authorino_indicators(section, group_results, thresholds)
    _add_extproc_indicators(section, group_results, k8s_state)

    if not section.indicators and not section.figures:
        return []
    return [section]


def _add_istio_indicators(
    section: StatusSection,
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
    rate_windows: list[RateWindow] | None,
) -> None:
    ratio = find_metric(group_results, "istio_5xx_ratio")
    if ratio is not None:
        value = series_stat(ratio, agg="max")
        status = classify(
            value, thresholds["istio_5xx_ratio_warn"], thresholds["istio_5xx_ratio_red"]
        )
        section.indicators.append(
            StatusIndicator(
                id="istio_5xx_ratio",
                label="Gateway 5xx ratio (peak)",
                value=value,
                unit="fraction",
                status=status,
                threshold=f"warn > {thresholds['istio_5xx_ratio_warn']:.1%}, "
                f"red > {thresholds['istio_5xx_ratio_red']:.1%}",
                detail="share of gateway responses with a 5xx status",
            )
        )
        # Per-rate drilldown when the headline indicator is flagged.
        if status != STATUS_OK and rate_windows:
            for label, peak in windowed_max(ratio, rate_windows).items():
                section.indicators.append(
                    StatusIndicator(
                        id="istio_5xx_ratio",
                        label="Gateway 5xx ratio (peak)",
                        value=peak,
                        unit="fraction",
                        status=classify(
                            peak,
                            thresholds["istio_5xx_ratio_warn"],
                            thresholds["istio_5xx_ratio_red"],
                        ),
                        threshold="rate-window peak",
                        detail="peak 5xx ratio within the benchmark rate window",
                        scope=label,
                    )
                )

    requests = find_metric(group_results, "istio_requests_by_code")
    if requests is not None:
        for code in ("500", "503"):
            values = _code_values(requests, code)
            if not values:
                continue
            section.indicators.append(
                StatusIndicator(
                    id=f"istio_{code}_rate",
                    label=f"Gateway {code} response rate (mean)",
                    value=fmean(values),
                    unit="req/s",
                    status=STATUS_OK,  # the 5xx ratio above carries the verdict
                    detail="informational — see the gateway 5xx ratio indicator",
                )
            )

    _add_envoy_local_share(section, group_results)


def _add_envoy_local_share(section: StatusSection, group_results: list[CaptureGroupResult]) -> None:
    """Share of 500s with an unknown destination — generated by the gateway itself."""
    metric = find_metric(group_results, "istio_requests_by_code_destination")
    if metric is None:
        return

    total_500: list[float] = []
    envoy_local_500: list[float] = []
    for s in metric.series:
        if s.labels.get("response_code") != "500":
            continue
        total_500.extend(s.values)
        if s.labels.get("destination_workload") in ("unknown", "Unknown", ""):
            envoy_local_500.extend(s.values)

    if not total_500:
        return

    share = fmean(envoy_local_500) / fmean(total_500) if fmean(total_500) else None
    section.indicators.append(
        StatusIndicator(
            id="envoy_local_500_share",
            label="Envoy-local share of 500s (mean)",
            value=share,
            unit="fraction",
            status=STATUS_OK,
            detail="500s served by the gateway itself (unknown destination) — "
            "high values point at the auth/ext-proc path rather than the model",
        )
    )


def _add_kuadrant_indicators(
    section: StatusSection,
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
) -> None:
    for metric_name, label, warn_key, red_key in (
        (
            "kuadrant_errors_rate",
            "Kuadrant filter errors (peak)",
            "kuadrant_error_rate_warn",
            "kuadrant_error_rate_red",
        ),
        (
            "kuadrant_shim_vm_reload_failure_rate",
            "Wasm shim VM reload failures (peak)",
            "shim_reload_failure_warn",
            "shim_reload_failure_red",
        ),
    ):
        metric = find_metric(group_results, metric_name)
        if metric is None:
            continue
        value = series_stat(metric, agg="max")
        section.indicators.append(
            StatusIndicator(
                id=metric_name,
                label=label,
                value=value,
                unit="req/s",
                status=classify(value, thresholds[warn_key], thresholds[red_key]),
                threshold="any non-zero value is flagged",
                detail="wasm filter processing errors in the gateway data plane",
            )
        )

    denied = find_metric(group_results, "kuadrant_denied_rate")
    if denied is not None:
        value = series_stat(denied, agg="max")
        section.indicators.append(
            StatusIndicator(
                id="kuadrant_denied_rate",
                label="Kuadrant denied requests (peak)",
                value=value,
                unit="req/s",
                status=STATUS_OK,
                detail="informational — auth denials; correlate with the error rate",
            )
        )


def _add_auth_path_indicators(
    section: StatusSection,
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
) -> None:
    rejected = find_metric(group_results, "apiserver_flowcontrol_rejected_rate")
    if rejected is not None:
        value = series_stat(rejected, agg="max")
        section.indicators.append(
            StatusIndicator(
                id="apiserver_flowcontrol_rejected",
                label="API server APF rejected requests (peak)",
                value=value,
                unit="req/s",
                status=classify(
                    value,
                    thresholds["flowcontrol_rejected_warn"],
                    thresholds["flowcontrol_rejected_red"],
                ),
                threshold="any non-zero value is flagged",
                detail="requests rejected by API Priority & Fairness — the auth "
                "path saturating the Kubernetes API server",
            )
        )

    for metric_name, label in (
        ("apiserver_tokenreviews_rate", "TokenReview rate (peak)"),
        ("apiserver_subjectaccessreviews_rate", "SubjectAccessReview rate (peak)"),
    ):
        metric = find_metric(group_results, metric_name)
        if metric is None:
            continue
        section.indicators.append(
            StatusIndicator(
                id=metric_name,
                label=label,
                value=series_stat(metric, agg="max"),
                unit="req/s",
                status=STATUS_OK,
                detail="informational — per-request Kubernetes reviews issued by the auth path",
            )
        )


def _add_authorino_indicators(
    section: StatusSection,
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
) -> None:
    authorino_cpu = _find_authorino_cpu(group_results)
    if authorino_cpu is None:
        return

    if not authorino_cpu.series:
        section.indicators.append(
            StatusIndicator(
                id="authorino_cpu",
                label="Authorino CPU usage per pod (peak)",
                value=None,
                unit="cores",
                status=STATUS_UNKNOWN,
                detail="no authorino pods in the CPU captures",
            )
        )
        return

    for s in authorino_cpu.series:
        pod = s.labels.get("pod", "?")
        if not s.values:
            continue
        peak = max(s.values)
        section.indicators.append(
            StatusIndicator(
                id="authorino_cpu",
                label="Authorino CPU usage per pod (peak)",
                value=peak,
                unit="cores",
                status=classify(
                    peak, thresholds["authorino_cpu_warn"], thresholds["authorino_cpu_red"]
                ),
                threshold=f"warn > {thresholds['authorino_cpu_warn']:g} cores, "
                f"red > {thresholds['authorino_cpu_red']:g} cores",
                detail="absolute usage — no CPU limits are captured for authorino",
                scope=pod,
            )
        )


def _add_extproc_indicators(
    section: StatusSection,
    group_results: list[CaptureGroupResult],
    k8s_state: PraxisK8sState | None,
) -> None:
    inflight = find_metric(group_results, "praxis_extproc_streams_inflight")
    if inflight is None:
        return

    if not inflight.series:
        section.indicators.append(
            StatusIndicator(
                id="extproc_occupancy",
                label="ext_proc streams in-flight (peak)",
                value=None,
                unit="streams",
                status=STATUS_UNKNOWN,
                detail="ext_proc metrics not captured in this run",
            )
        )
        return

    budget = k8s_state.effective_budget() if k8s_state else None
    peak = series_stat(inflight, agg="max")
    if budget:
        occupancy = peak / budget if peak is not None else None
        detail = f"peak {peak:.0f} of {budget} effective max_requests budget"
        threshold = "warn > 90% of the effective budget"
    else:
        occupancy = None
        detail = f"peak {peak:.0f} streams; effective budget unknown (no k8s state captured)"
        threshold = "effective budget unknown"
    section.indicators.append(
        StatusIndicator(
            id="extproc_occupancy",
            label="ext_proc stream occupancy (peak / budget)",
            value=occupancy,
            unit="fraction",
            status=classify(occupancy, 0.90, None) if occupancy is not None else STATUS_UNKNOWN,
            threshold=threshold,
            detail=detail,
        )
    )


def generate_composed_test_status_report(
    model: UnifiedRunModel,
    output_dir: Path,
    plugin_settings: dict[str, Any] | None = None,
    report_number: int | None = None,
) -> Path | None:
    """One composed report: guidellm + generic prometheus + praxis sections."""
    settings = plugin_settings or {}
    thresholds = resolve_praxis_thresholds(settings.get("test_status_thresholds"))
    legend_keys = settings.get("legend_keys")

    guidellm_records = [
        r
        for r in model.unified_result_records
        if r.run_identity.get("guidellm") and not r.metrics.get("no_benchmarks_found")
    ]
    if not guidellm_records:
        return None

    sections = build_guidellm_status_sections(guidellm_records, thresholds, legend_keys)

    nodes_by_path = {str(node.test_path): node for node in model.test_nodes}
    for record in guidellm_records:
        node = nodes_by_path.get(record.test_base_path)
        if node is None:
            continue
        sections += _node_prometheus_sections(node, record, thresholds)

    if not sections:
        return None

    source_dir = output_dir / "global" / "guidellm"
    return render_status_report(sections, source_dir, REPORT_TITLE, report_number)


def _node_prometheus_sections(
    node: BaseTestNode,
    record: UnifiedResultRecord,
    thresholds: dict[str, float | None],
) -> list[StatusSection]:
    capture_dirs = find_prometheus_capture_dirs(node)
    if not capture_dirs:
        return []

    group_results: list[CaptureGroupResult] = []
    for capture_dir in capture_dirs:
        try:
            group_results.append(parse_capture_group(capture_dir))
        except Exception:
            logger.warning("Failed to parse Prometheus capture %s", capture_dir, exc_info=True)
    if not group_results:
        return []

    rate_windows = extract_rate_windows(node)

    endpoint = str(record.distinguishing_labels.get("endpoint", node.test_path))
    sections = (
        build_control_plane_sections(group_results, thresholds, rate_windows)
        + build_worker_node_sections(group_results, thresholds, rate_windows)
        + build_pod_resource_sections(group_results, thresholds, rate_windows)
        + build_praxis_status_sections(
            group_results, load_praxis_k8s_state(node), thresholds, rate_windows
        )
    )
    for section in sections:
        section.id = f"{_slug(endpoint)}_{section.id}"
        section.title = f"{endpoint} — {section.title}"
    return sections


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")
