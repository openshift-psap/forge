"""Preflight common — artifact dir, oc helper, DSL fallback."""

from __future__ import annotations

import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)

try:
    from projects.core.dsl import entrypoint, execute_tasks, retry, shell, task  # type: ignore

    HAS_DSL = True
except Exception:  # pragma: no cover
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def mkdir(p: str) -> None:
            pathlib.Path(p).mkdir(parents=True, exist_ok=True)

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

    shell = _Shell()  # type: ignore
    task = lambda fn: fn  # type: ignore
    entrypoint = lambda fn: fn  # type: ignore
    execute_tasks = lambda *_: None  # type: ignore
    retry = lambda *a, **k: lambda fn: fn  # type: ignore


def artifact_dir() -> pathlib.Path:
    env_dir = os.environ.get("ARTIFACT_DIR") or os.environ.get("FORGE_ARTIFACT_DIR")
    if env_dir:
        return pathlib.Path(env_dir)
    try:
        from projects.core.library import env  # type: ignore

        return pathlib.Path(env.ARTIFACT_DIR)
    except Exception:
        return pathlib.Path("forge-artifacts") / "preflight"


def run_oc(*args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(["oc", *args], capture_output=True, text=True, timeout=timeout)
