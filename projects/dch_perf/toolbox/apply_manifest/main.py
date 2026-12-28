#!/usr/bin/env python3
"""Apply a Kustomize overlay or plain manifest — one simple toolbox task.

  oc --kubeconfig /path --context <ctx> apply -k <manifest> --validate=true

Params tell the operation; artifact captures apply.log.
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
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 30, **kw):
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

        @staticmethod
        def mkdir(p: str) -> None:
            pathlib.Path(p).mkdir(parents=True, exist_ok=True)

    shell = _Shell()  # type: ignore


def _oc_base(kubeconfig, target_context):
    base = ["oc"]
    if kubeconfig:
        base += ["--kubeconfig", str(kubeconfig)]
    if target_context:
        base += ["--context", target_context]
    return base


def _apply_standalone(kubeconfig, target_context, expected_api_server, manifest, artifact_dir=None):
    oc = _oc_base(kubeconfig, target_context)
    _verify_api_server(oc, expected_api_server)
    art = (
        pathlib.Path(artifact_dir)
        if artifact_dir
        else pathlib.Path("forge-artifacts") / "apply_manifest"
    )
    art.mkdir(parents=True, exist_ok=True)
    manifest = pathlib.Path(manifest)
    if manifest.is_dir():
        cmd = [*oc, "apply", "-k", str(manifest), "--validate=true"]
    else:
        cmd = [*oc, "apply", "-f", str(manifest), "--validate=true"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    (art / "apply.log").write_text(proc.stdout + "\n---stderr---\n" + proc.stderr, encoding="utf-8")
    if proc.returncode != 0:
        logger.error("apply failed: %s", proc.stderr[:500])
        return False
    logger.info("Applied %s", manifest)
    return True


if HAS_DSL:

    @entrypoint
    def run(  # type: ignore
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        manifest: str = "config/base",
        artifact_dir: str | None = None,
    ):
        """Apply kustomize overlay at <manifest> to target cluster."""
        return execute_tasks(locals())

    @task
    def setup_dirs(args, ctx):  # type: ignore
        base = pathlib.Path(args.artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts"))
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)
        ctx.oc = _oc_base(args.kubeconfig, args.target_context)
        _verify_api_server(ctx.oc, args.expected_api_server)

    @task
    def apply_kustomize(args, ctx):  # type: ignore
        mp = pathlib.Path(args.manifest)
        if mp.is_dir():
            cmd = [*ctx.oc, "apply", "-k", str(mp), "--validate=true"]
        else:
            cmd = [*ctx.oc, "apply", "-f", str(mp), "--validate=true"]
        shell.run(cmd, shell=False, stdout_dest=ctx.base / "apply.log")

else:

    def run(  # type: ignore[no-redef]
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        manifest: str = "config/base",
        artifact_dir: str | None = None,
    ) -> bool:
        return _apply_standalone(
            kubeconfig, target_context, expected_api_server, manifest, artifact_dir
        )


def _verify_api_server(oc: list[str], expected_api_server: str | None) -> None:
    if not expected_api_server or not expected_api_server.startswith("https://"):
        raise ValueError("expected_api_server is required and must use https://")
    proc = subprocess.run(
        [*oc, "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    actual = proc.stdout.strip().strip("'\"")
    if proc.returncode != 0 or not actual:
        raise RuntimeError("could not verify the selected cluster API server")
    if actual != expected_api_server:
        raise RuntimeError("selected cluster API server does not match expected_api_server")


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Apply manifest")
    p.add_argument("--kubeconfig", default=None)
    p.add_argument("--target-context", default=None)
    p.add_argument("--expected-api-server", default=None)
    p.add_argument("--manifest", default="config/base")
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    a = p.parse_args()
    ok = run(
        kubeconfig=a.kubeconfig,
        target_context=a.target_context,
        expected_api_server=a.expected_api_server,
        manifest=a.manifest,
        artifact_dir=str(a.artifact_dir) if a.artifact_dir else None,
    )  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
