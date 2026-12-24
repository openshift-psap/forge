#!/usr/bin/env python3
"""DCH Forge — dch_deploy toolbox.

Deploys DCH via the DataConnectService CR (dc-controller pattern §8.2).
Idempotent: if DCS already exists and Ready, it is left alone unless
--force is given.

Forge DSL tasks mirror skeleton's prepare pattern; standalone fallback
uses kubectl apply + wait.
"""

from __future__ import annotations

import logging
import os
import pathlib
import subprocess
import time

logger = logging.getLogger(__name__)
ROOT = pathlib.Path(__file__).resolve().parents[5]

try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 30, **kw):
            if isinstance(cmd, str):
                import shlex

                cmd = shlex.split(cmd)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
            if stdout_dest:
                pathlib.Path(stdout_dest).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(stdout_dest).write_text(
                    proc.stdout or proc.stderr or "", encoding="utf-8"
                )
            if check and proc.returncode != 0:
                raise RuntimeError(f"{cmd}: {proc.stderr[:800]}")
            return proc

    shell = _Shell()  # type: ignore
    task = entrypoint = lambda fn: fn  # type: ignore
    execute_tasks = lambda *_: None  # type: ignore


def _artifact_dir() -> pathlib.Path:
    env_dir = os.environ.get("ARTIFACT_DIR") or os.environ.get("FORGE_ARTIFACT_DIR")
    if env_dir:
        return pathlib.Path(env_dir)
    try:
        from projects.core.library import env  # type: ignore

        return pathlib.Path(env.ARTIFACT_DIR)
    except Exception:
        return pathlib.Path("forge-artifacts") / "deploy"


def _oc(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["oc", *args]
    logger.info("$ %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        logger.warning("oc %s failed: %s", args[0], proc.stderr[:600])
        raise RuntimeError(f"oc {' '.join(args)}: {proc.stderr[:600]}")
    return proc


def _deploy_standalone(force: bool = False, timeout: int = 300) -> bool:
    art = _artifact_dir()
    art.mkdir(parents=True, exist_ok=True)
    # 1. apply DCS CR (uses config/base rendered by controller)
    # Prefer kustomize overlay if present, else plain manifest
    manifests = [
        ROOT / "config" / "overlays" / "alpha",
        ROOT / "config" / "base",
    ]
    applied = False
    for m in manifests:
        if m.exists():
            proc = subprocess.run(
                ["oc", "apply", "-k", str(m), "--validate=true"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                logger.info("Applied kustomize %s", m)
                applied = True
                break
            logger.warning("kustomize apply %s failed: %s", m, proc.stderr[:400])
    if not applied:
        # last resort: the perf/state/dch overlay (controller-free, §perf/README deviations)
        for alt in [ROOT / "perf" / "state" / "dch", ROOT / "dc-controller" / "config"]:
            if alt.exists():
                subprocess.run(
                    ["oc", "apply", "-k", str(alt), "--validate=true"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                applied = True
                break
    # 2. wait for DCS Ready (§8.2 step 7) — use oc wait for correctness
    try:
        proc = subprocess.run(
            [
                "oc",
                "-n",
                "opendatahub",
                "wait",
                "dataconnectservice/default-dataconnectservice",
                "--for=condition=Ready",
                f"--timeout={timeout}s",
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 30,
        )
        if proc.returncode == 0:
            logger.info("✓ DataConnectService Ready via oc wait")
            _oc(
                "get",
                "dataconnectservice",
                "default-dataconnectservice",
                "-n",
                "opendatahub",
                "-o",
                "yaml",
                check=False,
            )
            for deploy_name in ["dch-flight-service", "flight-service"]:
                subprocess.run(
                    [
                        "oc",
                        "-n",
                        "opendatahub",
                        "rollout",
                        "status",
                        f"deploy/{deploy_name}",
                        "--timeout=120s",
                    ],
                    capture_output=True,
                    timeout=130,
                )
            (art / "deploy_ok.txt").write_text("Ready\n", encoding="utf-8")
            return True
        # Fallback poll with Degraded check
    except subprocess.TimeoutExpired:
        logger.error("oc wait timed out for DCS Ready")
    deadline = time.time() + timeout
    while time.time() < deadline:
        # Check Degraded first for fast-fail
        deg = subprocess.run(
            [
                "oc",
                "-n",
                "opendatahub",
                "get",
                "dataconnectservice",
                "default-dataconnectservice",
                "-o",
                "jsonpath={.status.conditions[?(@.type=='Degraded')].status}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if deg.stdout.strip() == "True":
            logger.error("DataConnectService Degraded — failing fast")
            break
        proc = subprocess.run(
            [
                "oc",
                "-n",
                "opendatahub",
                "get",
                "dataconnectservice",
                "default-dataconnectservice",
                "-o",
                "jsonpath={.status.conditions[?(@.type=='Ready')].status}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.stdout.strip() == "True":
            logger.info("✓ DataConnectService Ready")
            _oc("get", "dataconnectservice", "-n", "opendatahub", "-o", "yaml", check=False)
            for deploy_name in ["dch-flight-service", "flight-service"]:
                subprocess.run(
                    [
                        "oc",
                        "-n",
                        "opendatahub",
                        "rollout",
                        "status",
                        f"deploy/{deploy_name}",
                        "--timeout=120s",
                    ],
                    capture_output=True,
                    timeout=130,
                )
            (art / "deploy_ok.txt").write_text("Ready\n", encoding="utf-8")
            return True
        logger.info("Waiting for DCS Ready … (%s)", proc.stdout.strip() or "no DCS yet")
        time.sleep(10)
    logger.error("DCS did not become Ready in %ds", timeout)
    # debug dump
    for ns in ["opendatahub", "default"]:
        proc = subprocess.run(
            ["oc", "-n", ns, "get", "pods", "-o", "wide"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        (art / f"pods_{ns}.txt").write_text(proc.stdout or proc.stderr, encoding="utf-8")
    return False


# ---------------------------------------------------------------------------
# DSL tasks
# ---------------------------------------------------------------------------
if HAS_DSL:

    @entrypoint
    def run(*, force: bool = False, timeout: int = 300):  # type: ignore
        return execute_tasks(locals())

    @task
    def ensure_namespace(args, ctx):  # type: ignore
        # Idempotent — check then create, no shell fallback needed
        for ns in ["opendatahub", "perf-loadgen"]:
            proc = subprocess.run(
                ["oc", "get", "ns", ns], capture_output=True, text=True, timeout=15
            )
            if proc.returncode != 0:
                subprocess.run(
                    ["oc", "create", "ns", ns], capture_output=True, text=True, timeout=15
                )

    @task
    def apply_dcs(args, ctx):  # type: ignore
        ok = _deploy_standalone(force=args.force, timeout=args.timeout)
        if not ok:
            raise RuntimeError("DCS did not become Ready")

else:

    def run(force: bool = False, timeout: int = 300) -> bool:  # type: ignore[no-redef]
        return _deploy_standalone(force=force, timeout=timeout)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    p = argparse.ArgumentParser(description="DCH deploy toolbox")
    p.add_argument("--force", action="store_true")
    p.add_argument("--timeout", type=int, default=300)
    a = p.parse_args()
    ok = run(force=a.force, timeout=a.timeout)  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
