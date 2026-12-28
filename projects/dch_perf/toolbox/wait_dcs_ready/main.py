#!/usr/bin/env python3
"""Wait for DataConnectService Ready — one simple toolbox task.

  oc --kubeconfig /path --context <ctx> -n <namespace> wait dataconnectservice/<name> --for=condition=Ready --timeout=<s>
  oc ... get pods -o wide (on failure)

Params are explicit; timeout is bounded.
"""

from __future__ import annotations

import logging
import json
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


def _managed_deployment_names(oc, namespace, name, artifact_dir):
    """Find only deployments owned by this DataConnectService."""
    dcs = subprocess.run(
        [*oc, "-n", namespace, "get", f"dataconnectservice/{name}", "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if dcs.returncode != 0:
        raise RuntimeError(f"could not read DataConnectService {namespace}/{name}")
    try:
        owner_uid = json.loads(dcs.stdout).get("metadata", {}).get("uid")
    except json.JSONDecodeError as exc:
        raise RuntimeError("could not parse DataConnectService metadata") from exc
    if not owner_uid:
        raise RuntimeError("DataConnectService metadata has no UID")

    deployments = subprocess.run(
        [
            *oc,
            "-n",
            namespace,
            "get",
            "deployments",
            "-l",
            "dataconnecthub.opendatahub.io/managed-by=dataconnectservice",
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if deployments.returncode != 0:
        raise RuntimeError(f"could not list DCH deployments in namespace {namespace}")
    try:
        items = json.loads(deployments.stdout).get("items", [])
    except json.JSONDecodeError as exc:
        raise RuntimeError("could not parse DCH deployment metadata") from exc

    names = sorted(
        item.get("metadata", {}).get("name")
        for item in items
        if owner_uid
        in [
            ref.get("uid")
            for ref in item.get("metadata", {}).get("ownerReferences", [])
        ]
    )
    if not names:
        raise RuntimeError(f"no deployments owned by DataConnectService {namespace}/{name}")
    artifact_dir = pathlib.Path(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "managed-deployments.json").write_text(
        json.dumps({"namespace": namespace, "dcs": name, "deployments": names}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    return names


def _wait_standalone(kubeconfig, target_context, namespace, name, timeout, artifact_dir=None):
    oc = _oc_base(kubeconfig, target_context)
    art = (
        pathlib.Path(artifact_dir)
        if artifact_dir
        else pathlib.Path("forge-artifacts") / "wait_dcs_ready"
    )
    art.mkdir(parents=True, exist_ok=True)
    # Use the API server's bounded wait so this phase has one clear result.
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
    if proc.returncode != 0:
        pods = subprocess.run(
            [*oc, "-n", namespace, "get", "pods", "-o", "wide"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        (art / f"pods-{namespace}.txt").write_text(pods.stdout or pods.stderr, encoding="utf-8")
        logger.error("DataConnectService %s did not become Ready in %ss", name, timeout)
        return False

    try:
        deployments = _managed_deployment_names(oc, namespace, name, art)
    except RuntimeError as exc:
        logger.error("could not identify DCH service deployments: %s", exc)
        return False

    for deployment in deployments:
        rollout = subprocess.run(
            [
                *oc,
                "-n",
                namespace,
                "rollout",
                "status",
                f"deployment/{deployment}",
                "--timeout=300s",
            ],
            capture_output=True,
            text=True,
            timeout=310,
        )
        (art / f"rollout-{deployment}.txt").write_text(
            rollout.stdout + "\n---stderr---\n" + rollout.stderr,
            encoding="utf-8",
        )
        if rollout.returncode != 0:
            logger.error("deployment %s did not become ready", deployment)
            return False
    logger.info("DataConnectService %s and DCH service deployments are Ready", name)
    return True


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
        base = pathlib.Path(args.artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts"))
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)
        ctx.oc = _oc_base(args.kubeconfig, args.target_context)
        _verify_api_server(ctx.oc, args.expected_api_server)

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
            shell=False,
            stdout_dest=ctx.base / "wait.log",
        )

    @task
    def rollout_status(args, ctx):  # type: ignore
        deployments = _managed_deployment_names(ctx.oc, args.namespace, args.name, ctx.base)
        for deployment in deployments:
            shell.run(
                [
                    *ctx.oc,
                    "-n",
                    args.namespace,
                    "rollout",
                    "status",
                    f"deployment/{deployment}",
                    "--timeout=300s",
                ],
                shell=False,
                stdout_dest=ctx.base / f"rollout-{deployment}.txt",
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
        _verify_api_server(_oc_base(kubeconfig, target_context), expected_api_server)
        return _wait_standalone(kubeconfig, target_context, namespace, name, timeout, artifact_dir)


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
