#!/usr/bin/env python3
"""Wait for DataConnectService Ready — one simple toolbox task.

  oc --kubeconfig /path --context <ctx> -n <namespace> wait dataconnectservice/<name> --for=condition=Ready --timeout=<s>
  oc ... get pods -o wide (on failure)

Params are explicit; timeout is bounded.
"""

from __future__ import annotations

import logging
import pathlib
import subprocess
import time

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


def _oc_base(kubeconfig, target_context):
    base = ["oc"]
    if kubeconfig:
        base += ["--kubeconfig", str(kubeconfig)]
    if target_context:
        base += ["--context", target_context]
    return base


def _wait_standalone(kubeconfig, target_context, namespace, name, timeout, artifact_dir=None):
    oc = _oc_base(kubeconfig, target_context)
    art = (
        pathlib.Path(artifact_dir)
        if artifact_dir
        else pathlib.Path("forge-artifacts") / "wait_dcs_ready"
    )
    art.mkdir(parents=True, exist_ok=True)
    # primary: oc wait
    proc = subprocess.run(
        [
            *oc,
            "-n",
            namespace,
            "wait",
            f"dataconnectservice/{name}",
            "--for=condition=Ready",
            f"--timeout={timeout}s",
        ],
        capture_output=True,
        text=True,
        timeout=timeout + 30,
    )
    (art / "wait.log").write_text(proc.stdout + "\n---stderr---\n" + proc.stderr, encoding="utf-8")
    if proc.returncode == 0:
        logger.info("DataConnectService %s Ready", name)
        return True
    # fallback poll with Degraded fast-fail
    deadline = time.time() + timeout
    while time.time() < deadline:
        deg = subprocess.run(
            [
                *oc,
                "-n",
                namespace,
                "get",
                f"dataconnectservice/{name}",
                "-o",
                "jsonpath={.status.conditions[?(@.type=='Degraded')].status}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if deg.stdout.strip() == "True":
            logger.error("Degraded == True — failing fast")
            break
        ready = subprocess.run(
            [
                *oc,
                "-n",
                namespace,
                "get",
                f"dataconnectservice/{name}",
                "-o",
                "jsonpath={.status.conditions[?(@.type=='Ready')].status}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if ready.stdout.strip() == "True":
            logger.info("DataConnectService %s Ready (poll)", name)
            return True
        time.sleep(5)
    # dump pods
    for ns in [namespace]:
        p = subprocess.run(
            [*oc, "-n", ns, "get", "pods", "-o", "wide"], capture_output=True, text=True, timeout=15
        )
        (art / f"pods-{ns}.txt").write_text(p.stdout or p.stderr, encoding="utf-8")
    logger.error("DCS %s not Ready in %ss", name, timeout)
    return False


if HAS_DSL:

    @entrypoint
    def run(  # type: ignore
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        name: str = "default-dataconnectservice",
        timeout: int = 300,
        artifact_dir: str | None = None,
    ):
        """Wait for DataConnectService <name> in <namespace> to be Ready."""
        return execute_tasks(locals())

    @task
    def setup_dirs(args, ctx):  # type: ignore
        from projects.core.library import env  # type: ignore

        base = (
            pathlib.Path(args.artifact_dir) if args.artifact_dir else pathlib.Path(env.ARTIFACT_DIR)
        )
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)
        ctx.oc = _oc_base(args.kubeconfig, args.target_context)

    @task
    def wait_dcs(args, ctx):  # type: ignore
        shell.run(
            [
                *ctx.oc,
                "-n",
                args.namespace,
                "wait",
                f"dataconnectservice/{args.name}",
                "--for=condition=Ready",
                f"--timeout={args.timeout}s",
            ],
            stdout_dest=ctx.base / "wait.log",
        )

    @task
    def rollout_status(args, ctx):  # type: ignore
        for dep in ["dch-flight-service", "dch-rest-service"]:
            try:
                shell.run(
                    [
                        *ctx.oc,
                        "-n",
                        args.namespace,
                        "rollout",
                        "status",
                        f"deploy/{dep}",
                        "--timeout=120s",
                    ],
                    stdout_dest=ctx.base / f"rollout-{dep}.txt",
                )
            except Exception:
                shell.run(
                    [*ctx.oc, "-n", args.namespace, "get", "pods", "-o", "wide"],
                    stdout_dest=ctx.base / f"pods-{args.namespace}.txt",
                    check=False,
                )

else:

    def run(  # type: ignore[no-redef]
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        name: str = "default-dataconnectservice",
        timeout: int = 300,
        artifact_dir: str | None = None,
    ) -> bool:
        _ = expected_api_server
        return _wait_standalone(kubeconfig, target_context, namespace, name, timeout, artifact_dir)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Wait DCS Ready")
    p.add_argument("--kubeconfig", default=None)
    p.add_argument("--target-context", default=None)
    p.add_argument("--expected-api-server", default=None)
    p.add_argument("--namespace", default="opendatahub")
    p.add_argument("--name", default="default-dataconnectservice")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    a = p.parse_args()
    ok = run(
        kubeconfig=a.kubeconfig,
        target_context=a.target_context,
        expected_api_server=a.expected_api_server,
        namespace=a.namespace,
        name=a.name,
        timeout=a.timeout,
        artifact_dir=str(a.artifact_dir) if a.artifact_dir else None,
    )  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
