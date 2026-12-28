"""Cluster target resolution — explicit kubeconfig/context/api-server trio (PR 598)."""

from __future__ import annotations

import logging
import os
import pathlib

logger = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[3]


def have_forge_config() -> tuple[dict, pathlib.Path]:
    # CLI --config override (highest priority) — used by prepare/cleanup/test
    if env_path := os.environ.get("DCH_FORGE_SETTINGS"):
        p = pathlib.Path(env_path)
        if p.exists():
            try:
                import yaml

                data = yaml.safe_load(p.read_text()) or {}
                if isinstance(data, dict):
                    # support both top-level and dch_perf: wrapper
                    cfg = data.get("dch_perf") if isinstance(data.get("dch_perf"), dict) else data
                    art_raw = (
                        (cfg.get("collection", {}) or {}).get("artifact_dir")
                        or (cfg.get("collection", {}) or {}).get("results_dir")
                        if isinstance(cfg, dict)
                        else None
                    )
                    art = pathlib.Path(art_raw) if art_raw else ROOT / "forge-artifacts"
                    return cfg if isinstance(cfg, dict) else {}, art
            except Exception as exc:
                logger.warning("failed to load DCH_FORGE_SETTINGS %s: %s", p, exc)
    try:
        from projects.core.library import config as forge_config  # type: ignore

        cfg = forge_config.project.get_config("dch_perf", print=False) or {}
        art = pathlib.Path(
            forge_config.project.get_config("dch_perf.collection.artifact_dir", print=False)
            or forge_config.project.get_config("dch_perf.collection.results_dir", print=False)
            or "forge-artifacts"
        )
        target = forge_config.project.get_config("target", print=False) or {}
        if isinstance(cfg, dict) and isinstance(target, dict) and target:
            cfg["_target"] = target
        return cfg, art
    except Exception as exc:
        logger.debug("Forge config unavailable: %s", exc)
        return {}, ROOT / "forge-artifacts"


def cluster_target(cfg: dict) -> dict:
    """Resolve a concrete cluster target and fail closed if it cannot be verified."""
    # 1. CLI --target-* via env (standalone path — cli.py sets DCH_TARGET_*)
    env_target_kube = os.environ.get("DCH_TARGET_KUBECONFIG")
    env_target_ctx = os.environ.get("DCH_TARGET_CONTEXT")
    env_target_api = os.environ.get("DCH_TARGET_API_SERVER")
    if any([env_target_kube, env_target_ctx, env_target_api]):
        provided = [bool(env_target_kube), bool(env_target_ctx), bool(env_target_api)]
        if not all(provided):
            raise RuntimeError(
                "DCH_TARGET_KUBECONFIG, DCH_TARGET_CONTEXT and DCH_TARGET_API_SERVER must be supplied together"
            )
        if not pathlib.Path(str(env_target_kube)).is_absolute():
            raise RuntimeError(f"target kubeconfig must be absolute: {env_target_kube}")
        if not str(env_target_api).startswith("https://"):
            raise RuntimeError(f"target expected_api_server must be https://: {env_target_api}")
        tgt = {
            "kubeconfig": str(env_target_kube),
            "target_context": str(env_target_ctx),
            "expected_api_server": str(env_target_api),
        }
        _verify_api_server(tgt)
        return tgt

    # 2. Forge config _target
    tgt = cfg.get("_target") if isinstance(cfg, dict) else None
    if isinstance(tgt, dict) and any(tgt.values()):
        kubeconfig = tgt.get("kubeconfig")
        context = tgt.get("context")
        api_server = tgt.get("expected_api_server")
        provided = [bool(kubeconfig), bool(context), bool(api_server)]
        if any(provided) and not all(provided):
            raise RuntimeError(
                "target.kubeconfig, target.context and target.expected_api_server must be supplied together"
            )
        if kubeconfig and not pathlib.Path(str(kubeconfig)).is_absolute():
            raise RuntimeError(f"target kubeconfig must be absolute: {kubeconfig}")
        if api_server and not str(api_server).startswith("https://"):
            raise RuntimeError(f"target expected_api_server must be https://: {api_server}")
        if kubeconfig:
            out = {
                "kubeconfig": str(kubeconfig),
                "target_context": str(context),
                "expected_api_server": str(api_server),
            }
            _verify_api_server(out)
            return out
    env_kube = os.environ.get("KUBECONFIG") or os.environ.get("DCH_KUBECONFIG")
    if not env_kube:
        raise RuntimeError("cluster target is not configured; provide an explicit kubeconfig")
    if not pathlib.Path(env_kube).is_absolute():
        raise RuntimeError(f"target kubeconfig must be absolute: {env_kube}")

    env_ctx = os.environ.get("KUBE_CONTEXT") or os.environ.get("DCH_KUBE_CONTEXT")
    tgt = {
        "kubeconfig": env_kube,
        "target_context": env_ctx or _current_context(env_kube),
        "expected_api_server": os.environ.get("DCH_TARGET_API_SERVER"),
    }
    if not tgt["expected_api_server"]:
        tgt["expected_api_server"] = _api_server(tgt)
    _verify_api_server(tgt)
    return tgt


def _oc_base(cluster: dict) -> list[str]:
    base = ["oc"]
    if cluster.get("kubeconfig"):
        base += ["--kubeconfig", str(cluster["kubeconfig"])]
    if cluster.get("target_context"):
        base += ["--context", str(cluster["target_context"])]
    return base


def _current_context(kubeconfig: str) -> str:
    import subprocess

    result = subprocess.run(
        ["oc", "--kubeconfig", kubeconfig, "config", "current-context"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    context = result.stdout.strip()
    if result.returncode != 0 or not context:
        raise RuntimeError("could not resolve the current context from target kubeconfig")
    return context


def _api_server(cluster: dict) -> str:
    import subprocess

    result = subprocess.run(
        [
            *_oc_base(cluster),
            "config",
            "view",
            "--minify",
            "-o",
            "jsonpath={.clusters[0].cluster.server}",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    server = result.stdout.strip().strip("'\"")
    if result.returncode != 0 or not server:
        raise RuntimeError("could not resolve the API server for the selected target context")
    if not server.startswith("https://"):
        raise RuntimeError("target API server must use https://")
    return server


def _verify_api_server(cluster: dict) -> None:
    """Verify the selected context resolves to its expected API server."""
    api = cluster.get("expected_api_server")
    if not api:
        return
    import subprocess

    try:
        r = subprocess.run(
            [
                *_oc_base(cluster),
                "config",
                "view",
                "--minify",
                "-o",
                "jsonpath={.clusters[0].cluster.server}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        server = r.stdout.strip().strip("'\"")
        if r.returncode != 0 or not server:
            raise RuntimeError("could not verify the API server for the selected target context")
        if server != api:
            raise RuntimeError(
                f"cluster mismatch: kubeconfig server {server!r} != expected {api!r}"
            )
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"could not verify expected_api_server: {exc}") from exc
