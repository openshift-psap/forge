"""Evaluate matched KPI records and apply project regression thresholds."""

from __future__ import annotations

from math import isfinite
from typing import Any

from .analysis_config import AnalysisConfig
from .baseline_history import KpiSample, observation_time
from .dataclasses import HierarchicalKpi, HierarchicalTestEntry
from .detectors import Observation, UnsupportedObservations, get_detector
from .report_dataclasses import Algorithm, CurrentValueInfo, RegressionTestResult, Verdict


def evaluate_kpi(
    current: HierarchicalKpi,
    current_test: HierarchicalTestEntry,
    baselines: list[KpiSample],
    config: AnalysisConfig,
) -> RegressionTestResult:
    """Evaluate one KPI and retain the observations needed by its report."""
    kpi_id = current.kpi_id
    run_id = current_test.run_id
    raw_labels = current_test.labels
    is_curve = current.is_curve
    value = current.values if is_curve else current.value
    higher_is_better = current.higher_is_better

    ignored_labels = set(config.ignored_labels) | {"higher_is_better"}

    comparison = set(config.comparison_labels)
    distinct_keys = {
        k: v for k, v in raw_labels.items() if k not in comparison and k not in ignored_labels
    }
    labels = {
        "comparison_keys": {k: raw_labels[k] for k in config.comparison_labels if k in raw_labels},
        "distinct_keys": distinct_keys,
        "ignore_keys": {k: raw_labels[k] for k in raw_labels if k in ignored_labels},
    }

    current_comparison_keys = labels["comparison_keys"]

    uses_otava = config.uses_otava and not is_curve
    limit = config.regression_config.get("max_baseline_points")
    if uses_otava:
        baselines = sorted(
            baselines, key=lambda entry: observation_time(entry[1].metadata.timestamp)
        )
        if limit:
            baselines = baselines[-limit:]
    elif limit:
        baselines = sorted(baselines, key=lambda entry: entry[1].metadata.timestamp, reverse=True)[
            :limit
        ]

    baseline_values = [
        {
            "comparison_keys": {
                k: baseline_test.labels[k]
                for k in config.comparison_labels
                if k in baseline_test.labels
            },
            "value": baseline_kpi.values if is_curve else baseline_kpi.value,
            **({"timestamp": baseline_test.metadata.timestamp} if uses_otava else {}),
        }
        for baseline_kpi, baseline_test in baselines
    ]

    result = RegressionTestResult(
        kpi_id=kpi_id,
        verdict=Verdict.SKIPPED,  # Temporary, will be overridden
        labels=labels,
        run_id=run_id,
        is_curve=is_curve,
        higher_is_better=higher_is_better,
        current_value=CurrentValueInfo(
            comparison_keys=current_comparison_keys,
            values=value if is_curve else None,
            value=None if is_curve else value,
        ),
        baseline_values=baseline_values,
        baseline_count=len(baseline_values),
        unit=current.unit,
        help=current.help,
        x_unit=current.x_unit,
        x_help=current.x_help,
        y_unit=current.y_unit,
        y_help=current.y_help,
    )

    if is_curve:
        return _evaluate_curve_area(result, value, baseline_values, config.regression_config)
    return _evaluate_scalar(
        result, value, current_test.metadata.timestamp, config.regression_config
    )


def _score_change(
    result: RegressionTestResult, current: float, baseline: float, settings: dict, details: dict
) -> RegressionTestResult:
    """Use two-sided checks by default, with opt-in directional scoring."""
    delta = current - baseline
    direction = "decrease" if delta < 0 else "increase"
    directional = settings.get("directional", False)
    two_sided = not directional or result.kpi_id in settings.get("two_sided_kpis", [])
    deterioration = abs(delta) if two_sided else (-delta if result.higher_is_better else delta)
    relative = delta / abs(baseline) if baseline else 0.0

    if "max_absolute_regression" in settings:
        threshold = abs(settings["max_absolute_regression"])
        regression = deterioration > threshold
        reason = f"{direction} of {deterioration:g} exceeds absolute threshold {threshold:g}"
        limits = {"max_absolute_regression": threshold}
    else:
        threshold = abs(settings.get("max_relative_regression", 0.1))
        limits = {"max_relative_regression": threshold}
        # Legacy two-sided checks ignore changes from a zero baseline.
        if not baseline:
            regression = directional and deterioration > 0
            reason = f"{direction} from zero baseline to {current:g}"
        else:
            # Ignore floating-point noise at the directional threshold.
            epsilon = 1e-12 if directional else 0.0
            regression = deterioration / abs(baseline) - threshold > epsilon
            reason = (
                f"relative {direction} of {abs(relative):.1%} exceeds threshold {threshold:.0%}"
            )

    result.verdict = Verdict.REGRESSION if regression else Verdict.PASS
    result.reason = reason if regression else None
    result.details = {
        **details,
        "absolute_change": delta,
        "relative_change": None if directional and not baseline and delta else round(relative, 6),
        "config": limits,
    }
    return result


def _evaluate_scalar(
    result: RegressionTestResult,
    current_value: float | int,
    current_timestamp: str,
    regression_config: dict,
) -> RegressionTestResult:
    scalar_settings = regression_config.get(Algorithm.SCALAR_RELATIVE_CHANGE, {})
    min_points = scalar_settings.get("min_baseline_points", 1)
    settings = {**scalar_settings, **regression_config.get("kpis", {}).get(result.kpi_id, {})}
    detector_name = scalar_settings.get("detector")
    if detector_name is None:
        detector_name = "median" if settings.get("use_median", False) else "mean"

    if not isinstance(current_value, (int, float)):
        result.reason = "non-scalar current value"
        return result

    history = [
        Observation(entry["value"], observation_time(entry.get("timestamp")))
        for entry in result.baseline_values
        if isinstance(entry["value"], (int, float))
    ]
    current = Observation(current_value, observation_time(current_timestamp))
    if detector_name == "otava":
        min_points = max(min_points, 4)
        if current.timestamp is None or not isfinite(current_value):
            result.reason = "Otava requires a timezone-aware current timestamp and finite value"
            return result
        history = [
            point for point in history if point.timestamp is not None and isfinite(point.value)
        ]

    if len(history) < min_points:
        result.verdict = Verdict.NO_BASELINE
        result.reason = f"insufficient baselines ({len(history)} < {min_points})"
        return result

    detector = get_detector(detector_name)
    try:
        comparison = detector.compare(history, current)
    except UnsupportedObservations as exc:
        result.reason = str(exc)
        return result

    details = {"algorithm": detector.algorithm}
    if comparison is None:
        result.verdict = Verdict.PASS
        result.details = {**details, "change_point_detected": False}
        return result

    return _score_change(
        result,
        comparison.candidate,
        comparison.baseline,
        settings,
        {**details, **comparison.details},
    )


def _evaluate_curve_area(
    result: RegressionTestResult,
    current_value: list,
    baseline_values: list[dict[str, Any]],
    regression_config: dict[str, Any],
) -> RegressionTestResult:
    """Curve regression via AUC → scalar relative change.

    Converts each curve to a scalar Area Under Curve (trapezoidal rule),
    then applies the same relative change test as SCALAR_RELATIVE_CHANGE.
    baseline_values entries: {"comparison_keys": {...}, "value": [[x, y], ...]}
    """
    curve_config = regression_config.get(Algorithm.CURVE_AUC_CHANGE, {})
    min_baseline_points = curve_config.get("min_baseline_points", 1)
    settings = {**curve_config, **regression_config.get("kpis", {}).get(result.kpi_id, {})}

    # Filter for curve baselines that have coordinate pair data
    auc_baselines = [
        e for e in baseline_values if e and isinstance(e.get("value"), list) and e["value"]
    ]

    if len(auc_baselines) < min_baseline_points:
        result.verdict = Verdict.NO_BASELINE
        result.reason = (
            f"insufficient curve baselines ({len(auc_baselines)} < {min_baseline_points})"
        )
        return result

    current_auc = _curve_area(current_value)

    baseline_auc_entries = [
        {
            "value": round(_curve_area(e["value"]), 6),
            "comparison_keys": e["comparison_keys"],
        }
        for e in auc_baselines
    ]
    baseline_auc_values = [entry["value"] for entry in baseline_auc_entries]
    baseline_mean_auc = sum(baseline_auc_values) / len(baseline_auc_values)

    return _score_change(
        result,
        current_auc,
        baseline_mean_auc,
        settings,
        {
            "algorithm": Algorithm.CURVE_AUC_CHANGE,
            "current_auc": round(current_auc, 6),
            "baseline_mean_auc": round(baseline_mean_auc, 6),
            "baseline_aucs": baseline_auc_entries,
        },
    )


def _curve_area(curve: list) -> float:
    """Compute area under a curve using the trapezoidal rule.

    Accepts a list of [x, y] pairs or {"x": ..., "y": ...} dicts.
    Points are sorted by x before integration.
    """

    def _xy(point):
        if isinstance(point, dict):
            return float(point["x"]), float(point["y"])
        return float(point[0]), float(point[1])

    if len(curve) < 2:
        return 0.0

    points = sorted((_xy(p) for p in curve), key=lambda p: p[0])
    return sum(
        (points[i + 1][0] - points[i][0]) * (points[i][1] + points[i + 1][1]) / 2
        for i in range(len(points) - 1)
    )
