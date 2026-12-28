"""DCH Forge — prepare phase (thin orchestration, Forge methodology).

Mirrors projects/agentic_performance_lab/orchestration/prepare_phase.py:
the orchestration is plain Python that only orchestrates toolbox calls.

Each line is one toolbox command with explicit cluster target:

  1. preflight        — cluster reachable, CRD, SA, OLM
  2. ensure_namespace — opendatahub + perf-loadgen
  3. apply_manifest   — DataConnectService CR (kustomize)
  4. wait_dcs_ready   — DCS Ready + rollout status
  5. install_backend  — per backend (postgres/s3/...) via hack/install-*.sh
  6. seed_dataset     — per backend/tier via perf/scripts/seed-*.sh
  7. provision_fixtures — perf.fixtures → REST connections
  8. readiness        — DCS condition and both service rollouts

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
    cfg_backends,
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

        enabled_backends = {
            name for name, bcfg in cfg_backends(cfg).items() if (bcfg or {}).get("enabled")
        }
        if enabled_backends:
            _install_backends(cfg, cluster, owner_id, source_dir)
            _seed_datasets(cfg, source_dir)
            _provision_fixtures(cfg, cluster, source_dir)
        else:
            logger.info("No data backends enabled; skipping backend, dataset, and fixture setup")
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


def _install_backends(cfg: dict, cluster: dict, owner_id: str, source_dir: pathlib.Path) -> None:
    from projects.dch_perf.toolbox.ensure_namespace import run as ensure_ns
    from projects.dch_perf.toolbox.install_backend import run as install_backend

    for backend, bcfg in cfg_backends(cfg).items():
        if not (bcfg or {}).get("enabled"):
            continue
        tier = (bcfg or {}).get("tier", "S")
        ns = (bcfg or {}).get("namespace", f"perf-{backend}")
        logger.info("Installing backend %s tier=%s ns=%s", backend, tier, ns)
        if not ensure_ns(
            kubeconfig=cluster.get("kubeconfig"),
            target_context=cluster.get("target_context"),
            expected_api_server=cluster.get("expected_api_server"),
            namespace=ns,
            owner_run_id=owner_id,
            allow_existing=False,
        ):
            raise RuntimeError(f"backend namespace {ns} exists and is not owned by this run")
        rc = install_backend(
            kubeconfig=cluster.get("kubeconfig"),
            target_context=cluster.get("target_context"),
            expected_api_server=cluster.get("expected_api_server"),
            backend=backend,
            tier=tier,
            namespace=ns,
            release=(bcfg or {}).get("release", f"perf-{backend}"),
            source_dir=str(source_dir),
        )
        if rc is False:
            raise RuntimeError(f"install_backend {backend} failed")


def _seed_datasets(cfg: dict, source_dir: pathlib.Path) -> None:
    from projects.dch_perf.toolbox.dataset_seed import run as seed

    for backend, bcfg in cfg_backends(cfg).items():
        if not (bcfg or {}).get("enabled"):
            continue
        tier = (bcfg or {}).get("tier", "S")
        shape = (bcfg or {}).get("shape", "narrow")
        namespace = (bcfg or {}).get("namespace", f"perf-{backend}")
        release = (bcfg or {}).get("release", f"perf-{backend}")
        logger.info("Seeding %s tier=%s shape=%s", backend, tier, shape)
        if (
            seed(
                backend=backend,
                tier=tier,
                shape=shape,
                namespace=namespace,
                release=release,
                source_dir=str(source_dir),
            )
            is False
        ):
            raise RuntimeError(f"seed failed for {backend} {tier} {shape}")


def _provision_fixtures(cfg: dict, cluster: dict, source_dir: pathlib.Path) -> None:
    from projects.dch_perf.toolbox.provision_fixtures import run as provision

    endpoint = (
        cfg.get("rest_endpoint", "dch-rest-service.opendatahub.svc:8443")
        if isinstance(cfg, dict)
        else "dch-rest-service.opendatahub.svc:8443"
    )
    rc = provision(
        kubeconfig=cluster.get("kubeconfig"),
        target_context=cluster.get("target_context"),
        expected_api_server=cluster.get("expected_api_server"),
        endpoint=endpoint,
        namespace=cfg.get("namespace", "opendatahub"),
        source_dir=str(source_dir),
        insecure=bool(cfg.get("insecure", True)),
    )
    if rc is False:
        raise RuntimeError("provision_fixtures failed")


def cleanup() -> int:
    """Symmetric cleanup: reverse of prepare (prune → delete fixtures → backends → DCS)."""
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
    required = [source_dir / "perf" / "fixtures.py", source_dir / "hack"]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise FileNotFoundError(f"DCH source checkout is incomplete; missing: {', '.join(missing)}")
    return source_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(prepare())
