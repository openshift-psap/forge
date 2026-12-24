"""DCH Forge — test phase.

Mirrors projects/skeleton/orchestration/test_skeleton.py: a real workload
instead of the `skeleton_take_time()` fake sleep.

It delegates to two toolboxes:
  * toolbox/loadgen  — expands the matrix (dch_perf.matrix.MatrixSpec),
                       runs the campaign (dch_perf.campaign.Campaign +
                       PodExecutor/LocalExecutor), sampling flight-service
                       cgroup at 1 s (throttling detection §6.4).
  * toolbox/analyze  — pairs DCH vs direct runs (overhead.py logic),
                       builds Caliper KPIs, plots and HTML report.

Caliper seeding (timing + completion) mirrors skeleton's
create_seed_data_with_completion() so the postprocess plugin sees
uniform metadata even though the numbers are real.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import sys
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

try:
    from projects.caliper.engine.kpi.dataclasses import CompletionData, TimingData  # type: ignore
    from projects.core.library import config as forge_config  # type: ignore
    from projects.core.library import env as forge_env  # type: ignore
    from projects.core.library.postprocess import create_test_metadata  # type: ignore

    HAS_FORGE = True
except Exception:
    HAS_FORGE = False
    forge_config = None  # type: ignore
    forge_env = None  # type: ignore

ROOT = pathlib.Path(__file__).resolve().parents[4]
ORCH = pathlib.Path(__file__).parent


def _iso_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Caliper seeding (mirrors skeleton.create_seed_data_with_completion)
# ---------------------------------------------------------------------------


def _caliper_seed_real(
    test_start: str,
    test_end: str,
    bench_start: str,
    bench_end: str,
    success: bool,
    message: str,
    kpi_dir: pathlib.Path,
) -> None:
    if not HAS_FORGE:
        logger.info("Forge not installed — skipping Caliper seeding; raw kpis in %s", kpi_dir)
        return
    timing = TimingData()
    timing.set_phase("test", test_start, test_end)
    timing.set_phase("benchmark", bench_start, bench_end)
    completion = CompletionData(success=success, message=message)
    # write one scenario per cell/arm — Caliper plugin reads these as inputs
    demo = forge_env.ARTIFACT_DIR  # type: ignore[union-attr]
    # create_test_metadata helper needs one dir per scenario; seed with real labels
    # The real KPIs are injected by toolbox/analyze; we just ensure timing metadata.
    with forge_env.NextArtifactDir("dch_perf_seed_for_caliper"):  # type: ignore[union-attr]
        d = forge_env.ARTIFACT_DIR  # type: ignore[union-attr]
        labels = {"test": "dch-perf", "deep_testing": str(False)}
        # d may be context-managed artifact dir; create dummy scenario
        scenario_dir = d / "seed"
        scenario_dir.mkdir(parents=True, exist_ok=True)
        create_test_metadata(
            scenario_dir, labels, timing=timing, completion=completion, dump_config=False
        )  # type: ignore[arg-type]
        (scenario_dir / "metrics.json").write_text(json.dumps({"seed": True}), encoding="utf-8")
        logger.info("Seeded Caliper metadata under %s", d)


def resolve_hardware_request(hardware_spec: dict) -> dict:
    """Fournos hardware resolver — called by ci.py resolve-fournos-config.

    Maps dch_perf sizings to node sizes (§6.2):
      worker-1 services   cx4-16x32 (16 vCPU / 32 Gi)
      worker-2 backends   cx4-16x32
      worker-3 loadgen     cx4-8x16  (8 / 16 — harness needs real cores)
    """
    logger.info("Hardware resolution: applying DCH §6.2 node sizing")
    # Fournos spec.hardware is vendor-specific; we fill a generic shape:
    #  { "instance_type": "cx4-16x32", "count": 3, "disk_gb": 100 }
    # Real resolver should check the cloud (AWS/Robusta); this stub documents intent.
    hardware_spec.setdefault("nodes", {})
    hardware_spec["nodes"]["services"] = {"instance_type": "cx4-16x32", "count": 1}
    hardware_spec["nodes"]["backend"] = {"instance_type": "cx4-16x32", "count": 1}
    hardware_spec["nodes"]["loadgen"] = {"instance_type": "cx4-8x16", "count": 1}
    hardware_spec["notes"] = "DCH headroom needs cx4-16x32 to expose 1-CPU quota ceiling (§6.4)"
    return hardware_spec


def _load_effective_config() -> dict:
    # Env override from CLI --config (highest priority)
    if env_path := os.environ.get("DCH_FORGE_SETTINGS"):
        p = pathlib.Path(env_path)
        if p.exists():
            try:
                import yaml

                data = yaml.safe_load(p.read_text()) or {}
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                logger.warning("failed to load DCH_FORGE_SETTINGS %s: %s", p, exc)
    if HAS_FORGE and forge_config:
        try:
            return forge_config.project.get_config("dch_perf", print=False) or {}  # type: ignore[union-attr]
        except Exception:
            pass
    # standalone: try local settings file
    for p in [ORCH / "config.yaml", ROOT / "forge-artifacts" / "config.yaml"]:
        if p.exists():
            try:
                import yaml

                return yaml.safe_load(p.read_text()) or {}
            except Exception:
                pass
    return {}


# ---------------------------------------------------------------------------
# Main test entrypoints
# ---------------------------------------------------------------------------


def _do_test() -> int:
    test_start = _iso_now()
    cfg = _load_effective_config()
    logger.info("=== DCH Forge Test Phase ===")
    if HAS_FORGE:
        logger.info(
            "RHOAI catalog: %s",
            forge_config.project.get_config("platform.rhoai.custom_catalog.image", print=False),
        )  # type: ignore[union-attr]

    # 1. run the campaign via toolbox/loadgen
    bench_start = _iso_now()
    summary: dict | None = None
    success = True
    msg = "Test completed"
    try:
        from forge.projects.dch_perf.toolbox.loadgen.main import run as loadgen

        logger.info("Running loadgen toolbox (dch-perf Campaign)…")
        result = loadgen(cfg)
        if result is None:
            logger.error("loadgen returned None — campaign failed")
            return 1
        if getattr(result, "success", None) is False:
            logger.warning("loadgen reported success=False")
            success = False
            msg = getattr(result, "message", "loadgen failed")
        summary = getattr(result, "summary", None) or getattr(result, "kpis", None)
        bench_end = _iso_now()
    except ImportError as exc:
        logger.error(f"loadgen toolbox unavailable: {exc}")
        bench_end = _iso_now()
        return 1
    except Exception:
        logger.exception("loadgen failed")
        bench_end = _iso_now()
        success = False
        msg = "loadgen exception"
        # still try to analyze what exists
    else:
        bench_end = bench_end  # noqa

    # 2. analyze — even on partial failure, produce KPIs from whatever runs landed
    try:
        from forge.projects.dch_perf.toolbox.analyze.main import run as analyze

        logger.info("Running analyze toolbox …")
        analyze(cfg)
    except Exception:
        logger.exception("analyze toolbox failed — raw runs remain under artifacts/runs")

    test_end = _iso_now()
    # 3. Caliper seed so postprocess sees timing/completion (mirror skeleton)
    _caliper_seed_real(
        test_start,
        test_end,
        bench_start,
        bench_end,
        success,
        msg,
        pathlib.Path(cfg.get("collection", {}).get("artifact_dir", "forge-artifacts")),
    )

    # 4. human-readable summary
    if summary:
        logger.info("Campaign summary: %s", json.dumps(summary, indent=2)[:2000])

    return 0 if success else 1


def test() -> int:
    if HAS_FORGE:
        from projects.core.library.postprocess import run_and_postprocess  # type: ignore

        return run_and_postprocess(_do_test)  # handles postprocess phases automatically
    return _do_test()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    sys.exit(test())
