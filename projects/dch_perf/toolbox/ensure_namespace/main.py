#!/usr/bin/env python3
"""Ensure a Kubernetes Namespace exists — one simple toolbox task.

Forge methodology: a Toolbox @task does one simple thing.
This toolbox ensures a single Namespace exists, nothing else.

  oc --kubeconfig /path --context <ctx> get namespace <name>
  oc --kubeconfig /path --context <ctx> create namespace <name>

Params tell the operation; failure tells what broke (cluster unreachable,
namespace not creatable, bad kubeconfig).
"""

from __future__ import annotations

import logging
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
    task = lambda fn: fn  # type: ignore
    entrypoint = lambda fn: fn  # type: ignore
    execute_tasks = lambda *_: None  # type: ignore


def _oc_base(kubeconfig: pathlib.Path | str | None, target_context: str | None) -> list[str]:
    base = ["oc"]
    if kubeconfig:
        base += ["--kubeconfig", str(kubeconfig)]
    if target_context:
        base += ["--context", target_context]
    return base


def _ensure_namespace_standalone(
    kubeconfig: pathlib.Path | str | None,
    target_context: str | None,
    namespace: str,
    artifact_dir: pathlib.Path | None = None,
) -> bool:
    oc = _oc_base(kubeconfig, target_context)
    art = (
        pathlib.Path(artifact_dir)
        if artifact_dir
        else pathlib.Path("forge-artifacts") / "ensure_namespace"
    )
    art.mkdir(parents=True, exist_ok=True)
    # get
    proc = subprocess.run(
        [*oc, "get", "namespace", namespace, "-o", "name"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    (art / f"get-ns-{namespace}.txt").write_text(proc.stdout or proc.stderr, encoding="utf-8")
    if proc.returncode == 0:
        logger.info("Namespace %s exists", namespace)
        return True
    # create
    proc = subprocess.run(
        [*oc, "create", "namespace", namespace], capture_output=True, text=True, timeout=15
    )
    (art / f"create-ns-{namespace}.txt").write_text(proc.stdout or proc.stderr, encoding="utf-8")
    if proc.returncode != 0:
        logger.error("Failed to create namespace %s: %s", namespace, proc.stderr[:400])
        return False
    logger.info("Namespace %s created", namespace)
    return True


if HAS_DSL:

    @entrypoint
    def run(  # type: ignore
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        artifact_dir: str | None = None,
    ):
        """Ensure namespace <namespace> exists on target cluster."""
        return execute_tasks(locals())

    @task
    def check_target(args, ctx):  # type: ignore
        if args.kubeconfig and not pathlib.Path(args.kubeconfig).is_absolute():
            raise ValueError(f"kubeconfig must be absolute: {args.kubeconfig}")
        if args.expected_api_server and not args.expected_api_server.startswith("https://"):
            raise ValueError(f"expected_api_server must be https://: {args.expected_api_server}")
        ctx.oc = _oc_base(args.kubeconfig, args.target_context)

    @task
    def setup_dirs(args, ctx):  # type: ignore
        from projects.core.library import env  # type: ignore

        base = (
            pathlib.Path(args.artifact_dir) if args.artifact_dir else pathlib.Path(env.ARTIFACT_DIR)
        )
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)

    @task
    def ensure_namespace_task(args, ctx):  # type: ignore
        ns = args.namespace
        try:
            shell.run(
                [*ctx.oc, "get", "namespace", ns, "-o", "name"],
                stdout_dest=ctx.base / f"get-ns-{ns}.txt",
            )
            ctx.result = f"namespace {ns} exists"
        except Exception:
            shell.run(
                [*ctx.oc, "create", "namespace", ns], stdout_dest=ctx.base / f"create-ns-{ns}.txt"
            )
            ctx.result = f"namespace {ns} created"

else:

    def run(  # type: ignore[no-redef]
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        artifact_dir: str | None = None,
    ) -> bool:
        _ = expected_api_server
        return _ensure_namespace_standalone(
            kubeconfig,
            target_context,
            namespace,
            pathlib.Path(artifact_dir) if artifact_dir else None,
        )


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Ensure Namespace exists")
    p.add_argument("--kubeconfig", default=None)
    p.add_argument("--target-context", default=None)
    p.add_argument("--expected-api-server", default=None)
    p.add_argument("--namespace", default="opendatahub")
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    a = p.parse_args()
    ok = run(
        kubeconfig=a.kubeconfig,
        target_context=a.target_context,
        expected_api_server=a.expected_api_server,
        namespace=a.namespace,
        artifact_dir=str(a.artifact_dir) if a.artifact_dir else None,
    )  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
