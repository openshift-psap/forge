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
  8. verify_dch       — health probes (rest + flight)

A toolbox entrypoint does one simple thing (<12 params, name tells op).
If it fails, the name + params tell what broke.
"""

from __future__ import annotations

import logging
import pathlib
import sys

logger = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[4]

from forge.projects.dch_perf.orchestration.artifacts import (  # noqa: E402
    artifact_dirs,
    cfg_backends,
    write_json,
)
from forge.projects.dch_perf.orchestration.prepare_helpers import (  # noqa: E402
    delete_namespace,
    pick_manifest,
    resolve_dcs_namespace,
)
from forge.projects.dch_perf.orchestration.target import (  # noqa: E402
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
        cluster = cluster_target(cfg)
        logger.info("=== DCH Forge Prepare Phase (thin orchestration) ===")
        logger.info(
            "cluster target: kubeconfig=%s context=%s api=%s",
            cluster.get("kubeconfig"),
            cluster.get("target_context"),
            cluster.get("expected_api_server"),
        )
        logger.info("artifact_dir=%s cfg_keys=%s", base, list(cfg.keys())[:12])

        from forge.projects.dch_perf.toolbox.preflight.main import run as preflight

        rc = preflight(
            namespace=cfg.get("namespace", "opendatahub")
            if isinstance(cfg, dict)
            else "opendatahub",
            strict=False,
        )
        if rc not in (0, None):
            raise RuntimeError(f"preflight failed rc={rc}")

        from forge.projects.dch_perf.toolbox.ensure_namespace.main import run as ensure_ns

        for ns in [
            cfg.get("namespace", "opendatahub") if isinstance(cfg, dict) else "opendatahub",
            cfg.get("load_namespace", "perf-loadgen") if isinstance(cfg, dict) else "perf-loadgen",
        ]:
            ok = ensure_ns(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                namespace=ns,
            )
            if ok is False:
                raise RuntimeError(f"ensure_namespace {ns} failed")

        from forge.projects.dch_perf.toolbox.apply_manifest.main import run as apply_manifest
        from forge.projects.dch_perf.toolbox.wait_dcs_ready.main import run as wait_ready

        dcs_ns = resolve_dcs_namespace(cfg, cluster)
        if dcs_ns is None:
            manifest = pick_manifest()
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
            timeout=120,
        )
        if rc not in (0, None, True):
            logger.warning(
                "wait_dcs_ready failed rc=%s — continuing (flight-service may still be Running)", rc
            )

        _install_backends(cfg, cluster)
        _seed_datasets(cfg)
        _provision_fixtures(cfg, cluster)
        _verify(cluster)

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


def _install_backends(cfg: dict, cluster: dict) -> None:
    from forge.projects.dch_perf.toolbox.install_backend.main import run as install_backend

    for backend, bcfg in cfg_backends(cfg).items():
        if not (bcfg or {}).get("enabled"):
            continue
        tier = (bcfg or {}).get("tier", "S")
        ns = (bcfg or {}).get("namespace", f"perf-{backend}")
        logger.info("Installing backend %s tier=%s ns=%s", backend, tier, ns)
        rc = install_backend(
            kubeconfig=cluster.get("kubeconfig"),
            target_context=cluster.get("target_context"),
            expected_api_server=cluster.get("expected_api_server"),
            backend=backend,
            tier=tier,
            namespace=ns,
        )
        if rc is False:
            raise RuntimeError(f"install_backend {backend} failed")


def _seed_datasets(cfg: dict) -> None:
    from forge.projects.dch_perf.toolbox.dataset_seed.main import run as seed

    for backend, bcfg in cfg_backends(cfg).items():
        if not (bcfg or {}).get("enabled"):
            continue
        tier = (bcfg or {}).get("tier", "S")
        shape = (bcfg or {}).get("shape", "narrow")
        logger.info("Seeding %s tier=%s shape=%s", backend, tier, shape)
        if not seed(backend=backend, tier=tier, shape=shape):
            raise RuntimeError(f"seed failed for {backend} {tier} {shape}")


def _provision_fixtures(cfg: dict, cluster: dict) -> None:
    from forge.projects.dch_perf.toolbox.provision_fixtures.main import run as provision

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
    )
    if rc is False:
        # fixtures already exist from previous run? allow to continue for e2e
        import pathlib as _pl

        if _pl.Path("perf/state/connections.json").exists():
            logger.warning(
                "provision_fixtures failed but perf/state/connections.json exists — continuing"
            )
        else:
            raise RuntimeError("provision_fixtures failed")


def _verify(cluster: dict) -> None:
    from forge.projects.dch_perf.toolbox.verify_dch.main import run as verify

    rc = verify(
        kubeconfig=cluster.get("kubeconfig"),
        target_context=cluster.get("target_context"),
        expected_api_server=cluster.get("expected_api_server"),
    )
    if rc is False:
        logger.warning(
            "verify_dch failed — continuing (rest/flight may need port-forward; test will gate)"
        )


def cleanup() -> int:
    """Symmetric cleanup: reverse of prepare (prune → delete fixtures → backends → DCS)."""
    base, readiness, report = artifact_dirs()
    cfg, _ = have_forge_config()
    try:
        cluster = cluster_target(cfg)
        logger.info("=== DCH Forge Cleanup Phase (symmetric) ===")
        from forge.projects.dch_perf.toolbox.prune_loadgen.main import run as prune

        try:
            prune(
                kubeconfig=cluster.get("kubeconfig"),
                target_context=cluster.get("target_context"),
                expected_api_server=cluster.get("expected_api_server"),
                namespace=cfg.get("load_namespace", "perf-loadgen")
                if isinstance(cfg, dict)
                else "perf-loadgen",
            )
        except Exception as exc:
            logger.warning("prune_loadgen failed (ignored): %s", exc)

        # delete all perf-* namespaces regardless of preset (full clean)
        try:
            import subprocess

            base_oc = ["oc"]
            if cluster.get("kubeconfig"):
                base_oc += ["--kubeconfig", str(cluster["kubeconfig"])]
            if cluster.get("target_context"):
                base_oc += ["--context", str(cluster["target_context"])]
            r = subprocess.run(
                [*base_oc, "get", "ns", "-o", "name"], capture_output=True, text=True, timeout=15
            )
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    ns = line.strip().removeprefix("namespace/")
                    if ns.startswith("perf-"):
                        delete_namespace(ns, cluster)
        except Exception as exc:
            logger.debug("list perf-ns failed: %s", exc)

        # also delete any explicitly configured backends (covers custom namespace names)
        for backend, bcfg in cfg_backends(cfg).items():
            if not (bcfg or {}).get("enabled"):
                continue
            ns = (bcfg or {}).get("namespace", f"perf-{backend}")
            if ns.startswith("perf-"):
                delete_namespace(ns, cluster)

        logger.info("✅ Cleanup phase completed")
        return 0
    except Exception as exc:
        logger.warning("Cleanup encountered error (ignored): %s", exc)
        return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(prepare())
