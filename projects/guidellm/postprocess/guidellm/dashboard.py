"""Shared GuideLLM helpers for dashboard-compatible CSV exports."""

from __future__ import annotations

import csv
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from projects.caliper.engine.kpi import (
    KpiCatalogEntry,
    KpiRecord,
)
from projects.caliper.engine.model import (
    BaseTestNode,
    ParseResult,
    UnifiedResultRecord,
    UnifiedRunModel,
)
from projects.guidellm.toolbox.run_guidellm_benchmark import (
    ITERATION_ID_MARKER,
    SKIP_FROM_POSTPROCESSING_MARKER,
)

logger = logging.getLogger(__name__)


# suffix, curve key, dashboard column, unit, higher-is-better
DASHBOARD_METRICS: tuple[tuple[str, str, str, str, bool | None], ...] = (
    ("output_tok_per_sec", "output_tok_per_sec", "output_tok/sec", "tokens/s", True),
    ("total_tok_per_sec", "total_tok_per_sec", "total_tok/sec", "tokens/s", True),
    ("measured_concurrency", "request_concurrency", "measured concurrency", "count", None),
    ("measured_rps", "measured_rps", "measured rps", "req/s", True),
    ("intended_concurrency", "intended_concurrency", "intended concurrency", "count", None),
    ("completed_requests", "successful_requests", "successful_requests", "count", True),
    ("failed_requests", "errored_requests", "errored_requests", "count", False),
    ("ttft_median", "ttft_median", "ttft_median", "s", False),
    ("ttft_p95", "ttft_p95", "ttft_p95", "s", False),
    ("ttft_p99", "ttft_p99", "ttft_p99", "s", False),
    ("ttft_p1", "ttft_p1", "ttft_p1", "s", False),
    ("ttft_p999", "ttft_p999", "ttft_p999", "s", False),
    ("ttft_mean", "ttft_mean", "ttft_mean", "s", False),
    ("tpot_median", "tpot_median", "tpot_median", "s", False),
    ("tpot_p95", "tpot_p95", "tpot_p95", "s", False),
    ("tpot_p99", "tpot_p99", "tpot_p99", "s", False),
    ("tpot_p1", "tpot_p1", "tpot_p1", "s", False),
    ("tpot_p999", "tpot_p999", "tpot_p999", "s", False),
    ("itl_median", "itl_median", "itl_median", "s", False),
    ("itl_p95", "itl_p95", "itl_p95", "s", False),
    ("itl_p99", "itl_p99", "itl_p99", "s", False),
    ("itl_p1", "itl_p1", "itl_p1", "s", False),
    ("itl_p999", "itl_p999", "itl_p999", "s", False),
    ("itl_mean", "itl_mean", "itl_mean", "s", False),
    ("request_latency_median", "request_latency_median", "request_latency_median", "s", False),
    ("request_latency_min", "request_latency_min", "request_latency_min", "s", False),
    ("request_latency_max", "request_latency_max", "request_latency_max", "s", False),
    (
        "prompt_token_count_mean",
        "prompt_token_count_mean",
        "prompt_token_count_mean",
        "tokens",
        None,
    ),
    ("prompt_token_count_p99", "prompt_token_count_p99", "prompt_token_count_p99", "tokens", None),
    (
        "output_token_count_mean",
        "output_token_count_mean",
        "output_token_count_mean",
        "tokens",
        None,
    ),
    ("output_token_count_p99", "output_token_count_p99", "output_token_count_p99", "tokens", None),
)

SECONDS_TO_MS_COLUMNS = frozenset(
    column
    for _, _, column, unit, _ in DASHBOARD_METRICS
    if unit == "s" and not column.startswith("request_latency_")
)

# Metadata that can be emitted as dashboard labels. Runtime/test labels are
# merged last by ``dashboard_metadata_labels`` and therefore take precedence
# over values recovered from artifacts.
DASHBOARD_METADATA_LABEL_KEYS = frozenset(
    {
        "product_version",
        "deployment_profile",
        "model_name",
        "hf_model_id",
        "cluster",
        "benchmark_key",
        "replicas",
        "tensor_parallel_size",
        "runtime_args",
        "image_tag",
        "router_config",
        "gpu_type",
        "mlflow_run_id",
        "mlflow_experiment_id",
    }
)


def is_benchmarks_artifact(path: Path) -> bool:
    """Return whether ``path`` is a GuideLLM benchmark result artifact."""
    if (path.parent / SKIP_FROM_POSTPROCESSING_MARKER).exists():
        return False
    return path.suffix == ".json" and (
        path.name == "benchmarks.json" or path.name.startswith("benchmarks-")
    )


def read_iteration_id(results_dir: Path, problems: list[str] | None = None) -> int:
    """Return the repetition index recorded next to results in ``results_dir``.

    The benchmark toolbox writes the ``iteration_id`` marker next to each
    run's results (the ``skip_from_postprocessing`` convention). Files
    without the marker (runs from before the repeated-sweep feature, or
    single-iteration sweeps) are iteration 1. A malformed marker is
    reported through ``problems`` and treated as iteration 1, so one bad
    marker cannot silently drop a run's results from post-processing.
    """
    marker = results_dir / ITERATION_ID_MARKER
    if not marker.exists():
        return 1
    try:
        return int(marker.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        if problems is not None:
            problems.append(
                f"Malformed iteration marker {marker}: treating the results as iteration 1"
            )
        return 1


def canonical_json(value: Any) -> str:
    """Serialize structured metadata deterministically for labels and CSVs."""
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def normalize_product_version(value: Any) -> str:
    """Normalize RHOAI/KServe versions to the dashboard naming convention."""
    text = str(value or "")
    match = re.fullmatch(r"v(\d+)\.(\d+)\.\d+-ea\.(\d+)", text, re.IGNORECASE)
    if match:
        major, minor, early_access = match.groups()
        return f"RHOAI-{major}.{minor}-EA{early_access}"
    return text


def deployment_metadata_from_profile(
    profile: dict[str, Any], *, profile_name: str | None = None
) -> dict[str, Any]:
    """Extract shared deployment metadata from a resolved deployment profile."""
    metadata: dict[str, Any] = {}
    if profile_name:
        metadata["deployment_profile"] = profile_name
    if "scheduler" in profile:
        metadata["router_config"] = canonical_json(profile["scheduler"])
    elif profile.get("scheduler_manifest"):
        metadata["router_config"] = canonical_json(
            {"scheduler_manifest": profile["scheduler_manifest"]}
        )
    return metadata


def dashboard_metadata_labels(record_metrics: dict[str, Any]) -> dict[str, str]:
    """Build metadata labels with explicit runtime KPI labels taking precedence."""
    labels = {
        key: str(value)
        for key, value in record_metrics.items()
        if key in DASHBOARD_METADATA_LABEL_KEYS and value is not None
    }
    kpi_labels = record_metrics.get("kpi_labels", {})
    if isinstance(kpi_labels, dict):
        labels.update({key: str(value) for key, value in kpi_labels.items()})
    return labels


def validate_dashboard_fieldnames(fieldnames: list[str] | tuple[str, ...]) -> None:
    """Reject CSV schemas that would silently drop a dashboard metric."""
    missing = sorted({column for *_, column, _, _ in DASHBOARD_METRICS} - set(fieldnames))
    if missing:
        raise ValueError(f"Dashboard CSV fieldnames omit dashboard metrics: {', '.join(missing)}")


def _successful_stat(metrics: dict[str, Any], name: str, key: str) -> Any:
    return metrics.get(name, {}).get("successful", {}).get(key)


def _successful_percentile(metrics: dict[str, Any], name: str, key: str) -> Any:
    return metrics.get(name, {}).get("successful", {}).get("percentiles", {}).get(key)


def _milliseconds_to_seconds(value: Any) -> Any:
    return value / 1000.0 if value is not None else None


def enrich_guidellm_parse_result(
    base_result: ParseResult, nodes: list[BaseTestNode]
) -> ParseResult:
    """Preserve dashboard metrics from raw GuideLLM files on parsed records."""
    job_mlflow_destination = _read_job_mlflow_destination()
    nodes_by_path = {str(node.test_path): node for node in nodes}
    records: list[UnifiedResultRecord] = []
    warnings = list(base_result.warnings)
    for record in base_result.records:
        node = nodes_by_path.get(record.test_base_path)
        if node is None or record.metrics.get("no_benchmarks_found"):
            records.append(record)
            continue
        extra, curves = _extract_dashboard_metrics(node, warnings)
        metrics = {**record.metrics, **extra}
        # Parallel to the raw curve points, consumed here and not exported
        iteration_ids = metrics.pop("iteration_ids", [])
        if job_mlflow_destination:
            if not metrics.get("mlflow_run_id"):
                metrics["mlflow_run_id"] = job_mlflow_destination["run_id"]
            if not metrics.get("mlflow_experiment_id"):
                metrics["mlflow_experiment_id"] = job_mlflow_destination["experiment_id"]
        combined_curves = {
            **metrics.get("performance_curves", {}),
            **curves,
        }
        original_concurrencies = combined_curves.get("intended_concurrency", [])
        # Only trust the iteration ids while they line up with the curve points:
        # the parser and the dashboard enumerate the same files in the same
        # order, but a half-read artifact must not shift every point's iteration.
        repeated = len(set(iteration_ids)) > 1 and len(iteration_ids) == len(original_concurrencies)
        parse_notes = list(record.parse_notes)
        if len(set(iteration_ids)) > 1 and not repeated:
            warnings.append(
                f"{record.test_base_path}: {len(iteration_ids)} iteration ids for "
                f"{len(original_concurrencies)} curve points; "
                "repeated-sweep iterations were not aggregated"
            )
        # request_rate is a flat per-point list alongside the curves: collapse it
        # in the same pass so it cannot drift from them.
        collapse_input = dict(combined_curves)
        request_rate = metrics.get("request_rate", [])
        if request_rate and len(request_rate) == len(original_concurrencies):
            collapse_input["request_rate"] = request_rate

        merged_curves, merged_breakdown, merged_scatter = _merge_replica_performance_curves(
            collapse_input,
            metrics.get("error_breakdown"),
            metrics.get("request_scatter"),
            iterations=iteration_ids if repeated else None,
        )
        merged_curves = dict(merged_curves)
        merged_request_rate = merged_curves.pop("request_rate", None)
        metrics["performance_curves"] = merged_curves
        if merged_request_rate is not None:
            metrics["request_rate"] = merged_request_rate
        merged_concurrencies = merged_curves.get("intended_concurrency", [])
        if merged_concurrencies and len(merged_concurrencies) != len(original_concurrencies):
            # Replica points were collapsed by _merge_replica_performance_curves:
            # percentile curve values are averages of per-replica percentiles, not
            # percentiles of combined observations. Reports read this flag to
            # disclose that.
            metrics["performance_curves_replica_merged"] = True
        if repeated:
            metrics["repeated_iterations"] = _iteration_samples(collapse_input, iteration_ids)
            parse_notes.append(
                f"Aggregated {len(set(iteration_ids))} repeated-sweep iterations per level (mean)"
            )
        if merged_breakdown is not None:
            metrics["error_breakdown"] = merged_breakdown
        if merged_scatter is not None:
            metrics["request_scatter"] = merged_scatter
        records.append(
            UnifiedResultRecord(
                test_base_path=record.test_base_path,
                distinguishing_labels=record.distinguishing_labels,
                metrics=metrics,
                run_identity=record.run_identity,
                parse_notes=parse_notes,
            )
        )
    return ParseResult(records=records, warnings=warnings)


def _read_job_mlflow_destination() -> dict[str, str]:
    """Read the single Fournos job-level MLflow destination for dashboard labels."""
    from projects.core.library import env

    if not env.running_inside_fournos():
        return {}

    from projects.caliper.orchestration.export import read_mlflow_destination_marker

    destination = read_mlflow_destination_marker()
    if destination is None:
        logger.warning(
            "FOURNOS CI is enabled but no MLflow destination marker was found; "
            "dashboard MLflow IDs will be empty"
        )
        return {}
    return {
        "run_id": destination.run_id,
        "experiment_id": destination.experiment_id,
    }


def _benchmark_streams(benchmark: dict[str, Any]) -> float:
    """Sort key shared with the parser: the benchmark's intended concurrency."""
    strategy = benchmark.get("config", {}).get("strategy", {}) or benchmark.get(
        "scheduler", {}
    ).get("strategy", {})
    return float(strategy.get("streams", 0) or 0)


def _extract_dashboard_metrics(
    node: BaseTestNode, problems: list[str] | None = None
) -> tuple[dict[str, Any], dict[str, list]]:
    files = sorted(path for path in node.artifact_paths if is_benchmarks_artifact(path))
    # (iteration, benchmark) pairs: the iteration_id marker lives next to the
    # results, so every benchmark in one file shares its file's iteration.
    entries: list[tuple[int, dict[str, Any]]] = []
    iteration_by_dir: dict[Path, int] = {}
    metadata: dict[str, Any] = {}
    args: dict[str, Any] = {}
    spec: dict[str, Any] = {}
    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as error:
            logger.warning("Failed to read GuideLLM benchmark artifact %s: %s", path, error)
            continue
        if path.parent not in iteration_by_dir:
            # Read once per results directory: all its replica files share the
            # marker, and a malformed one must be reported only once.
            iteration_by_dir[path.parent] = read_iteration_id(path.parent, problems)
        iteration = iteration_by_dir[path.parent]
        entries.extend((iteration, benchmark) for benchmark in payload.get("benchmarks", []))
        metadata = metadata or payload.get("metadata", {})
        args = args or payload.get("args", {})
        spec = spec or payload.get("config", {}).get("spec", {})
    if not entries:
        return {}, {}

    # Stable sort on the same key the parser uses, so the dashboard curve
    # points stay index-aligned with the parser's across both halves.
    entries.sort(key=lambda entry: _benchmark_streams(entry[1]))
    benchmarks = [benchmark for _, benchmark in entries]
    iteration_ids = [iteration for iteration, _ in entries]
    data_values = args.get("data", []) if isinstance(args, dict) else []
    if not data_values:
        spec_data = spec.get("data", [])
        if isinstance(spec_data, list) and spec_data:
            data_values = spec_data
    if not data_values:
        fallback_data = (
            benchmarks[0]
            .get("benchmarker", {})
            .get("requests", {})
            .get("attributes", {})
            .get("data")
        )
        data_values = [fallback_data] if fallback_data else []
    data_value = data_values[0] if isinstance(data_values, list) and data_values else data_values
    tokens: dict[str, Any] = {}
    if isinstance(data_value, dict):
        tokens = data_value
    elif data_value:
        data_text = str(data_value)
        try:
            parsed_data = json.loads(data_text)
            if isinstance(parsed_data, dict):
                tokens = parsed_data
        except json.JSONDecodeError:
            tokens = dict(re.findall(r"(\w+)=([\d.]+)", data_text))
    token_data = tokens
    prefix_buckets = tokens.get("prefix_buckets")
    if (
        isinstance(prefix_buckets, list)
        and len(prefix_buckets) == 1
        and isinstance(prefix_buckets[0], dict)
    ):
        token_data = {**tokens, **prefix_buckets[0]}
    starts = [
        b.get("scheduler_metrics", {}).get("start_time", b.get("start_time")) for b in benchmarks
    ]
    ends = [b.get("scheduler_metrics", {}).get("end_time", b.get("end_time")) for b in benchmarks]
    starts = [value for value in starts if value is not None]
    ends = [value for value in ends if value is not None]
    request_type = ""
    if isinstance(args, dict) and args.get("request_type"):
        request_type = args["request_type"]
    elif spec.get("backend", {}).get("request_format"):
        request_type = spec["backend"]["request_format"]
    extra = {
        "guidellm_version": metadata.get("guidellm_version", ""),
        "prompt_toks": int(float(tokens["prompt_tokens"])) if "prompt_tokens" in tokens else "",
        "output_toks": int(float(tokens["output_tokens"])) if "output_tokens" in tokens else "",
        "turns": int(float(tokens["turns"])) if "turns" in tokens else "",
        "prefix_tokens": (
            int(float(token_data["prefix_tokens"])) if "prefix_tokens" in token_data else ""
        ),
        "prefix_count": (
            int(float(token_data["prefix_count"])) if "prefix_count" in token_data else ""
        ),
        "request_type": request_type,
        "guidellm_start_time_ms": int(min(starts) * 1000) if starts else "",
        "guidellm_end_time_ms": int(max(ends) * 1000) if ends else "",
    }
    curves = {curve_key: [] for _, curve_key, _, _, _ in DASHBOARD_METRICS}
    run_uuids: dict[int, str] = {}
    error_breakdown: list[dict[str, int]] = []
    request_scatter: list[dict[str, Any]] = []
    for benchmark in benchmarks:
        metrics = benchmark.get("metrics", {})
        strategy = benchmark.get("config", {}).get("strategy", {}) or benchmark.get(
            "scheduler", {}
        ).get("strategy", {})
        intended_concurrency = strategy.get("streams", strategy.get("max_concurrency"))

        totals = (
            benchmark.get("scheduler_metrics", {}).get("requests_made", {})
            or benchmark.get("request_totals", {})
            or benchmark.get("run_stats", {}).get("requests_made", {})
            or metrics.get("request_totals", {})
        )
        if intended_concurrency is not None:
            run_uuids[int(float(intended_concurrency))] = str(
                benchmark.get("config", {}).get("run_id") or benchmark.get("run_id") or ""
            )
        values = {
            "output_tok_per_sec": _successful_stat(metrics, "output_tokens_per_second", "mean"),
            "total_tok_per_sec": _successful_stat(metrics, "tokens_per_second", "mean"),
            "request_concurrency": _successful_stat(metrics, "request_concurrency", "mean"),
            "measured_rps": _successful_stat(metrics, "requests_per_second", "mean"),
            "intended_concurrency": intended_concurrency,
            "successful_requests": totals.get("successful", 0),
            "errored_requests": totals.get("errored", 0),
            "ttft_median": _milliseconds_to_seconds(
                _successful_stat(metrics, "time_to_first_token_ms", "median")
            ),
            "ttft_p95": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_to_first_token_ms", "p95")
            ),
            "ttft_p99": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_to_first_token_ms", "p99")
            ),
            "ttft_p1": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_to_first_token_ms", "p01")
            ),
            "ttft_p999": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_to_first_token_ms", "p999")
            ),
            "ttft_mean": _milliseconds_to_seconds(
                _successful_stat(metrics, "time_to_first_token_ms", "mean")
            ),
            "tpot_median": _milliseconds_to_seconds(
                _successful_stat(metrics, "time_per_output_token_ms", "median")
            ),
            "tpot_p95": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_per_output_token_ms", "p95")
            ),
            "tpot_p99": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_per_output_token_ms", "p99")
            ),
            "tpot_p1": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_per_output_token_ms", "p01")
            ),
            "tpot_p999": _milliseconds_to_seconds(
                _successful_percentile(metrics, "time_per_output_token_ms", "p999")
            ),
            "itl_median": _milliseconds_to_seconds(
                _successful_stat(metrics, "inter_token_latency_ms", "median")
            ),
            "itl_p95": _milliseconds_to_seconds(
                _successful_percentile(metrics, "inter_token_latency_ms", "p95")
            ),
            "itl_p99": _milliseconds_to_seconds(
                _successful_percentile(metrics, "inter_token_latency_ms", "p99")
            ),
            "itl_p1": _milliseconds_to_seconds(
                _successful_percentile(metrics, "inter_token_latency_ms", "p01")
            ),
            "itl_p999": _milliseconds_to_seconds(
                _successful_percentile(metrics, "inter_token_latency_ms", "p999")
            ),
            "itl_mean": _milliseconds_to_seconds(
                _successful_stat(metrics, "inter_token_latency_ms", "mean")
            ),
            "request_latency_median": _successful_stat(metrics, "request_latency", "median"),
            "request_latency_min": _successful_stat(metrics, "request_latency", "min"),
            "request_latency_max": _successful_stat(metrics, "request_latency", "max"),
            "prompt_token_count_mean": _successful_stat(metrics, "prompt_token_count", "mean"),
            "prompt_token_count_p99": _successful_percentile(metrics, "prompt_token_count", "p99"),
            "output_token_count_mean": _successful_stat(metrics, "output_token_count", "mean"),
            "output_token_count_p99": _successful_percentile(metrics, "output_token_count", "p99"),
        }
        for key in curves:
            curves[key].append(values.get(key))

        point_errors: dict[str, int] = {}
        for req in benchmark.get("requests", {}).get("errored", []):
            error_msg = req.get("info", {}).get("error") or "unknown"
            point_errors[error_msg] = point_errors.get(error_msg, 0) + 1
        error_breakdown.append(point_errors)

        bench_start = (
            benchmark.get("scheduler_metrics", {}).get("start_time")
            or benchmark.get("start_time")
            or 0
        )
        scatter_times: list[float] = []
        scatter_latencies: list[float] = []
        scatter_output_tokens: list[Any] = []
        scatter_prompt_tokens: list[Any] = []
        for req in benchmark.get("requests", {}).get("successful", []):
            t = req.get("request_start_time")
            lat = req.get("request_latency")
            if t is not None and lat is not None:
                scatter_times.append(t - bench_start)
                scatter_latencies.append(lat)
                scatter_output_tokens.append(req.get("output_tokens"))
                scatter_prompt_tokens.append(req.get("prompt_tokens"))
        # errored requests have no request_latency, but start/end times are populated:
        # the error-response latency is end - start
        scatter_error_times: list[float] = []
        scatter_error_latencies: list[float] = []
        for req in benchmark.get("requests", {}).get("errored", []):
            t = req.get("request_start_time")
            t_end = req.get("request_end_time")
            if t is not None and t_end is not None:
                scatter_error_times.append(t - bench_start)
                scatter_error_latencies.append(t_end - t)
        request_scatter.append(
            {
                "concurrency": intended_concurrency,
                "start_times": scatter_times,
                "latencies": scatter_latencies,
                "output_tokens": scatter_output_tokens,
                "prompt_tokens": scatter_prompt_tokens,
                "error_start_times": scatter_error_times,
                "error_latencies": scatter_error_latencies,
            }
        )

    extra["run_uuids"] = run_uuids
    extra["error_breakdown"] = error_breakdown
    extra["request_scatter"] = request_scatter
    # Parallel to every curve point; consumed by enrich_guidellm_parse_result
    # to collapse repeated-sweep iterations, then dropped from the metrics.
    extra["iteration_ids"] = iteration_ids

    per_turn = _extract_per_turn_curves(benchmarks)
    if per_turn:
        extra["per_turn_curves"] = per_turn

    return extra, curves


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100.0
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    return sorted_vals[f] + (k - f) * (sorted_vals[c] - sorted_vals[f])


def _extract_per_turn_curves(
    benchmarks: list[dict[str, Any]],
) -> dict[str, dict[str, list]]:
    """Compute per-turn metric curves from individual request records.

    Returns ``{"0": {curve_key: [value_per_benchmark_point]}, ...}``
    when multiple turns exist, otherwise an empty dict.  Keys are
    stringified integers so they survive JSON round-trips through the
    caliper cache.
    """
    all_turns: set[int] = set()
    for bench in benchmarks:
        for bucket in ("successful", "errored"):
            for req in bench.get("requests", {}).get(bucket, []):
                ti = req.get("info", {}).get("turn_index")
                if ti is not None:
                    all_turns.add(ti)

    if len(all_turns) <= 1:
        return {}

    per_turn: dict[str, dict[str, list]] = {}
    for turn_idx in sorted(all_turns):
        curves: dict[str, list] = {curve_key: [] for _, curve_key, _, _, _ in DASHBOARD_METRICS}
        for bench in benchmarks:
            reqs = [
                r
                for r in bench.get("requests", {}).get("successful", [])
                if r.get("info", {}).get("turn_index") == turn_idx
            ]
            errored = len(
                [
                    r
                    for r in bench.get("requests", {}).get("errored", [])
                    if r.get("info", {}).get("turn_index") == turn_idx
                ]
            )
            strategy = bench.get("config", {}).get("strategy", {}) or bench.get(
                "scheduler", {}
            ).get("strategy", {})

            if not reqs and not errored:
                for key in curves:
                    curves[key].append(None)
                continue

            values = _turn_metric_values(reqs, strategy, errored_count=errored)
            for key in curves:
                curves[key].append(values.get(key))

        per_turn[str(turn_idx)] = curves

    return per_turn


def _turn_metric_values(
    reqs: list[dict[str, Any]], strategy: dict, *, errored_count: int = 0
) -> dict[str, Any]:
    """Compute dashboard metric values from individual requests for one turn."""

    def _sorted_field(field: str) -> list[float]:
        return sorted(r[field] for r in reqs if r.get(field) is not None)

    def _mean(vals: list[float]) -> float | None:
        return sum(vals) / len(vals) if vals else None

    def _median(vals: list[float]) -> float | None:
        n = len(vals)
        if not n:
            return None
        return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

    ttft = _sorted_field("time_to_first_token_ms")
    itl = _sorted_field("inter_token_latency_ms")
    tpot = _sorted_field("time_per_output_token_ms")
    lat = _sorted_field("request_latency")
    ptoks = _sorted_field("prompt_tokens")
    otoks = _sorted_field("output_tokens")
    otps = _sorted_field("output_tokens_per_second")
    tps = _sorted_field("tokens_per_second")

    return {
        "output_tok_per_sec": _mean(otps),
        "total_tok_per_sec": _mean(tps),
        "request_concurrency": None,
        "measured_rps": None,
        "intended_concurrency": strategy.get("streams", strategy.get("max_concurrency")),
        "successful_requests": len(reqs),
        "errored_requests": errored_count,
        "ttft_median": _milliseconds_to_seconds(_median(ttft)),
        "ttft_p95": _milliseconds_to_seconds(_percentile(ttft, 95)),
        "ttft_p99": _milliseconds_to_seconds(_percentile(ttft, 99)),
        "ttft_p1": _milliseconds_to_seconds(_percentile(ttft, 1)),
        "ttft_p999": _milliseconds_to_seconds(_percentile(ttft, 99.9)),
        "ttft_mean": _milliseconds_to_seconds(_mean(ttft)),
        "tpot_median": _milliseconds_to_seconds(_median(tpot)),
        "tpot_p95": _milliseconds_to_seconds(_percentile(tpot, 95)),
        "tpot_p99": _milliseconds_to_seconds(_percentile(tpot, 99)),
        "tpot_p1": _milliseconds_to_seconds(_percentile(tpot, 1)),
        "tpot_p999": _milliseconds_to_seconds(_percentile(tpot, 99.9)),
        "itl_median": _milliseconds_to_seconds(_median(itl)),
        "itl_p95": _milliseconds_to_seconds(_percentile(itl, 95)),
        "itl_p99": _milliseconds_to_seconds(_percentile(itl, 99)),
        "itl_p1": _milliseconds_to_seconds(_percentile(itl, 1)),
        "itl_p999": _milliseconds_to_seconds(_percentile(itl, 99.9)),
        "itl_mean": _milliseconds_to_seconds(_mean(itl)),
        "request_latency_median": _median(lat),
        "request_latency_min": min(lat) if lat else None,
        "request_latency_max": max(lat) if lat else None,
        "prompt_token_count_mean": _mean(ptoks),
        "prompt_token_count_p99": _percentile(ptoks, 99),
        "output_token_count_mean": _mean(otoks),
        "output_token_count_p99": _percentile(otoks, 99),
    }


_SUM_CURVE_KEYS = frozenset(
    {
        "output_tok_per_sec",
        "total_tok_per_sec",
        "request_concurrency",
        "measured_rps",
        "intended_concurrency",
        "successful_requests",
        "errored_requests",
    }
)

# Curves reporting the highest observed value: merging replicas must keep the
# highest replica observation. Averaging per-replica maxima would understate
# the true maximum.
_MAX_CURVE_KEYS = frozenset(
    {
        "ttft_max",
        "request_latency_max",
        "request_rate_max",
        "output_tokens_per_second_max",
    }
)


def _compute_x_scale(intended_concurrency: list) -> dict[float, float]:
    """Map each unique intended_concurrency value to its cumulated x based on replica count."""
    from collections import Counter

    counts = Counter(float(v) for v in intended_concurrency if v is not None)
    return {x: x * count for x, count in counts.items()}


def _aggregate_replica_curve(
    curve_data: list[list[float]],
    curve_key: str,
    x_scale: dict[float, float] | None = None,
) -> list[list[float]]:
    """Aggregate duplicate x-values from multi-replica curves.

    For throughput/count metrics (in _SUM_CURVE_KEYS): sum across replicas.
    For max metrics (in _MAX_CURVE_KEYS): the highest replica observation.
    For latency/per-request metrics: mean across replicas.
    The x-axis (intended_concurrency) is always summed to represent total concurrency.
    Colliding cumulated x-values are resolved with the same aggregation rule.

    When x_scale is provided, it is used for the x mapping instead of deriving
    per-curve replica counts, keeping x-values aligned across metrics.
    """
    from collections import OrderedDict

    groups: OrderedDict[float, list[float]] = OrderedDict()
    for x, y in curve_data:
        groups.setdefault(x, []).append(y)

    if x_scale is None and all(len(ys) == 1 for ys in groups.values()):
        return curve_data

    use_sum = curve_key in _SUM_CURVE_KEYS
    use_max = curve_key in _MAX_CURVE_KEYS

    def _aggregate(ys: list[float]) -> float:
        if use_max:
            return max(ys)
        if use_sum:
            return sum(ys)
        return sum(ys) / len(ys)

    cumulated: OrderedDict[float, list[float]] = OrderedDict()
    for x, ys in groups.items():
        cumulated_x = x_scale[x] if x_scale and x in x_scale else x * len(ys)
        cumulated.setdefault(cumulated_x, []).append(_aggregate(ys))

    result = []
    for cx, agg_ys in cumulated.items():
        result.append([cx, _aggregate(agg_ys)])

    result.sort(key=lambda p: p[0])
    return result


_PARSER_SUM_CURVE_KEYS = frozenset(
    {
        "tokens_per_second",
        "input_tokens_per_second",
        "output_tokens_per_second",
        "successful_requests",
        "errored_requests",
        "request_concurrency",
        "intended_concurrency",
        # Not a performance_curves key: the flat request_rate list is collapsed
        # through the same pass (see enrich_guidellm_parse_result), and the
        # per-replica rates of one execution add up to the level's rate.
        "request_rate",
    }
)

# Per-update rate percentile curves ("request_rate_p50",
# "output_tokens_per_second_p90", ...). The system-level instantaneous rate
# is the sum of the replicas', so these merge by sum like the throughput
# metrics, staying on the cumulated scale of the aggregate curves — unlike
# latency percentiles, which keep the per-replica average. Summing the
# per-replica percentiles approximates the percentile of the sum: exact when
# replica bursts coincide in time (they do on correlated paths through a
# shared gateway), overstating the tails for fully independent replicas. The
# exact joint distribution is not recoverable from the per-replica percentile
# summaries.
_RATE_PERCENTILE_CURVE_PREFIXES = ("request_rate_p", "output_tokens_per_second_p")


def _merge_execution_values(key: str, vals: list[float]) -> float:
    """Collapse one execution's replica observations for ``key``."""
    if key in _PARSER_SUM_CURVE_KEYS or key in _SUM_CURVE_KEYS:
        return sum(vals)
    if key in _MAX_CURVE_KEYS:
        return max(vals)
    if key.startswith(_RATE_PERCENTILE_CURVE_PREFIXES):
        return sum(vals)
    return sum(vals) / len(vals)


def _group_executions(
    concurrencies: list, iterations: list[int] | None
) -> OrderedDict[float, OrderedDict[int, list[int]]]:
    """Group curve point indices by concurrency, then by repeated-sweep iteration.

    Each concurrency maps to one index group per iteration — the replicas of a
    single execution of that level. Without iteration ids (or with a single
    iteration) every concurrency maps to exactly one group, which reproduces
    the plain replica grouping.
    """
    groups: OrderedDict[float, OrderedDict[int, list[int]]] = OrderedDict()
    for i, conc in enumerate(concurrencies):
        iteration = iterations[i] if iterations is not None and i < len(iterations) else 1
        groups.setdefault(conc, OrderedDict()).setdefault(iteration, []).append(i)

    return OrderedDict(
        (conc, OrderedDict((it, by_iteration[it]) for it in sorted(by_iteration)))
        for conc, by_iteration in groups.items()
    )


def _iteration_samples(curves: dict[str, list], iterations: list[int]) -> dict[str, Any]:
    """Per-iteration, per-level values behind the merged curves.

    Returns ``{"iteration_ids": [...], "levels": [...], "samples": {curve_key:
    {iteration: [value_per_level]}}}``, where each value is one execution's
    replica-merged observation and ``None`` marks a level an iteration did not
    capture (a sweep that stopped early). This is the raw material for the
    run-to-run variability report; the merged curves carry only the mean.
    """
    concurrencies = curves.get("intended_concurrency", [])
    groups = _group_executions(concurrencies, iterations)
    iteration_ids = sorted(set(iterations))

    levels = [
        max(conc * len(indices) for indices in executions.values())
        for conc, executions in groups.items()
    ]

    samples: dict[str, dict[str, list]] = {}
    for key, values in curves.items():
        if not values:
            continue
        per_iteration: dict[str, list] = {}
        for iteration in iteration_ids:
            row: list[float | None] = []
            for conc, executions in groups.items():
                indices = executions.get(iteration)
                vals = (
                    [values[i] for i in indices if i < len(values) and values[i] is not None]
                    if indices
                    else []
                )
                if not vals:
                    row.append(None)
                elif key == "intended_concurrency":
                    row.append(conc * len(indices))
                else:
                    row.append(_merge_execution_values(key, vals))
            per_iteration[str(iteration)] = row
        samples[key] = per_iteration

    return {"iteration_ids": iteration_ids, "levels": levels, "samples": samples}


def _merge_replica_performance_curves(
    curves: dict[str, list],
    error_breakdown: list[dict[str, int]] | None = None,
    request_scatter: list[dict[str, Any]] | None = None,
    iterations: list[int] | None = None,
) -> tuple[dict[str, list], list[dict[str, int]] | None, list[dict[str, Any]] | None]:
    """Merge duplicate intended_concurrency entries from replicas in performance_curves.

    Concurrency is multiplied by replica count. Throughput/count metrics are summed;
    max metrics keep the highest replica observation; latency percentile metrics are
    averaged — the raw observations are not stored, so merged latency percentiles are
    averages of per-replica percentiles, not percentiles of combined observations.
    Per-update rate percentile metrics (``_RATE_PERCENTILE_CURVE_PREFIXES``) are
    summed like the throughput metrics, staying on the cumulated scale; the
    approximation and its limits are documented there.
    error_breakdown dicts at the same concurrency are merged (counts summed).
    request_scatter lists at the same concurrency are concatenated.

    ``iterations`` gives each curve point's repeated-sweep iteration (see
    ``read_iteration_id``). When a level was captured more than once, its
    replicas are merged *within* each iteration by the rules above and the
    per-iteration results are then averaged, so every curve keeps exactly one
    point per level carrying the mean across iterations. Iterations are never
    merged as replicas — that would sum throughput once per repetition and
    multiply the reported concurrency by the iteration count. The level's
    concurrency is the widest execution observed, so an iteration that lost a
    replica cannot report a fractional concurrency.
    """
    concurrencies = curves.get("intended_concurrency", [])
    if not concurrencies:
        return curves, error_breakdown, request_scatter

    from collections import Counter

    counts = Counter(concurrencies)
    distinct_iterations = len(set(iterations)) if iterations else 1
    if all(c == 1 for c in counts.values()) and distinct_iterations <= 1:
        return curves, error_breakdown, request_scatter

    # concurrency -> one index group per iteration (the replicas of one execution)
    groups = _group_executions(concurrencies, iterations)

    merged_curves: dict[str, list] = {}
    for key, values in curves.items():
        if not values:
            merged_curves[key] = []
            continue

        merged_list = []
        for conc, executions in groups.items():
            # Stage 1: collapse the replicas of each execution
            per_execution = []
            for indices in executions.values():
                vals = [values[i] for i in indices if i < len(values) and values[i] is not None]
                if not vals:
                    continue
                if key == "intended_concurrency":
                    per_execution.append(conc * len(indices))
                else:
                    per_execution.append(_merge_execution_values(key, vals))
            if not per_execution:
                merged_list.append(None)
                continue
            # Stage 2: mean across the iterations of the level
            if key == "intended_concurrency":
                merged_list.append(max(per_execution))
            else:
                merged_list.append(sum(per_execution) / len(per_execution))
        merged_curves[key] = merged_list

    merged_breakdown = None
    if error_breakdown is not None:
        merged_breakdown = []
        for _conc, executions in groups.items():
            merged_point: dict[str, int] = {}
            for indices in executions.values():
                for i in indices:
                    if i < len(error_breakdown):
                        for msg, count in error_breakdown[i].items():
                            merged_point[msg] = merged_point.get(msg, 0) + count
            merged_breakdown.append(merged_point)

    merged_scatter = None
    if request_scatter is not None:
        merged_scatter = []
        for conc, executions in groups.items():
            # The level's concurrency, not the number of samples behind it:
            # the scatter concatenates every iteration's requests.
            replica_count = max(len(indices) for indices in executions.values())
            indices = [i for execution in executions.values() for i in execution]
            combined_times: list[float] = []
            combined_latencies: list[float] = []
            combined_output_tokens: list[Any] = []
            combined_prompt_tokens: list[Any] = []
            combined_error_times: list[float] = []
            combined_error_latencies: list[float] = []
            for i in indices:
                if i < len(request_scatter):
                    point = request_scatter[i]
                    combined_times.extend(point.get("start_times", []))
                    combined_latencies.extend(point.get("latencies", []))
                    combined_output_tokens.extend(point.get("output_tokens") or [])
                    combined_prompt_tokens.extend(point.get("prompt_tokens") or [])
                    combined_error_times.extend(point.get("error_start_times", []))
                    combined_error_latencies.extend(point.get("error_latencies", []))
            merged_point = {
                "concurrency": conc * replica_count,
                "start_times": combined_times,
                "latencies": combined_latencies,
                "error_start_times": combined_error_times,
                "error_latencies": combined_error_latencies,
            }
            # keep token counts only when they stay aligned with the request times
            if len(combined_output_tokens) == len(combined_times) and len(
                combined_prompt_tokens
            ) == len(combined_times):
                merged_point["output_tokens"] = combined_output_tokens
                merged_point["prompt_tokens"] = combined_prompt_tokens
            merged_scatter.append(merged_point)

    return merged_curves, merged_breakdown, merged_scatter


def compute_dashboard_kpis(model: UnifiedRunModel, *, prefix: str) -> list[KpiRecord]:
    """Generate curve KPIs for dashboard metrics."""
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    output: list[KpiRecord] = []

    for record in model.unified_result_records:
        curves = record.metrics.get("performance_curves", {})
        rates = record.metrics.get("request_rate", [])
        if not record.run_identity.get("guidellm") or not rates:
            continue

        # Base labels for this run including operational data
        labels = {**record.distinguishing_labels}
        metadata_labels = {
            "guidellm_version": str(record.metrics.get("guidellm_version", "")),
            "prompt_toks": str(record.metrics.get("prompt_toks", "")),
            "output_toks": str(record.metrics.get("output_toks", "")),
            "turns": str(record.metrics.get("turns", "")),
            "prefix_tokens": str(record.metrics.get("prefix_tokens", "")),
            "prefix_count": str(record.metrics.get("prefix_count", "")),
            "request_type": str(record.metrics.get("request_type", "")),
            # Operational properties now in labels to avoid hierarchical metadata overwrite
            "guidellm_start_time_ms": str(record.metrics.get("guidellm_start_time_ms", "")),
            "guidellm_end_time_ms": str(record.metrics.get("guidellm_end_time_ms", "")),
            "runtime_args": str(
                record.distinguishing_labels.get("runtime_args", "")
            ),  # From test labels
            "env_vars": str(record.distinguishing_labels.get("env_vars", "")),
            "mlflow_run_id": str(record.metrics.get("mlflow_run_id", "")),
            "mlflow_experiment_id": str(record.metrics.get("mlflow_experiment_id", "")),
        }
        metadata_labels.update(dashboard_metadata_labels(record.metrics))

        # Simple metadata for hierarchical compatibility
        metadata_dict = {
            "run_path": record.test_base_path,
        }

        # Derive x-scale once from intended_concurrency for all curves
        intended_concurrency_values = curves.get("intended_concurrency", [])
        x_scale = (
            _compute_x_scale(intended_concurrency_values) if intended_concurrency_values else None
        )

        # Create curve KPI for each metric
        for suffix, curve_key, _, unit, higher_is_better in DASHBOARD_METRICS:
            curve_values = curves.get(curve_key, [])
            if not curve_values or all(v is None for v in curve_values):
                continue

            # Create [intended_concurrency, metric_value] pairs using intended concurrency from strategy
            curve_data = []

            # Track data quality for warnings
            total_values = len([v for v in curve_values if v is not None])
            skipped_count = 0

            for i, value in enumerate(curve_values):
                if value is None:
                    continue

                if (
                    i < len(intended_concurrency_values)
                    and intended_concurrency_values[i] is not None
                ):
                    x_value = float(intended_concurrency_values[i])
                    curve_data.append([x_value, float(value)])
                else:
                    skipped_count += 1

            # Log warnings for data quality issues
            if not intended_concurrency_values:
                logger.warning(
                    f"Curve KPI '{suffix}' for {record.test_base_path}: no intended_concurrency values found, skipping all {total_values} data points"
                )
            elif skipped_count > 0:
                logger.warning(
                    f"Curve KPI '{suffix}' for {record.test_base_path}: skipped {skipped_count}/{total_values} data points due to missing intended_concurrency values"
                )

            if not curve_data:
                continue

            curve_data = _aggregate_replica_curve(curve_data, curve_key, x_scale)

            kpi_labels = dict(labels)
            kpi_labels.update(metadata_labels)

            # Create curve KPI record
            kpi_record = KpiRecord(
                schema_version="1",
                kpi_id=f"{prefix}_{suffix}",
                values=curve_data,  # [[x, y], [x, y], ...] format
                x_unit="rps",
                y_unit=unit,
                x_help="Request rate (concurrency)",
                y_help=f"Dashboard metric: {suffix}",
                run_id=record.test_base_path,
                timestamp=timestamp,
                labels=kpi_labels,
                metadata=metadata_dict,
                is_curve=True,
                higher_is_better=higher_is_better if higher_is_better is not None else True,
            )
            output.append(kpi_record)

        per_turn_data = record.metrics.get("per_turn_curves", {})
        if per_turn_data:
            for turn_idx, turn_curves in sorted(per_turn_data.items(), key=lambda x: int(x[0])):
                turn_labels = {**labels}
                turn_labels.update(metadata_labels)
                turn_labels["turn"] = str(turn_idx)

                turn_metadata = {
                    "run_path": record.test_base_path,
                }
                turn_run_id = f"{record.test_base_path}__turn_{turn_idx}"
                turn_ic = turn_curves.get("intended_concurrency", [])

                for suffix, curve_key, _, unit, higher_is_better in DASHBOARD_METRICS:
                    vals = turn_curves.get(curve_key, [])
                    if not vals or all(v is None for v in vals):
                        continue

                    curve_data = []
                    for i, value in enumerate(vals):
                        if value is None:
                            continue
                        if i < len(turn_ic) and turn_ic[i] is not None:
                            curve_data.append([float(turn_ic[i]), float(value)])

                    if not curve_data:
                        continue

                    output.append(
                        KpiRecord(
                            schema_version="1",
                            kpi_id=f"{prefix}_{suffix}",
                            values=curve_data,
                            x_unit="rps",
                            y_unit=unit,
                            x_help="Request rate (concurrency)",
                            y_help=f"Dashboard metric: {suffix}",
                            run_id=turn_run_id,
                            timestamp=timestamp,
                            labels=turn_labels,
                            metadata=turn_metadata,
                            is_curve=True,
                            higher_is_better=(
                                higher_is_better if higher_is_better is not None else True
                            ),
                        )
                    )

    return output


def dashboard_kpi_catalog(*, prefix: str) -> list[KpiCatalogEntry]:
    """Return catalog entries for the shared dashboard KPI set using dataclasses."""
    catalog_entries = []
    for suffix, _, _, unit, higher_is_better in DASHBOARD_METRICS:
        catalog_entry = KpiCatalogEntry(
            kpi_id=f"{prefix}_{suffix}",
            name=f"{prefix}_{suffix}",
            y_unit=unit,  # For curve KPIs, use y_unit
            x_unit="rps",  # Concurrency/request rate
            higher_is_better=higher_is_better if higher_is_better is not None else True,
            is_curve=True,  # Now curve KPIs
            help=f"Dashboard curve metric: {suffix}",
            x_help="Request rate (concurrency)",
            y_help=f"Performance metric: {suffix}",
        )
        catalog_entries.append(catalog_entry)
    return catalog_entries


class DashboardCsvExporter:
    """Generic dashboard CSV export with customizable field mapping."""

    def export_dashboard_csv(
        self,
        model: UnifiedRunModel,
        output_path: Path,
        *,
        prefix: str,
        fieldnames: list[str],
        metadata_row_mapper: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> str:
        """
        Generic dashboard CSV export implementation.

        Args:
            model: UnifiedRunModel for generating dashboard KPIs independently
            output_path: Path where to write the CSV file
            prefix: Prefix for KPI generation (e.g., "guidellm", "rhaiis", "llmd")
            fieldnames: List of CSV column names for this schema
            metadata_row_mapper: Function to map KPI labels to CSV row metadata

        Returns:
            Path to the generated CSV file
        """
        # Generate dashboard KPIs independently from model
        dashboard_kpis = compute_dashboard_kpis(model, prefix=prefix)

        return write_dashboard_csv(
            dashboard_kpis,
            output_path,
            prefix=prefix,
            fieldnames=fieldnames,
            metadata_row=metadata_row_mapper,
        )


def write_dashboard_csv(
    kpi_records: list[KpiRecord],
    output_path: Path,
    *,
    prefix: str,
    fieldnames: list[str],
    metadata_row: Callable[[dict[str, Any]], dict[str, Any]],
) -> str:
    """Extract dashboard metrics from curve KPIs and export to CSV."""
    validate_dashboard_fieldnames(fieldnames)

    # Group KPIs by run_id to process runs together
    runs_by_id: dict[str, list[dict[str, Any]]] = {}

    for kpi in kpi_records:
        # Handle both KpiRecord objects and dictionaries
        if hasattr(kpi, "to_dict"):
            kpi_dict = kpi.to_dict()
        elif isinstance(kpi, dict):
            kpi_dict = kpi
        else:
            # Skip invalid entries (might be tuple or other unexpected types)
            continue

        run_id = kpi_dict.get("run_id", "")
        runs_by_id.setdefault(run_id, []).append(kpi_dict)

    rows: list[dict[str, Any]] = []

    for _run_id, run_kpis in runs_by_id.items():
        # Find curve KPIs for this run
        curve_kpis = {
            kpi["kpi_id"]: kpi
            for kpi in run_kpis
            if kpi.get("is_curve", False) and kpi.get("values")
        }

        if not curve_kpis:
            continue  # Skip runs without curve data

        # Get representative labels from any KPI in this run
        representative_kpi = run_kpis[0]
        labels = representative_kpi.get("labels", {})
        metadata = representative_kpi.get("metadata", {})

        # Merge metadata into labels for backward compatibility with metadata_row functions
        combined_labels = {**labels, **metadata}

        # Map KPI IDs to dashboard columns
        kpi_to_column = {
            f"{prefix}_{suffix}": column for suffix, _, column, _, _ in DASHBOARD_METRICS
        }

        # Extract rate points from primary curve KPI to determine concurrency levels
        primary_kpi = next(iter(curve_kpis.values()))
        values = primary_kpi.get("values", [])  # [[x, y], [x, y], ...]

        # Create one row per concurrency level
        for concurrency, _ in values:
            row: dict[str, Any] = dict.fromkeys(fieldnames, "")
            row.update(metadata_row({**combined_labels, "intended_concurrency": concurrency}))

            # Set intended concurrency from the x-value (concurrency level)
            if "intended concurrency" in fieldnames:
                row["intended concurrency"] = int(concurrency)

            # Fill in data from each curve KPI
            for kpi_id, kpi in curve_kpis.items():
                column = kpi_to_column.get(kpi_id)
                if column and column in fieldnames:
                    # Find the value for this concurrency level
                    for conc, value in kpi["values"]:
                        if conc == concurrency:
                            row[column] = float(value)
                            break

            # Convert seconds to milliseconds for timing metrics
            for column in SECONDS_TO_MS_COLUMNS:
                if column in row and row[column] not in ("", None):
                    try:
                        row[column] = float(row[column]) * 1000
                    except (ValueError, TypeError):
                        pass

            rows.append(row)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    logger.info("Exported %d dashboard CSV rows to %s", len(rows), output_path)
    return str(output_path)
