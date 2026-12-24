"""Prepare helpers — DCS resolve and namespace deletion (short fns)."""

from __future__ import annotations

import logging
import pathlib
import subprocess

logger = logging.getLogger(__name__)
ROOT = pathlib.Path(__file__).resolve().parents[4]


def pick_manifest() -> str:
    for p in [ROOT / "config" / "base", ROOT / "config" / "overlays" / "alpha"]:
        if p.exists():
            return str(p)
    return "config/base"


def resolve_dcs_namespace(cfg: dict, cluster: dict) -> str | None:
    dcs = "default-dataconnectservice"
    for ns in [
        "dch",
        cfg.get("namespace", "opendatahub") if isinstance(cfg, dict) else "opendatahub",
        "opendatahub",
    ]:
        try:
            base = ["oc"]
            if cluster.get("kubeconfig"):
                base += ["--kubeconfig", str(cluster["kubeconfig"])]
            if cluster.get("target_context"):
                base += ["--context", str(cluster["target_context"])]
            r = subprocess.run(
                [
                    *base,
                    "get",
                    "dataconnectservice",
                    dcs,
                    "-n",
                    ns,
                    "-o",
                    "jsonpath={.status.conditions[?(@.type=='Ready')].status}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r.returncode == 0 and r.stdout.strip() == "True":
                logger.info("DCS already Ready in %s — skipping apply", ns)
                return ns
        except Exception:
            pass
    return None


def delete_namespace(ns: str, cluster: dict) -> None:
    try:
        if cluster.get("expected_api_server"):
            from forge.projects.dch_perf.orchestration.target import _verify_api_server

            _verify_api_server(cluster)
        base = ["oc"]
        if cluster.get("kubeconfig"):
            base += ["--kubeconfig", str(cluster["kubeconfig"])]
        if cluster.get("target_context"):
            base += ["--context", str(cluster["target_context"])]
        r = subprocess.run(
            [*base, "delete", "namespace", ns, "--ignore-not-found", "--wait=true"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if r.returncode != 0:
            raise RuntimeError(r.stderr[:500])
        logger.info("Cleanup: deleted namespace %s (waited)", ns)
    except Exception as exc:
        logger.debug("cleanup ns %s failed: %s", ns, exc)
