"""Regression detectors for scalar observations from comparable benchmark runs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from math import isfinite
from statistics import geometric_mean, median
from typing import Any

from .report_dataclasses import Algorithm


@dataclass(frozen=True)
class Observation:
    value: float
    timestamp: datetime | None = None


@dataclass(frozen=True)
class Comparison:
    baseline: float
    candidate: float
    details: dict[str, Any] = field(default_factory=dict)


class UnsupportedObservations(ValueError):
    """The metric values fall outside a detector's domain."""


class RegressionDetector(ABC):
    """Estimate the values to score, or return no comparison if no shift was detected."""

    algorithm = Algorithm.SCALAR_RELATIVE_CHANGE

    @abstractmethod
    def compare(self, history: Sequence[Observation], current: Observation) -> Comparison | None:
        """Compare the current observation with historical observations."""


class MeanDetector(RegressionDetector):
    def compare(self, history: Sequence[Observation], current: Observation) -> Comparison:
        baseline = sum(point.value for point in history) / len(history)
        return Comparison(baseline, current.value, {"baseline_mean": round(baseline, 6)})


class MedianDetector(RegressionDetector):
    def compare(self, history: Sequence[Observation], current: Observation) -> Comparison:
        baseline = median(point.value for point in history)
        return Comparison(baseline, current.value, {"baseline_median": round(baseline, 6)})


class GeometricMeanDetector(RegressionDetector):
    def compare(self, history: Sequence[Observation], current: Observation) -> Comparison:
        values = [point.value for point in history]
        if any(value <= 0 or not isfinite(value) for value in [*values, current.value]):
            raise UnsupportedObservations("geometric mean requires positive finite values")
        baseline = geometric_mean(values)
        return Comparison(baseline, current.value, {"baseline_geometric_mean": round(baseline, 6)})


class OtavaDetector(RegressionDetector):
    algorithm = Algorithm.OTAVA_CHANGE_POINT

    def __init__(self) -> None:
        try:
            from otava.analysis import compute_change_points
        except ModuleNotFoundError as exc:
            if exc.name != "otava":
                raise
            raise ValueError(
                "Otava requires the optional dependency. Install forge[otava]."
            ) from exc

        self._compute_change_points = compute_change_points

    def compare(self, history: Sequence[Observation], current: Observation) -> Comparison | None:
        # Caliper supplies chronological observations ending at the run being analyzed.
        observations = [*history, current]
        change_points, _ = self._compute_change_points([point.value for point in observations])
        if not change_points:
            return None

        latest = max(change_points, key=lambda point: point.index)
        change_index = int(latest.index)
        baseline = float(latest.stats.mean_1)
        candidate = float(latest.stats.mean_2)
        timestamp = observations[change_index].timestamp
        return Comparison(
            baseline=baseline,
            candidate=candidate,
            details={
                "change_point_timestamp": timestamp.isoformat() if timestamp else None,
                "p_value": float(latest.stats.pvalue),
                "baseline_mean": baseline,
                "segment_mean": candidate,
                "segment_points": len(observations) - change_index,
            },
        )


DETECTORS: dict[str, type[RegressionDetector]] = {
    "mean": MeanDetector,
    "median": MedianDetector,
    "geometric_mean": GeometricMeanDetector,
    "otava": OtavaDetector,
}


@cache
def get_detector(name: str) -> RegressionDetector:
    return DETECTORS[name]()
