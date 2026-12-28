#!/usr/bin/env python3
"""Install one backend (postgres/s3/milvus/es/neo4j) — one simple toolbox task.

  bash hack/install-<backend>.sh -n <namespace> -r <release>

Params: kubeconfig, target_context, backend, tier, namespace, artifact_dir.
"""

from __future__ import annotations

import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)

try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 120, **kw):
            if isinstance(cmd, str):
                import shlex

                cmd = shlex.split(cmd)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
            if stdout_dest is not None:
                pathlib.Path(stdout_dest).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(stdout_dest).write_text(
                    proc.stdout or proc.stderr or "", encoding="utf-8"
                )
            if check and proc.returncode != 0:
                raise RuntimeError(f"command failed: {cmd}: {proc.stderr[:500]}")
            return proc

    shell = _Shell()  # type: ignore


def _oc_base(kubeconfig, target_context):
    base = ["oc"]
    if kubeconfig:
        base += ["--kubeconfig", str(kubeconfig)]
    if target_context:
        base += ["--context", target_context]
    return base


INSTALLER_MAP = {
    "postgres": "postgresql",
    "s3": "seaweedfs",
    "elasticsearch": "elasticsearch",
    "es": "elasticsearch",
    "milvus": "milvus",
    "neo4j": "neo4j",
}


def _install_standalone(
    kubeconfig, target_context, backend, namespace, release, source_dir, artifact_dir=None
):
    art = (
        pathlib.Path(artifact_dir)
        if artifact_dir
        else pathlib.Path("forge-artifacts") / f"install-{backend}"
    )
    art.mkdir(parents=True, exist_ok=True)
    oc = _oc_base(kubeconfig, target_context)
    # ensure namespace first (idempotent)
    subprocess.run([*oc, "get", "namespace", namespace], capture_output=True, timeout=10)
    # run installer script if exists
    real = INSTALLER_MAP.get(backend, backend)
    script = pathlib.Path(source_dir) / f"hack/install-{real}.sh"
    if not script.exists():
        msg = f"No installer for enabled backend {backend}"
        (art / "install.log").write_text(msg, encoding="utf-8")
        logger.error(msg)
        return False
    # postgres requires -p; use env or dummy for e2e (not prod credential)
    import os as _os

    cmd = ["bash", str(script), "-n", namespace, "-r", release]
    if real == "postgresql":
        pwd = _os.environ.get("DCH_PG_PASSWORD") or _os.environ.get("PGPASSWORD")
        if not pwd:
            logger.error("DCH_PG_PASSWORD or PGPASSWORD must be set for postgres install")
            return False
        cmd += ["-p", pwd]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    safe_output = (
        (proc.stdout + "\n---stderr---\n" + proc.stderr).replace(pwd, "<redacted>")
        if real == "postgresql"
        else proc.stdout + "\n---stderr---\n" + proc.stderr
    )
    (art / "install.log").write_text(safe_output, encoding="utf-8")
    if proc.returncode != 0:
        logger.error("install %s failed; see sanitized install.log", backend)
        return False
    logger.info("Installed backend %s in %s", backend, namespace)
    return True


if HAS_DSL:

    @entrypoint
    def run(  # type: ignore
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        backend: str = "postgres",
        tier: str = "S",
        namespace: str = "perf-postgres",
        release: str = "perf-postgres",
        source_dir: str = "/workspace/data-connect-hub",
        artifact_dir: str | None = None,
    ):
        """Install backend <backend> tier <tier> into <namespace>."""
        return execute_tasks(locals())

    @task
    def setup_dirs(args, ctx):  # type: ignore
        base = pathlib.Path(args.artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts"))
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)
        ctx.oc = _oc_base(args.kubeconfig, args.target_context)

    @task
    def install_backend_task(args, ctx):  # type: ignore
        real = INSTALLER_MAP.get(args.backend, args.backend)
        script = pathlib.Path(args.source_dir) / f"hack/install-{real}.sh"
        if not script.exists():
            raise FileNotFoundError(f"No installer for enabled backend {args.backend}")
        cmd = ["bash", str(script), "-n", args.namespace, "-r", args.release]
        secret = None
        if real == "postgresql":
            import os as _os2

            secret = _os2.environ.get("DCH_PG_PASSWORD") or _os2.environ.get("PGPASSWORD")
            if not secret:
                raise RuntimeError("DCH_PG_PASSWORD or PGPASSWORD must be set for postgres install")
            cmd += ["-p", secret]
        result = shell.run(
            cmd,
            shell=False,
            check=False,
            timeout_seconds=180,
            log_stdout=False,
            log_stderr=False,
            handled_secretly=bool(secret),
        )
        output = result.stdout + "\n---stderr---\n" + result.stderr
        if secret:
            output = output.replace(secret, "<redacted>")
        (ctx.base / "install.log").write_text(output, encoding="utf-8")
        if result.returncode != 0:
            raise RuntimeError(f"install backend {args.backend} failed; see sanitized install.log")

else:

    def run(  # type: ignore[no-redef]
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        backend: str = "postgres",
        tier: str = "S",
        namespace: str = "perf-postgres",
        release: str = "perf-postgres",
        source_dir: str = "/workspace/data-connect-hub",
        artifact_dir: str | None = None,
    ) -> bool:
        _ = (expected_api_server, tier)
        return _install_standalone(
            kubeconfig, target_context, backend, namespace, release, source_dir, artifact_dir
        )


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Install backend")
    p.add_argument("--kubeconfig", default=None)
    p.add_argument("--target-context", default=None)
    p.add_argument("--expected-api-server", default=None)
    p.add_argument("--backend", default="postgres")
    p.add_argument("--tier", default="S")
    p.add_argument("--namespace", default="perf-postgres")
    p.add_argument("--release", default="perf-postgres")
    p.add_argument("--source-dir", required=True)
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    a = p.parse_args()
    ok = run(
        kubeconfig=a.kubeconfig,
        target_context=a.target_context,
        expected_api_server=a.expected_api_server,
        backend=a.backend,
        tier=a.tier,
        namespace=a.namespace,
        release=a.release,
        source_dir=a.source_dir,
        artifact_dir=str(a.artifact_dir) if a.artifact_dir else None,
    )  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
