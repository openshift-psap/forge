"""DCH Forge — prepare phase (thin orchestration, Forge methodology).

Mirrors projects/agentic_performance_lab/orchestration/prepare_phase.py:
the orchestration is plain Python that only orchestrates toolbox calls.

Prepare creates the DCH namespaces and database, installs the controller,
applies the DataConnectService resource, and waits for its services to be ready.
Fourno runs a separate read-only readiness check after this prepare phase.

A toolbox entrypoint does one simple thing (<12 params, name tells op).
If it fails, the name + params tell what broke.
"""

from __future__ import annotations

import logging
import os
import pathlib
import sys

logger = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _toolbox_failed(result: object) -> bool:
    """DSL entrypoints return a task context; standalone entrypoints return bool/int."""
    return result is False or (type(result) is int and result != 0)


from projects.dch_perf.orchestration.artifacts import (  # noqa: E402
    artifact_dirs,
    write_json,
)
from projects.dch_perf.orchestration.prepare_helpers import (  # noqa: E402
    delete_namespace,
    delete_owned_database_secret,
    delete_owned_dcs,
    owned_namespaces,
    pick_manifest,
    resolve_dcs_namespace,
    run_id,
)
from projects.dch_perf.orchestration.target import (  # noqa: E402
    cluster_target,
    have_forge_config,
)


def prepare() -> int:
    base, readiness, report = artifact_dirs()
    cfg, _ = have_forge_config()

    write_json(
        readiness, {"schema": "dch/readiness/v1", "status": "INSTALLING", "phase": "prepare"}
    )
    write_json(report, {"schema": "dch/foundation/v1", "status": "INSTALLING"})

    try:
        owner_id = run_id()
        source_dir = _dch_source_dir(cfg, base)
        cluster = cluster_target(cfg)
        logger.info("=== DCH Forge Prepare Phase (thin orchestration) ===")
        logger.info(
            "cluster target: kubeconfig=%s context=%s api=%s",
            cluster.get("kubeconfig"),
            cluster.get("target_context"),
            cluster.get("expected_api_server"),
        )
        logger.info("artifact_dir=%s cfg_keys=%s", base, list(cfg.keys())[:12])

        from projects.dch_perf.toolbox.ensure_namespace import run as ensure_ns

        dch_namespace = cfg.get("namespace", "opendatahub")
        load_namespace = cfg.get("load_namespace", "perf-loadgen")
        for ns in [dch_namespace, load_namespace]:
            ok = ensure_ns(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                namespace=ns,
                owner_run_id=owner_id,
                allow_existing=True,
            )
            if ok is False:
                raise RuntimeError(f"ensure_namespace {ns} failed")

        database_cfg = cfg.get("database", {}) or {}
        if database_cfg.get("enabled", True):
            database_namespace = database_cfg.get("namespace", "perf-postgres")
            if not ensure_ns(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                namespace=database_namespace,
                owner_run_id=owner_id,
                allow_existing=False,
            ):
                raise RuntimeError(
                    f"database namespace {database_namespace} exists and is not owned by this run"
                )
            from projects.dch_perf.toolbox.provision_database import run as provision_database

            if _toolbox_failed(
                provision_database(
                    kubeconfig=cluster.get("kubeconfig"),
                    target_context=cluster.get("target_context"),
                    expected_api_server=cluster.get("expected_api_server"),
                    source_dir=str(source_dir),
                    database_namespace=database_namespace,
                    database_release=database_cfg.get("release", "perf-postgres"),
                    database_user=database_cfg.get("username", "testuser"),
                    database_name=database_cfg.get("name", "testdb"),
                    dch_namespace=dch_namespace,
                    owner_run_id=owner_id,
                    artifact_dir=str(base / "database"),
                )
            ):
                raise RuntimeError("ephemeral PostgreSQL provisioning failed")

        from projects.dch_perf.toolbox.install_controller import run as install_controller

        if (
            install_controller(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                source_dir=str(source_dir),
                namespace=dch_namespace,
                owner_run_id=owner_id,
                artifact_dir=str(base / "controller"),
                related_images=cfg.get("related_images"),
            )
            is False
        ):
            raise RuntimeError("DCH controller installation failed")

        from projects.dch_perf.toolbox.apply_manifest import run as apply_manifest
        from projects.dch_perf.toolbox.wait_dcs_ready import run as wait_ready

        dcs_ns = resolve_dcs_namespace(cfg, cluster)
        if dcs_ns is None:
            template = pathlib.Path(pick_manifest())
            from jinja2 import Environment, StrictUndefined

            rendered = (
                Environment(undefined=StrictUndefined)
                .from_string(template.read_text(encoding="utf-8"))
                .render(dch_perf=cfg, run_id=owner_id)
            )
            manifest = base / "src" / "dataconnectservice.yaml"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(rendered, encoding="utf-8")
            ok = apply_manifest(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                manifest=manifest,
            )
            if ok is False:
                raise RuntimeError(f"apply_manifest {manifest} failed")
            dcs_ns = cfg.get("namespace", "opendatahub") if isinstance(cfg, dict) else "opendatahub"
        rc = wait_ready(
            kubeconfig=cluster.get("kubeconfig"),
            target_context=cluster.get("target_context"),
            expected_api_server=cluster.get("expected_api_server"),
            namespace=dcs_ns,
            name="default-dataconnectservice",
            timeout=300,
        )
        if _toolbox_failed(rc):
            raise RuntimeError(f"DataConnectService did not become Ready (rc={rc})")

        write_json(report, {"schema": "dch/foundation/v1", "status": "READY", "phase": "prepare"})
        write_json(readiness, {"schema": "dch/readiness/v1", "status": "READY", "phase": "prepare"})
        logger.info("✅ Prepare phase completed — %s READY", readiness)
        return 0

    except Exception as exc:
        logger.exception("Prepare failed: %s", exc)
        write_json(
            readiness,
            {
                "schema": "dch/readiness/v1",
                "status": "NOT_READY",
                "phase": "prepare",
                "reason": str(exc)[:800],
            },
        )
        write_json(
            report, {"schema": "dch/foundation/v1", "status": "NOT_READY", "reason": str(exc)[:800]}
        )
        return 1


def preflight() -> int:
    """Recheck DCH readiness after prepare without changing cluster resources."""
    base, _readiness, _report = artifact_dirs()
    cfg, _ = have_forge_config()
    try:
        cluster = cluster_target(cfg)
        namespace = resolve_dcs_namespace(cfg, cluster) or cfg.get("namespace", "opendatahub")
        from projects.dch_perf.toolbox.wait_dcs_ready import run as wait_ready

        result = wait_ready(
            kubeconfig=cluster.get("kubeconfig"),
            target_context=cluster.get("target_context"),
            expected_api_server=cluster.get("expected_api_server"),
            namespace=namespace,
            name="default-dataconnectservice",
            timeout=60,
            artifact_dir=str(base / "preflight"),
        )
        if _toolbox_failed(result):
            logger.error("Read-only DCH readiness preflight failed")
            return 1
        logger.info("Read-only DCH readiness preflight passed")
        return 0
    except Exception as exc:
        logger.exception("DCH readiness preflight failed: %s", exc)
        return 1


def test() -> int:
    """Verify prepare produced the expected non-secret readiness artifacts."""
    import json

    _base, readiness, report = artifact_dirs()
    expected = (
        (readiness, "dch/readiness/v1"),
        (report, "dch/foundation/v1"),
    )
    try:
        for path, schema in expected:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or payload.get("schema") != schema
                or payload.get("status") != "READY"
            ):
                raise ValueError(f"prepare artifact is not READY: {path.name}")
        logger.info("Prepare readiness artifacts are valid")
        return 0
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.error("Prepare artifact validation failed: %s", exc)
        return 1


def cleanup() -> int:
    """Remove DCH resources and namespaces owned by the current run."""
    base, readiness, report = artifact_dirs()
    cfg, _ = have_forge_config()
    try:
        cluster = cluster_target(cfg)
        owner_id = run_id()
        logger.info("=== DCH Forge Cleanup Phase (symmetric) ===")
        dch_namespace = cfg.get("namespace", "opendatahub")
        delete_owned_dcs(dch_namespace, cluster, owner_id)
        delete_owned_database_secret(dch_namespace, cluster, owner_id)

        from projects.dch_perf.toolbox.uninstall_controller import run as uninstall_controller

        if (
            uninstall_controller(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                namespace=dch_namespace,
                owner_run_id=owner_id,
                artifact_dir=str(base / "controller-cleanup"),
            )
            is False
        ):
            raise RuntimeError("DCH controller cleanup failed or was unsafe")

        namespaces = owned_namespaces(cluster, owner_id)
        load_namespace = cfg.get("load_namespace", "perf-loadgen")
        if load_namespace in namespaces:
            from projects.dch_perf.toolbox.prune_loadgen import run as prune

            if (
                prune(
                    kubeconfig=cluster.get("kubeconfig"),
                    target_context=cluster.get("target_context"),
                    expected_api_server=cluster.get("expected_api_server"),
                    namespace=load_namespace,
                )
                is False
            ):
                raise RuntimeError("prune_loadgen failed")
        else:
            logger.info("Cleanup: preserving unowned loadgen namespace %s", load_namespace)

        for namespace in namespaces:
            delete_namespace(namespace, cluster, owner_id)

        write_json(report, {"schema": "dch/foundation/v1", "status": "CLEANED"})
        write_json(
            readiness, {"schema": "dch/readiness/v1", "status": "CLEANED", "phase": "cleanup"}
        )
        logger.info("✅ Cleanup phase completed")
        return 0
    except Exception as exc:
        logger.exception("Cleanup failed: %s", exc)
        write_json(
            report,
            {"schema": "dch/foundation/v1", "status": "CLEANUP_FAILED", "reason": str(exc)[:800]},
        )
        write_json(
            readiness,
            {
                "schema": "dch/readiness/v1",
                "status": "CLEANUP_FAILED",
                "phase": "cleanup",
                "reason": str(exc)[:800],
            },
        )
        return 1


def _dch_source_dir(cfg: dict, artifact_dir: pathlib.Path) -> pathlib.Path:
    configured = cfg.get("source_dir") if isinstance(cfg, dict) else None
    raw = configured or os.environ.get("DCH_ROOT")
    if raw:
        source_dir = pathlib.Path(raw).expanduser().resolve()
    else:
        source_commit = (
            cfg.get("source_commit") if isinstance(cfg, dict) else None
        ) or os.environ.get("DCH_SOURCE_COMMIT")
        if not source_commit:
            raise RuntimeError(
                "Set dch_perf.source_dir/DCH_ROOT or pin dch_perf.source_commit for the CI checkout"
            )
        source_repo = (cfg.get("source_repo") if isinstance(cfg, dict) else None) or (
            "https://github.com/openshift-psap/data-connect-hub.git"
        )
        from projects.core.library import env as forge_env
        from projects.dch_perf.toolbox.checkout_source import checkout_source

        if forge_env.FORGE_SHARED_DIR is None:
            raise RuntimeError("Fournos private workspace is required to check out DCH source")
        source_dir = checkout_source(
            source_repo=source_repo,
            source_commit=source_commit,
            shared_dir=forge_env.FORGE_SHARED_DIR,
            artifact_dir=artifact_dir,
        )
    required = [
        source_dir / "hack" / "install-postgresql.sh",
        source_dir / "dc-controller" / "charts",
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise FileNotFoundError(f"DCH source checkout is incomplete; missing: {', '.join(missing)}")
    return source_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(prepare())
