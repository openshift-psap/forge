#!/usr/bin/env python3
"""Create a namespace and mark it for cleanup by the creating CI run."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)

RUN_LABEL = "dch.openshift-psap.org/run-id"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"

try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 30, **kw):
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
            if stdout_dest is not None:
                pathlib.Path(stdout_dest).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(stdout_dest).write_text(
                    proc.stdout or proc.stderr or "", encoding="utf-8"
                )
            if check and proc.returncode != 0:
                raise RuntimeError(f"namespace command failed: {proc.stderr[:400]}")
            return proc

        @staticmethod
        def mkdir(p: str) -> None:
            pathlib.Path(p).mkdir(parents=True, exist_ok=True)

    shell = _Shell()  # type: ignore


def _oc_base(kubeconfig: pathlib.Path | str | None, target_context: str | None) -> list[str]:
    base = ["oc"]
    if kubeconfig:
        base += ["--kubeconfig", str(kubeconfig)]
    if target_context:
        base += ["--context", target_context]
    return base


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


def _read_existing_namespace(oc: list[str], namespace: str) -> dict | None:
    proc = subprocess.run(
        [*oc, "get", "namespace", namespace, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode == 0:
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"could not parse namespace metadata for {namespace}") from exc
    if "not found" in proc.stderr.lower():
        return None
    raise RuntimeError(f"could not inspect namespace {namespace}: {proc.stderr[:400]}")


def _ensure_namespace(
    oc: list[str],
    namespace: str,
    owner_run_id: str | None,
    allow_existing: bool,
    stdout_dest: pathlib.Path | None = None,
) -> bool:
    existing = _read_existing_namespace(oc, namespace)
    if existing is not None:
        labels = (existing.get("metadata") or {}).get("labels") or {}
        owned = bool(owner_run_id) and labels.get(RUN_LABEL) == owner_run_id
        if not allow_existing and not owned:
            logger.error(
                "Refusing to use existing namespace %s without this run's owner label", namespace
            )
            return False
        logger.info(
            "Namespace %s exists%s", namespace, " and is owned by this run" if owned else ""
        )
        return True

    labels = {MANAGED_BY_LABEL: "forge"}
    if owner_run_id:
        labels[RUN_LABEL] = owner_run_id
        labels["app.kubernetes.io/part-of"] = "dch-perf"
    manifest = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": namespace, "labels": labels},
    }
    proc = subprocess.run(
        [*oc, "create", "-f", "-"],
        input=json.dumps(manifest),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if stdout_dest is not None:
        stdout_dest.parent.mkdir(parents=True, exist_ok=True)
        stdout_dest.write_text(proc.stdout or proc.stderr, encoding="utf-8")
    if proc.returncode != 0:
        logger.error("Failed to create namespace %s: %s", namespace, proc.stderr[:400])
        return False
    logger.info("Namespace %s created and marked for run-scoped cleanup", namespace)
    return True


def _ensure_namespace_standalone(
    kubeconfig: pathlib.Path | str | None,
    target_context: str | None,
    expected_api_server: str | None,
    namespace: str,
    owner_run_id: str | None,
    allow_existing: bool,
    artifact_dir: pathlib.Path | None = None,
) -> bool:
    oc = _oc_base(kubeconfig, target_context)
    _verify_api_server(oc, expected_api_server)
    art = artifact_dir or pathlib.Path("forge-artifacts") / "ensure_namespace"
    art.mkdir(parents=True, exist_ok=True)
    return _ensure_namespace(
        oc,
        namespace,
        owner_run_id,
        allow_existing,
        art / f"namespace-{namespace}.txt",
    )


if HAS_DSL:

    @entrypoint
    def run(
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        owner_run_id: str | None = None,
        allow_existing: bool = True,
        artifact_dir: str | None = None,
    ):
        """Create the namespace if needed and label only namespaces created here."""
        return execute_tasks(locals())

    @task
    def check_target(args, ctx):
        if args.kubeconfig and not pathlib.Path(args.kubeconfig).is_absolute():
            raise ValueError(f"kubeconfig must be absolute: {args.kubeconfig}")
        ctx.oc = _oc_base(args.kubeconfig, args.target_context)
        _verify_api_server(ctx.oc, args.expected_api_server)

    @task
    def setup_dirs(args, ctx):
        base = pathlib.Path(args.artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts"))
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)

    @task
    def ensure_namespace_task(args, ctx):
        if not _ensure_namespace(
            ctx.oc,
            args.namespace,
            args.owner_run_id,
            args.allow_existing,
            ctx.base / f"namespace-{args.namespace}.txt",
        ):
            raise RuntimeError(f"could not safely ensure namespace {args.namespace}")
        return f"namespace {args.namespace} is ready"

else:

    def run(
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        owner_run_id: str | None = None,
        allow_existing: bool = True,
        artifact_dir: str | None = None,
    ) -> bool:
        return _ensure_namespace_standalone(
            kubeconfig,
            target_context,
            expected_api_server,
            namespace,
            owner_run_id,
            allow_existing,
            pathlib.Path(artifact_dir) if artifact_dir else None,
        )


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Ensure a Namespace exists")
    parser.add_argument("--kubeconfig", default=None)
    parser.add_argument("--target-context", default=None)
    parser.add_argument("--expected-api-server", default=None)
    parser.add_argument("--namespace", default="opendatahub")
    parser.add_argument("--owner-run-id", default=None)
    parser.add_argument("--no-allow-existing", dest="allow_existing", action="store_false")
    parser.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    args = parser.parse_args()
    ok = run(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        namespace=args.namespace,
        owner_run_id=args.owner_run_id,
        allow_existing=args.allow_existing,
        artifact_dir=str(args.artifact_dir) if args.artifact_dir else None,
    )
    raise SystemExit(0 if ok else 1)
