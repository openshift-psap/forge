#!/usr/bin/env python3
"""Create the DCH fixture records without logging or persisting the bearer token."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import pathlib
import socket
import subprocess
import sys
import time

logger = logging.getLogger(__name__)

try:
    from projects.core.dsl import entrypoint, execute_tasks, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False


def _oc_base(kubeconfig: str | None, target_context: str | None) -> list[str]:
    cmd = ["oc"]
    if kubeconfig:
        cmd += ["--kubeconfig", kubeconfig]
    if target_context:
        cmd += ["--context", target_context]
    return cmd


def _verify_target(oc: list[str], expected_api_server: str | None) -> None:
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


def _port_forward(
    oc: list[str], namespace: str, service: str, remote_port: int
) -> tuple[subprocess.Popen, int]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        local_port = probe.getsockname()[1]
    proc = subprocess.Popen(
        [
            *oc,
            "-n",
            namespace,
            "port-forward",
            f"service/{service}",
            f"{local_port}:{remote_port}",
            "--address=127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("could not start the DCH REST port-forward")
        try:
            with socket.create_connection(("127.0.0.1", local_port), timeout=0.2):
                return proc, local_port
        except OSError:
            time.sleep(0.1)
    proc.terminate()
    proc.wait(timeout=5)
    raise TimeoutError("timed out waiting for the DCH REST port-forward")


def _run_fixtures(
    *,
    kubeconfig: str | None,
    target_context: str | None,
    expected_api_server: str | None,
    endpoint: str,
    namespace: str,
    service_account: str,
    source_dir: str,
    artifact_dir: pathlib.Path,
    insecure: bool,
) -> bool:
    oc = _oc_base(kubeconfig, target_context)
    _verify_target(oc, expected_api_server)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    token_result = subprocess.run(
        [*oc, "create", "token", service_account, "-n", namespace, "--duration=24h"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if token_result.returncode != 0 or not token_result.stdout.strip():
        raise RuntimeError("could not mint the DCH test ServiceAccount token")
    token = token_result.stdout.strip()

    forward, local_port = _port_forward(oc, namespace, "dch-rest-service", 8443)
    stdout = io.StringIO()
    stderr = io.StringIO()
    source = pathlib.Path(source_dir).resolve()
    sys.path.insert(0, str(source / "sdk" / "python" / "src"))
    sys.path.insert(0, str(source))
    try:
        from perf.fixtures import main as fixture_main

        args = [
            "--endpoint",
            f"https://127.0.0.1:{local_port}",
            "--tenant",
            namespace,
            "--token",
            token,
            "--out",
            str(artifact_dir / "connections.json"),
        ]
        if insecure:
            args.append("--insecure")
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = fixture_main(args)
        output = (stdout.getvalue() + "\n---stderr---\n" + stderr.getvalue()).replace(
            token, "<redacted>"
        )
        (artifact_dir / "fixtures.log").write_text(output, encoding="utf-8")
        if result != 0:
            logger.error("DCH fixture setup failed; see sanitized fixtures.log")
            return False
        logger.info(
            "DCH connection fixtures provisioned; credentials were not written to artifacts"
        )
        return True
    except Exception as exc:
        output = (stdout.getvalue() + "\n---stderr---\n" + stderr.getvalue()).replace(
            token, "<redacted>"
        )
        (artifact_dir / "fixtures.log").write_text(output, encoding="utf-8")
        raise RuntimeError("DCH fixture setup failed; see sanitized fixtures.log") from exc
    finally:
        sys.path.remove(str(source))
        sys.path.remove(str(source / "sdk" / "python" / "src"))
        forward.terminate()
        try:
            forward.wait(timeout=5)
        except subprocess.TimeoutExpired:
            forward.kill()
            forward.wait(timeout=5)


if HAS_DSL:

    @entrypoint
    def run(
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        endpoint: str = "dch-rest-service.opendatahub.svc:8443",
        namespace: str = "opendatahub",
        service_account: str = "dch-perf-user",
        source_dir: str,
        insecure: bool = True,
        artifact_dir: str | None = None,
    ):
        return execute_tasks(locals())

    @task
    def setup_dirs(args, ctx):
        base = pathlib.Path(args.artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts"))
        ctx.base = base / "artifacts"
        ctx.base.mkdir(parents=True, exist_ok=True)

    @task
    def provision(args, ctx):
        if not _run_fixtures(
            kubeconfig=args.kubeconfig,
            target_context=args.target_context,
            expected_api_server=args.expected_api_server,
            endpoint=args.endpoint,
            namespace=args.namespace,
            service_account=args.service_account,
            source_dir=args.source_dir,
            artifact_dir=ctx.base,
            insecure=args.insecure,
        ):
            raise RuntimeError("DCH fixture setup failed")

else:

    def run(
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        endpoint: str = "dch-rest-service.opendatahub.svc:8443",
        namespace: str = "opendatahub",
        service_account: str = "dch-perf-user",
        source_dir: str = "",
        insecure: bool = True,
        artifact_dir: str | None = None,
    ) -> bool:
        base = (
            pathlib.Path(artifact_dir)
            if artifact_dir
            else pathlib.Path("forge-artifacts/provision_fixtures")
        )
        return _run_fixtures(
            kubeconfig=kubeconfig,
            target_context=target_context,
            expected_api_server=expected_api_server,
            endpoint=endpoint,
            namespace=namespace,
            service_account=service_account,
            source_dir=source_dir,
            artifact_dir=base,
            insecure=insecure,
        )
