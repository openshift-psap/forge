"""Loadgen runner — single responsibility: execute Campaign (Rule 2,5,6)."""

from __future__ import annotations

import json
import logging
import os
import pathlib
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LoadgenResult:
    success: bool
    message: str
    artifact_dir: pathlib.Path
    run_count: int
    summary: dict[str, Any] | None = None


def run_campaign(
    matrix_config: dict[str, Any],
    settings_dict: dict[str, Any],
    artifact_dir: pathlib.Path,
    dry_run: bool = False,
) -> LoadgenResult:
    """Execute Forge campaign with explicit validation (Rule 5,6)."""
    from forge.projects.dch_perf.toolbox.loadgen.config import build_plan

    artifact_dir.mkdir(parents=True, exist_ok=True)

    # Inventory report: allowlist safe fields only (prevent backend password leak)
    SAFE_KEYS = {
        "endpoint",
        "flight_endpoint",
        "namespace",
        "load_namespace",
        "loadgen_namespace",
        "image",
        "tenant_id",
        "execution",
        "collection",
        "matrix",
        "presets",
        "connection_ids",  # ids are not secrets, actual passwords are in direct.*
        "backends",
        "workloads",
        "sizing",
    }
    safe_settings = {k: v for k, v in settings_dict.items() if k in SAFE_KEYS}
    # redact connection_ids values to last 4 chars only in artifact
    if "connection_ids" in safe_settings:
        safe_settings["connection_ids"] = {
            k: f"...{v[-4:]}" if isinstance(v, str) and len(v) > 4 else "***"
            for k, v in safe_settings["connection_ids"].items()
        }
    (artifact_dir / "effective-config.json").write_text(
        json.dumps({"matrix": matrix_config, "settings": safe_settings}, indent=2), encoding="utf-8"
    )

    plan = build_plan(matrix_config)
    logger.info("Plan: %s", plan.describe())
    logger.info(
        "Rungs: %s cells: %s arms: %s repeats: %s",
        plan.rungs,
        [cell.id for cell in plan.cells],
        [arm.label for arm in plan.arms],
        plan.repeats,
    )

    if dry_run:
        print(plan.describe())
        print(f"{'cell':<16} {'arm':<14} {'rungs':<24} reps")
        print("-" * 60)
        rungs_text = ",".join(str(r) for r in plan.rungs)
        for cell, arm in plan.rows():
            print(f"{cell.id:<16} {arm.label:<14} {rungs_text:<24} {plan.repeats}")
        return LoadgenResult(True, "dry-run matrix printed", artifact_dir, plan.run_count())

    # Strict validation (Rule 6 — fail fast) — auto-import from perf/state/connections.json if placeholder
    connection_ids = settings_dict.get("connection_ids") or {}
    if not connection_ids or any(str(v).startswith("00000000-") for v in connection_ids.values()):
        # Try to load real IDs from perf fixture state (report baseline)
        for candidate in [
            pathlib.Path("perf/state/connections.json"),
            pathlib.Path(__file__).resolve().parents[5] / "perf/state/connections.json",
            pathlib.Path.home() / "data-connect-hub/perf/state/connections.json",
        ]:
            if candidate.exists():
                try:
                    raw_conns = json.loads(candidate.read_text(encoding="utf-8"))
                    backends = raw_conns.get("backends") or {}
                    if backends:
                        connection_ids = {
                            k: v.get("connection_id")
                            for k, v in backends.items()
                            if v.get("connection_id")
                        }
                        logger.info("loaded connection_ids from %s", candidate)
                        break
                except Exception as exc:
                    logger.debug("failed to load %s: %s", candidate, exc)
    if not connection_ids:
        return LoadgenResult(
            False,
            "no connection_ids: set DCH_FORGE_SETTINGS or ensure perf/state/connections.json exists",
            artifact_dir,
            plan.run_count(),
        )

    from dch_perf.campaign import (  # type: ignore[import-not-found]
        Campaign,
        Footprint,
        PreflightError,
    )
    from dch_perf.cluster import KubectlCluster  # type: ignore[import-not-found]
    from dch_perf.config import Settings, build_run_config  # type: ignore[import-not-found]
    from dch_perf.executor import LocalExecutor, PodExecutor  # type: ignore[import-not-found]

    field_map: dict[str, Any] = {
        "endpoint": settings_dict.get("endpoint")
        or settings_dict.get("flight_endpoint")
        or "dch-flight-service.opendatahub.svc:8443",
        "connection_ids": dict(connection_ids),
        "tenant_id": settings_dict.get("tenant_id") or "opendatahub",
        "token": settings_dict.get("token") or "",
        "token_file": settings_dict.get("token_file"),
        "ca_cert": settings_dict.get("ca_cert"),
        "insecure": bool(settings_dict.get("insecure", False)),
        "results_dir": artifact_dir,
        "namespace": settings_dict.get("namespace") or "opendatahub",
        "load_namespace": settings_dict.get("load_namespace")
        or settings_dict.get("loadgen_namespace")
        or "perf-loadgen",
        "image": settings_dict.get("image")
        or (settings_dict.get("loadgen") or {}).get("image")
        or os.environ.get("RELATED_IMAGE_DCH_LOAD")
        or os.environ.get("DCH_LOAD_IMAGE")
        or os.environ.get("RELATED_IMAGE_ODH_DATA_CONNECT_HUB_LOAD_IMAGE"),
    }
    if direct_creds := settings_dict.get("direct"):
        field_map["direct"] = direct_creds

    # P0: hard fail if image not pinned — no silent :latest fallback
    if not field_map.get("image"):
        return LoadgenResult(
            False,
            "loadgen image not set: export RELATED_IMAGE_DCH_LOAD or set dch_perf.loadgen.image (no :latest fallback)",
            artifact_dir,
            plan.run_count(),
        )
    if field_map["image"].endswith(":latest") and not os.environ.get("DCH_ALLOW_LATEST_IMAGE"):
        logger.warning(
            "loadgen image uses :latest tag (%s) — pin to SHA tag for reproducibility; "
            "set DCH_ALLOW_LATEST_IMAGE=1 to silence this warning",
            field_map["image"],
        )

    try:
        settings = Settings(**field_map)  # type: ignore[arg-type]
    except ValueError as exc:
        logger.error("Invalid settings: %s", exc)
        return LoadgenResult(False, f"bad settings: {exc}", artifact_dir, plan.run_count())

    # Auto-mint a fresh token when the current one is missing or expired (§8.2 token_provider)
    from forge.projects.dch_perf.library.token import ensure_token

    provider_config = settings_dict.get("token_provider") or {}
    settings = ensure_token(settings, provider_config=provider_config)

    execution = settings_dict.get("execution") or {}
    mode = execution.get("mode") or os.environ.get("DCH_FORGE_MODE") or "pod"
    results_root = artifact_dir
    collection = settings_dict.get("collection") or {}
    state_dir = pathlib.Path(collection.get("state_dir") or results_root / ".state")

    from forge.projects.dch_perf.toolbox.loadgen.otel import (
        collect as _otel_collect,
    )
    from forge.projects.dch_perf.toolbox.loadgen.otel import (
        patch_cluster as _otel_patch,
    )

    otel_env = _otel_collect()
    _otel_patch(otel_env)
    if otel_env:
        settings_dict["_otel_env"] = otel_env  # type: ignore[assignment]

    # Enforce explicit cluster target for pod mode (avoid wrong cluster)
    try:
        from forge.projects.dch_perf.orchestration.target import cluster_target as _ct

        _cluster = _ct({})
        if _cluster.get("kubeconfig"):
            os.environ["KUBECONFIG"] = _cluster["kubeconfig"]
            if _cluster.get("target_context"):
                os.environ["KUBE_CONTEXT"] = _cluster["target_context"]
    except Exception as exc:
        logger.debug("cluster target resolve skipped: %s", exc)

    if mode == "pod":
        try:
            cluster = KubectlCluster(settings)  # type: ignore[arg-type]
            executor = PodExecutor(settings=settings, cluster=cluster, root=results_root)
            footprint = Footprint(cluster, settings)
        except Exception as exc:  # noqa: BLE001
            # Fail fast — silent fallback hides cluster misconfig and breaks §6.1 anti-affinity
            logger.error(
                "PodExecutor init failed: %s — set execution.mode=local to run locally", exc
            )
            return LoadgenResult(
                False,
                f"PodExecutor unavailable (KUBECONFIG/cluster misconfig): {exc}",
                artifact_dir,
                plan.run_count(),
            )
    else:
        executor = LocalExecutor(root=results_root)
        footprint = None

    def preflight_check(cell: Any, arm: Any) -> None:  # type: ignore[no-untyped-def]
        if not settings.connection_ids.get(cell.backend):
            raise PreflightError(f"no DCH connection id for {cell.backend}")
        if arm.path == "direct" and not settings.direct.get(cell.backend):
            raise PreflightError(f"no native credentials for {cell.backend}")

    from dch_perf.analysis.quarantine import Quarantine  # type: ignore[import-not-found]

    quarantine = Quarantine()
    campaign = Campaign(
        plan=plan,
        executor=executor,
        make_config=lambda planned, client_mode: build_run_config(
            planned, settings, client_mode=client_mode
        ),
        results_root=results_root,
        state_dir=state_dir,
        footprint=footprint,
        preflight=preflight_check,
        quarantine=quarantine,
        direct_mode=execution.get("direct_mode", "pooled"),
        dch_client_mode=execution.get("dch_client_mode", "per-query"),
        reset_per_rung=bool(execution.get("reset_per_rung", False)),
        retry=int(execution.get("retry", 1)),
        max_runs=execution.get("max_runs"),
        pause_s=float(execution.get("pause_s", 0.0)),
        dry_run=False,
    )

    try:
        report = campaign.run()
    except Exception:  # noqa: BLE001
        logger.exception("Campaign failed")
        return LoadgenResult(False, "campaign exception", artifact_dir, plan.run_count())

    report.save(state_dir / "campaign-report.json")
    logger.info(
        "Campaign done: %s executed, %s resumed, %s quarantined, %.1f min",
        report.executed,
        report.resumed,
        report.quarantined,
        report.elapsed_s / 60,
    )
    return LoadgenResult(
        True,
        f"{report.executed} executed",
        artifact_dir,
        plan.run_count(),
        summary=report.as_dict(),
    )
