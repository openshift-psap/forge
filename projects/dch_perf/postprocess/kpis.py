"""KPI definitions — extracted from plugin.py (SRP)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

try:
    from projects.caliper.engine.kpi import (  # type: ignore
        Format,
        HigherBetter,
        KpiComputationStatus,
        KPIMetadata,
        KpiRecord,
        LowerBetter,
        build_catalog_from_functions,
        create_label_extractor,
        get_kpi_functions,
        is_curve_kpi,
    )
    from projects.caliper.engine.kpi.analyze import AnalysisConfig  # type: ignore

    HAS_CALIPER = True
except Exception:
    HAS_CALIPER = False

    def _noop_deco(*_a, **_kw):
        def _wrap(fn):
            return fn

        return _wrap

    HigherBetter = LowerBetter = Format = KPIMetadata = _noop_deco  # type: ignore

    class _EmptyLabelExtractor:
        def extract(self, record):
            return {}

    def create_label_extractor(x):
        return _EmptyLabelExtractor()

    def get_kpi_functions(m):
        return {}

    def is_curve_kpi(f):
        return False

    def build_catalog_from_functions(m):
        return []

    KpiRecord = KpiComputationStatus = object  # type: ignore
    AnalysisConfig = object  # type: ignore

if HAS_CALIPER:

    @HigherBetter()
    @Format("{:.2f}")
    @KPIMetadata(help="Throughput (transactions per second)", unit="tps")
    def kpi_dch_throughput_tps(unified_record) -> float:
        v = unified_record.metrics.get("throughput") or unified_record.metrics.get("tps")
        if v is None:
            raise ValueError("throughput/tps metric not found")
        return float(v)

    @LowerBetter()
    @Format("{:.2f}")
    @KPIMetadata(help="P95 latency (end-to-end)", unit="ms")
    def kpi_dch_latency_p95_ms(unified_record) -> float:
        v = (
            unified_record.metrics.get("latency_p95_ms")
            or unified_record.metrics.get("p95_ms")
            or unified_record.metrics.get("p95")
        )
        if v is None:
            raise ValueError("p95 metric not found")
        return float(v)

    @LowerBetter()
    @Format("{:.2%}")
    @KPIMetadata(help="Error rate (errors / requests)", unit="ratio")
    def kpi_dch_error_rate(unified_record) -> float:
        v = unified_record.metrics.get("error_rate")
        if v is None:
            raise ValueError("error_rate metric not found")
        return float(v)

    @LowerBetter()
    @Format("{:.1f}")
    @KPIMetadata(help="Overhead vs direct baseline (P95 regression, %)", unit="%")
    def kpi_dch_overhead_p95_pct(unified_record) -> float:
        v = unified_record.metrics.get("overhead_p95_pct") or unified_record.metrics.get(
            "p95_overhead_pct"
        )
        if v is None:
            raise ValueError("overhead_p95_pct metric not found")
        return float(v)

    LABEL_EXTRACTOR = create_label_extractor(
        {
            "backend": "distinguishing_labels.backend",
            "cell": "distinguishing_labels.cell",
            "arm": "distinguishing_labels.arm",
            "concurrency": "distinguishing_labels.concurrency",
            "sizing": "distinguishing_labels.sizing",
        }
    )

    def _extract_version(record) -> str:
        labels = getattr(record, "distinguishing_labels", {}) or {}
        for k in ("version", "date", "run_id"):
            if k in labels:
                return str(labels[k])
        tp = getattr(record, "test_base_path", "") or ""
        import re

        m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", tp)
        if m:
            return m.group(1)
        return datetime.now(UTC).strftime("%Y-%m-%d")
else:
    LABEL_EXTRACTOR = None  # type: ignore

    def _extract_version(record):  # type: ignore[no-redef]
        return datetime.now(UTC).strftime("%Y-%m-%d")


if HAS_CALIPER and AnalysisConfig is not object:  # type: ignore
    analysis_config = AnalysisConfig(  # type: ignore
        comparison_labels=["version"],
        ignored_labels=["higher_is_better"],
        regression_config={
            "SCALAR_RELATIVE_CHANGE": {"max_relative_regression": 0.1, "min_baseline_points": 1},
            "CURVE_AUC_CHANGE": {"max_relative_regression": 0.1, "min_baseline_points": 1},
        },
    )
else:
    analysis_config = None  # type: ignore
