#!/usr/bin/env python3
"""Verify DCH health (rest + flight) — one simple toolbox task.

  pytest e2e/tests/test_rest_health.py e2e/tests/test_flight_health.py -x -q

Params: kubeconfig, target_context, artifact_dir.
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
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 60, **kw):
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
    task = lambda fn: fn  # type: ignore
    entrypoint = lambda fn: fn  # type: ignore
    execute_tasks = lambda *_: None  # type: ignore


def _verify_standalone(artifact_dir=None) -> bool:
    art = (
        pathlib.Path(artifact_dir)
        if artifact_dir
        else pathlib.Path("forge-artifacts") / "verify_dch"
    )
    art.mkdir(parents=True, exist_ok=True)
    ok = True
    for suite in [
        ["pytest", "e2e/tests/test_rest_health.py", "-x", "-q"],
        ["pytest", "e2e/tests/test_flight_health.py", "-x", "-q"],
    ]:
        proc = subprocess.run(suite, capture_output=True, text=True, timeout=60)
        (art / f"{suite[1].split('/')[-1]}.log").write_text(
            proc.stdout + "\n---stderr---\n" + proc.stderr, encoding="utf-8"
        )
        if proc.returncode != 0:
            logger.warning("%s failed", suite[1])
            ok = False
    return ok


if HAS_DSL:

    @entrypoint
    def run(  # type: ignore
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        artifact_dir: str | None = None,
    ):
        """Run DCH health probes (rest + flight)."""
        return execute_tasks(locals())

    @task
    def setup_dirs(args, ctx):  # type: ignore
        from projects.core.library import env  # type: ignore

        base = (
            pathlib.Path(args.artifact_dir) if args.artifact_dir else pathlib.Path(env.ARTIFACT_DIR)
        )
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)

    @task
    def rest_health(args, ctx):  # type: ignore
        shell.run(
            ["pytest", "e2e/tests/test_rest_health.py", "-x", "-q"],
            stdout_dest=ctx.base / "test_rest_health.log",
        )

    @task
    def flight_health(args, ctx):  # type: ignore
        shell.run(
            ["pytest", "e2e/tests/test_flight_health.py", "-x", "-q"],
            stdout_dest=ctx.base / "test_flight_health.log",
        )

else:

    def run(  # type: ignore[no-redef]
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        artifact_dir: str | None = None,
    ) -> bool:
        _ = (kubeconfig, target_context, expected_api_server)
        return _verify_standalone(artifact_dir)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Verify DCH health")
    p.add_argument("--kubeconfig", default=None)
    p.add_argument("--target-context", default=None)
    p.add_argument("--expected-api-server", default=None)
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    a = p.parse_args()
    ok = run(
        kubeconfig=a.kubeconfig,
        target_context=a.target_context,
        expected_api_server=a.expected_api_server,
        artifact_dir=str(a.artifact_dir) if a.artifact_dir else None,
    )  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
