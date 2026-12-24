"""Capture MLflow benchmark logs before the disposable stack is removed."""

import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.infra import CONTROLLER, OWNER, get_mlflow_deployment

logger = logging.getLogger(__name__)
SENSITIVE = re.compile(
    r"authorization|bearer\s|password|access.key|secret.key|token[=:]|cookie|://[^/\s]+@|x-amz-signature",
    re.IGNORECASE,
)


@entrypoint
def run(
    *, namespace: str = "mlflow-perf-testing", mode: str = "auto", since_time: str = ""
) -> Path:
    """Collect pod logs, workload state and events without changing the cluster.

    Args:
        namespace: Namespace containing PostgreSQL and SeaweedFS.
        mode: auto, rhoai, standalone or upstream. Auto detects the installed platform.
        since_time: Optional ISO 8601 log start time with timezone.
    """
    return execute_tasks(locals()).artifact_dir


@task
def prepare_capture(args, ctx):
    """Resolve namespaces even if the tracking server failed to start."""
    project = oc_get_json("namespace", name=args.namespace, ignore_not_found=True)
    detected = project["metadata"].get("labels", {}).get(OWNER) if project else None
    if detected and args.mode not in ("auto", detected):
        raise ValueError(f"Namespace {args.namespace} belongs to {detected}")
    mode = detected if args.mode == "auto" and detected else args.mode
    deployment = get_mlflow_deployment(CONTROLLER) if mode == "auto" else None
    ctx.backend = backend_for_mode(mode, args.namespace, deployment=deployment)
    ctx.applications = ctx.backend.applications_namespace
    ctx.window = ["--tail=50000"]
    if args.since_time:
        start = datetime.fromisoformat(args.since_time.replace("Z", "+00:00"))
        if start.tzinfo is None:
            raise ValueError("--since-time requires a timezone")
        ctx.window = [f"--since-time={start.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}"]
    return f"Collecting logs from {args.namespace} and {ctx.applications}"


def _save(path, *command, mlflow_only=False):
    result = oc(*command, check=False, log_stdout=False, log_stderr=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    if result.returncode:
        logger.warning("Could not capture %s (oc exit %s)", path.name, result.returncode)
        path.write_text(f"Unavailable (oc exit {result.returncode})\n", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8") as output:
        for line in result.stdout.splitlines():
            if mlflow_only and "mlflow" not in line.lower():
                continue
            output.write(("[redacted]" if SENSITIVE.search(line) else line) + "\n")


def _capture_pods(args, ctx, namespace, selector):
    pods = oc_get_json("pods", namespace=namespace, selector=selector, ignore_not_found=True)
    for pod in (pods or {}).get("items", []):
        name = pod["metadata"]["name"]
        output = args.artifact_dir / "pod_logs" / namespace
        restarted = {
            c["name"]
            for c in pod.get("status", {}).get("containerStatuses", [])
            if c.get("restartCount")
        }
        for container in pod["spec"]["containers"]:
            cname = container["name"]
            cmd = ["logs", "-n", namespace, name, "-c", cname, *ctx.window]
            _save(output / f"{name}_{cname}.log", *cmd)
            if cname in restarted:
                _save(output / f"{name}_{cname}_previous.log", *cmd, "--previous")


@task
def capture_workloads(args, ctx):
    """Collect storage, bucket initialization, tracking server, proxy and operator logs."""
    workloads = [
        (args.namespace, "app in (postgresql,seaweedfs,seaweedfs-init,collector,k6)"),
        (ctx.applications, "app=mlflow"),
    ]
    if ctx.backend.operator_managed:
        workloads.append((ctx.applications, "app.kubernetes.io/name=mlflow-operator"))
    for namespace, selector in workloads:
        _capture_pods(args, ctx, namespace, selector)
        output = args.artifact_dir / "kubernetes_diagnostics" / namespace
        prefix = selector.split("=")[-1] if "=" in selector else "storage"
        flags = ["-n", namespace, "-l", selector]
        _save(output / f"{prefix}-pods.txt", "get", "pods", *flags, "-o", "wide")
        _save(output / f"{prefix}-describe.txt", "describe", "pods", *flags)
    return "Captured workload logs and pod diagnostics"


@task
def capture_diagnostics(args, ctx):
    """Capture Kubernetes events, storage claims and deployment conditions."""
    output = args.artifact_dir / "kubernetes_diagnostics"
    for ns in (args.namespace, ctx.applications):
        _save(
            output / ns / "events.txt",
            "get",
            "events",
            "-n",
            ns,
            "--sort-by=.lastTimestamp",
            mlflow_only=ns == ctx.applications,
        )
    for name in ("postgresql", "seaweedfs"):
        for kind in ("deployment", "pvc"):
            _save(
                output / args.namespace / f"{name}-{kind}.txt",
                "describe",
                kind,
                name,
                "-n",
                args.namespace,
            )
    _save(
        output / ctx.applications / "mlflow-deployment.txt",
        "describe",
        "deployment",
        "mlflow",
        "-n",
        ctx.applications,
    )
    for kind, name in (("deployment", "collector"), ("job", "k6")):
        _save(
            output / args.namespace / f"{name}-{kind}.txt",
            "describe",
            kind,
            name,
            "-n",
            args.namespace,
        )
    return "Captured Kubernetes diagnostics"


@task
def capture_gateway_logs(args, ctx):
    """Keep only MLflow-related gateway and authentication lines on RHOAI."""
    if not ctx.backend.gateway_managed:
        return "Standalone deployment has no RHOAI gateway dependency"
    for name in ("data-science-gateway-data-science-gateway-class", "kube-auth-proxy"):
        _save(
            args.artifact_dir / "gateway_logs" / f"{name}.log",
            "logs",
            "-n",
            "openshift-ingress",
            f"deployment/{name}",
            *ctx.window,
            mlflow_only=True,
        )
    return "Captured RHOAI gateway logs"


if __name__ == "__main__":
    run.main()
