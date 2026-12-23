"""Configuration for KPI regression analysis."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from importlib import import_module
from typing import Any

from .detectors import DETECTORS, get_detector
from .report_dataclasses import Algorithm


@dataclass
class AnalysisConfig:
    """Configuration for KPI regression analysis.

    comparison_labels: Label keys that define what we compare against.
        Records must differ on at least one comparison key to be relevant baselines.
        E.g. ["version"] means we test the current version against other versions.
    ignored_labels: Label keys excluded when matching current to baseline records.
        E.g. ["os"] means we match across operating systems.
    sorting_labels: Label keys used to order entries in the output report.
    max_relative_regression: Fraction threshold for flagging regression (0.1 = 10%).
    min_baseline_points: Minimum number of baseline data points required to run a test.
    regression_config["kpis"]: Optional allowlist mapping KPI IDs to threshold overrides.
        max_absolute_regression uses native units instead of a relative threshold.
    regression_config["max_baseline_points"]: Limit to the newest distinct versions per KPI.
    directional: Set per algorithm to flag only unfavorable changes according to
        higher_is_better. The default checks both directions.
    two_sided_kpis: KPI IDs that still check both directions in directional mode.
    SCALAR_RELATIVE_CHANGE.detector: mean, median, geometric_mean, or otava.
    SCALAR_RELATIVE_CHANGE.use_median: Selects median when detector is omitted.
    """

    comparison_labels: list[str] = field(default_factory=list)
    ignored_labels: list[str] = field(default_factory=list)
    sorting_labels: list[str] = field(default_factory=list)
    regression_config: dict[str, Any] = field(default_factory=dict)

    @property
    def uses_otava(self) -> bool:
        return (
            self.regression_config.get(Algorithm.SCALAR_RELATIVE_CHANGE, {}).get("detector")
            == "otava"
        )


def _load_analysis_config(plugin_module: str) -> AnalysisConfig:
    """Load analysis config from plugin module.

    Plugins must expose an `analysis_config` dict or `get_analysis_config()` callable.
    Raises ValueError if config is not available.
    """
    try:
        mod = import_module(plugin_module)
    except ImportError as exc:
        raise ValueError(
            f"Failed to import plugin module '{plugin_module}': {exc}. "
            f"Check that the plugin module exists and is importable."
        ) from exc

    if hasattr(mod, "get_analysis_config"):
        try:
            raw = mod.get_analysis_config()
        except Exception as exc:
            raise ValueError(
                f"Plugin module '{plugin_module}' has get_analysis_config() but calling it failed: {exc}"
            ) from exc
    elif hasattr(mod, "analysis_config"):
        raw = mod.analysis_config
    else:
        raise ValueError(
            f"Plugin module '{plugin_module}' is missing required analysis configuration. "
            f"Plugin must provide either 'analysis_config' attribute or 'get_analysis_config()' function."
        )

    if isinstance(raw, AnalysisConfig):
        config = raw
    elif isinstance(raw, dict):
        try:
            config = AnalysisConfig(
                **{k: v for k, v in raw.items() if k in AnalysisConfig.__dataclass_fields__}
            )
        except Exception as exc:
            raise ValueError(
                f"Plugin module '{plugin_module}' analysis config has invalid format: {exc}. "
                f"Config must be a dict with valid AnalysisConfig fields or an AnalysisConfig instance."
            ) from exc
    else:
        raise ValueError(
            f"Plugin module '{plugin_module}' analysis config has unsupported type '{type(raw).__name__}'. "
            f"Must be a dict or AnalysisConfig instance."
        )

    # Validate the configuration fields
    _validate_analysis_config(config, plugin_module)
    if config.uses_otava:
        get_detector("otava")
    if "higher_is_better" not in config.ignored_labels:
        config = replace(config, ignored_labels=[*config.ignored_labels, "higher_is_better"])
    return config


def _validate_analysis_config(config: AnalysisConfig, plugin_module: str) -> None:
    """Validate AnalysisConfig fields and raise ValueError for invalid values."""
    # Validate list fields contain only strings
    for field_name in ["comparison_labels", "ignored_labels", "sorting_labels"]:
        field_value = getattr(config, field_name)
        if not isinstance(field_value, list):
            raise ValueError(
                f"Plugin module '{plugin_module}' analysis config field '{field_name}' must be a list, "
                f"got {type(field_value).__name__}: {field_value}"
            )
        for i, item in enumerate(field_value):
            if not isinstance(item, str):
                raise ValueError(
                    f"Plugin module '{plugin_module}' analysis config field '{field_name}' "
                    f"must contain only strings, got {type(item).__name__} at index {i}: {item}"
                )

    if not isinstance(config.regression_config, dict):
        raise ValueError(
            f"Plugin module '{plugin_module}' analysis config field 'regression_config' "
            f"must be a dict, got {type(config.regression_config).__name__}"
        )

    scalar_settings = config.regression_config.get(Algorithm.SCALAR_RELATIVE_CHANGE, {})
    if not isinstance(scalar_settings, dict):
        raise ValueError(
            f"Plugin module '{plugin_module}' scalar regression settings must be a dict"
        )
    if "detector" in scalar_settings:
        detector = scalar_settings["detector"]
        if not isinstance(detector, str) or detector not in DETECTORS:
            raise ValueError(
                f"Unknown scalar detector {detector!r}. Choose from {', '.join(DETECTORS)}."
            )
