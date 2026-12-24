"""Compute Caliper KPI records and enrich them with paired-run overhead."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forge.projects.dch_perf.postprocess import kpis as kpi_module
from forge.projects.dch_perf.postprocess.caliper_compat import (
    HAS_CALIPER,
    KpiComputationStatus,
    KpiRecord,
    UnifiedRunModel,
    get_kpi_functions,
    is_curve_kpi,
)

logger = logging.getLogger(__name__)

try:
    from dch_perf.analysis import pair_dataset  # type: ignore
    from dch_perf.analysis.dataset import Dataset, Quarantine  # type: ignore

    HAS_DCH = True
except Exception:
    HAS_DCH = False
    Dataset = None
    pair_dataset = None  # type: ignore

LABEL_EXTRACTOR = getattr(kpi_module, "LABEL_EXTRACTOR", None)


def _extract_version(record):
    return (
        kpi_module._extract_version(record)
        if hasattr(kpi_module, "_extract_version")
        else datetime.now(UTC).strftime("%Y-%m-%d")
    )


def compute_kpis(model: UnifiedRunModel) -> tuple[list[Any], Any]:
    if not HAS_CALIPER:
        return [], {"status": "failed", "message": "Caliper not available", "warnings": []}
    try:
        overhead_map: dict[tuple[str, str, int], float] = {}
        if HAS_DCH:
            try:
                base_dir = Path(getattr(model, "base_directory", "") or ".")
                for cand in [
                    base_dir / "runs",
                    base_dir,
                    Path("forge-artifacts/runs"),
                    Path("forge-artifacts"),
                ]:
                    if cand.exists():
                        try:
                            ds = Dataset.load(
                                str(cand), quarantine=Quarantine() if Quarantine else None
                            )  # type: ignore
                        except Exception as exc:
                            logger.debug("Dataset.load(%s) failed: %s", cand, exc)
                            continue
                        if ds and getattr(ds, "runs", []):
                            try:
                                pairing = pair_dataset(ds)  # type: ignore
                                for p in getattr(pairing, "pairs", []) or []:
                                    key = (
                                        getattr(p, "cell", ""),
                                        getattr(p, "arm", ""),
                                        int(getattr(p, "concurrency", 0)),
                                    )
                                    ov = getattr(p, "p95_overhead_pct", None)
                                    if ov is not None:
                                        overhead_map[key] = float(ov)
                            except Exception as exc:
                                logger.debug("pair overhead failed: %s", exc)
                            break
            except Exception as exc:
                logger.debug("overhead enrichment skipped: %s", exc)
        current_module = kpi_module
        kpi_functions = get_kpi_functions(current_module)  # type: ignore
        kpis: list[Any] = []
        timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for record in getattr(model, "unified_result_records", []) or []:
            cell = record.distinguishing_labels.get("cell", "")
            arm = record.distinguishing_labels.get("arm", "")
            try:
                conc = int(float(record.distinguishing_labels.get("concurrency", 0)))
            except Exception:
                conc = 0
            overhead = overhead_map.get((str(cell), str(arm), conc))
            if overhead is not None:
                record.metrics["overhead_p95_pct"] = overhead
                record.metrics["p95_overhead_pct"] = overhead
            labels: dict[str, Any] = {}
            if LABEL_EXTRACTOR is not None:
                try:
                    labels = LABEL_EXTRACTOR.extract(record)  # type: ignore
                except Exception:
                    labels = {}
            labels.update({str(k): str(v) for k, v in record.distinguishing_labels.items()})
            labels["version"] = _extract_version(record)
            for kpi_id, kpi_func in kpi_functions.items():
                try:
                    raw_value = kpi_func(record)
                except Exception as exc:
                    logger.debug("KPI %s did not produce a value: %s", kpi_id, exc)
                    continue
                if raw_value is None or (isinstance(raw_value, list) and not raw_value):
                    continue
                is_curve = is_curve_kpi(kpi_func)  # type: ignore
                kpi_kwargs: dict[str, Any] = {
                    "kpi_id": kpi_id,
                    "run_id": str(record.test_base_path),
                    "timestamp": timestamp,
                    "labels": labels,
                    "higher_is_better": getattr(kpi_func, "_kpi_higher_is_better", True),
                    "is_curve": is_curve,
                }
                if is_curve:
                    vals = [[float(x), float(y)] for x, y in raw_value] if raw_value else []
                    kpi_kwargs.update(
                        {
                            "values": vals,
                            "x_unit": getattr(kpi_func, "_kpi_x_unit", ""),
                            "x_help": getattr(kpi_func, "_kpi_x_help", ""),
                            "y_unit": getattr(kpi_func, "_kpi_y_unit", ""),
                            "y_help": getattr(kpi_func, "_kpi_y_help", ""),
                        }
                    )
                else:
                    kpi_kwargs.update(
                        {"value": raw_value, "unit": getattr(kpi_func, "_kpi_unit", "")}
                    )
                try:
                    rec = KpiRecord(**kpi_kwargs)  # type: ignore
                except Exception as exc:
                    logger.debug("KpiRecord(%s) failed: %s", kpi_id, exc)
                    continue
                kpis.append(rec)
        try:
            from forge.projects.dch_perf.toolbox.analyze.main import (
                _analyze_standalone,  # type: ignore
            )

            base_dir = Path(getattr(model, "base_directory", "") or ".")
            for cand in [base_dir / "runs", base_dir]:
                if cand.exists():
                    _analyze_standalone(cand, base_dir)
                    break
        except Exception as exc:
            logger.debug("analyze delegation skipped: %s", exc)
        status = KpiComputationStatus.success_status(
            len(kpis), len(getattr(model, "unified_result_records", []) or [])
        )  # type: ignore
        return kpis, status
    except Exception as exc:
        logger.exception("compute_kpis failed: %s", exc)
        return [], KpiComputationStatus.failure_status(str(exc))  # type: ignore
