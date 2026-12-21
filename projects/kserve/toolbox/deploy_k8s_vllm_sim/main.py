from __future__ import annotations

import logging
import re

from projects.core.dsl import (
    always,
    entrypoint,
    execute_tasks,
    retry,
    task,
)
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.kserve.toolbox.deploy_k8s_vllm_sim import manifests, retain

logger = logging.getLogger("TOOLBOX")

SIM_IMAGE = "ghcr.io/llm-d/llm-d-inference-sim:latest"

# The public entrypoint and the offline preview share one set of simulator defaults.
DEFAULTS = {
    "port": 8000,
    "replicas": 1,
    "served_model_names": None,
    "max_num_seqs": 2048,
    "max_model_len": 8192,
    "time_to_first_token": "800ms",
    "mode": "random",
}


def _validate_inputs(name, namespace, image, time_to_first_token, inter_token_latency, mode):
    for field, value in (("name", name), ("namespace", namespace)):
        if not isinstance(value, str) or not re.fullmatch(
            r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", value
        ):
            raise ValueError(f"Invalid simulator {field}: expected a DNS label")

    # Reject YAML escapes and line breaks before replace mode deletes any resources.
    for field, value in (
        ("image", image),
        ("time_to_first_token", time_to_first_token),
        ("inter_token_latency", inter_token_latency),
        ("mode", mode),
    ):
        if not isinstance(value, str) or not value.isprintable() or '"' in value or "\\" in value:
            raise ValueError(f"Invalid simulator {field}: expected a simple string")


def preview(*, name, namespace, model_name, image, inter_token_latency, **overrides):
    """Render the requested simulator without creating files or calling oc."""
    options = DEFAULTS | overrides
    _validate_inputs(
        name, namespace, image, options["time_to_first_token"], inter_token_latency, options["mode"]
    )
    return [
        manifests.render_deployment(
            name=name,
            namespace=namespace,
            model_name=model_name,
            image=image,
            inter_token_latency=inter_token_latency,
            **options,
        ),
        manifests.render_service(
            name=name, namespace=namespace, port=options["port"], deployment_uid=None
        ),
    ]


@entrypoint
def run(
    *,
    namespace: str,
    name: str = "sim-llm",
    model_name: str = "simulated-model",
    served_model_names: list[str] | None = DEFAULTS["served_model_names"],
    image: str = SIM_IMAGE,
    port: int = DEFAULTS["port"],
    replicas: int = DEFAULTS["replicas"],
    max_num_seqs: int = DEFAULTS["max_num_seqs"],
    max_model_len: int = DEFAULTS["max_model_len"],
    time_to_first_token: str = DEFAULTS["time_to_first_token"],
    inter_token_latency: str = "30ms",
    mode: str = DEFAULTS["mode"],
    existing_policy: str = "replace",
    wait_for_ready: bool = True,
    resource_labels: dict[str, str] | None = None,
) -> str:
    """Deploy an llm-d simulator as a Deployment + Service.

    Args:
        namespace: Namespace for the deployment.
        name: Name of the Deployment and Service.
        model_name: Model name advertised by the simulator (--model flag).
        served_model_names: Additional model names to serve (--served-model-name flags).
        image: Container image for the simulator.
        port: Port the simulator listens on.
        replicas: Number of replicas.
        max_num_seqs: Maximum number of concurrent sequences.
        max_model_len: Maximum model context length.
        time_to_first_token: Simulated time to first token.
        inter_token_latency: Simulated inter-token latency.
        mode: Simulator response mode.
        existing_policy: Replace resources (default) or retain and verify them.
        wait_for_ready: Wait for available replicas unless the caller performs readiness checks.
        resource_labels: Additional ownership labels required in retain mode.
    """
    _validate_inputs(name, namespace, image, time_to_first_token, inter_token_latency, mode)
    if existing_policy not in ("replace", "retain"):
        raise ValueError("existing_policy must be replace or retain")
    if resource_labels and existing_policy != "retain":
        raise ValueError("resource_labels requires retain mode")
    ctx = execute_tasks(locals())

    return ctx.endpoint_url


@task
def delete_existing(args, ctx):
    """Delete existing Deployment and Service before redeploying."""
    if args.existing_policy == "retain":
        deploy, svc = (
            oc_get_json(kind, name=args.name, namespace=args.namespace, ignore_not_found=True)
            for kind in ("Deployment", "Service")
        )
        retain.check_pair(deploy, svc)
        return "Retaining existing simulator resources"
    oc("delete", "deployment", args.name, "-n", args.namespace, "--ignore-not-found=true")
    oc("delete", "service", args.name, "-n", args.namespace, "--ignore-not-found=true")
    return f"Deleted existing deployment/service {args.name}"


@retry(attempts=30, delay=5, backoff=1.0)
@task
def wait_old_resources_gone(args, ctx):
    """Wait for existing Deployment and Service to be fully removed."""
    if args.existing_policy == "retain":
        return "No deletion requested"
    for kind in ("deployment", "service"):
        result = oc(
            "get",
            kind,
            args.name,
            "-n",
            args.namespace,
            "--ignore-not-found",
            "-oname",
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                "Failed to check %s %s (rc=%d), retrying...", kind, args.name, result.returncode
            )
            return False
        if result.stdout.strip():
            return False
    return f"Deployment and Service {args.name} are gone"


@task
def create_deployment(args, ctx):
    """Render and apply the sim Deployment."""
    ctx.deployment_path = manifests.deployment(
        args.artifact_dir / "src",
        resource_labels=args.resource_labels,
        name=args.name,
        namespace=args.namespace,
        model_name=args.model_name,
        served_model_names=args.served_model_names,
        image=args.image,
        port=args.port,
        replicas=args.replicas,
        max_num_seqs=args.max_num_seqs,
        max_model_len=args.max_model_len,
        time_to_first_token=args.time_to_first_token,
        inter_token_latency=args.inter_token_latency,
        mode=args.mode,
    )
    if args.existing_policy == "retain":
        ctx.simulator_uid = retain.create_or_verify(ctx.deployment_path)
        return f"Deployment {args.name} created or verified"
    oc("apply", "-f", str(ctx.deployment_path))
    return f"Deployment {args.name} applied"


@task
def create_service(args, ctx):
    """Render and apply the sim Service with ownerReference to the Deployment."""
    deployment_uid = oc(
        "get",
        "deployment",
        args.name,
        "-n",
        args.namespace,
        "-o",
        "jsonpath={.metadata.uid}",
        log_stdout=True,
    ).stdout.strip()

    if not deployment_uid:
        raise ValueError(f"Deployment/{args.name} has no UID")
    if args.existing_policy == "retain" and deployment_uid != ctx.simulator_uid:
        raise ValueError(f"Deployment/{args.name} changed while preparing its Service")
    ctx.service_path = manifests.service(
        args.artifact_dir / "src",
        resource_labels=args.resource_labels,
        name=args.name,
        namespace=args.namespace,
        port=args.port,
        deployment_uid=deployment_uid,
    )
    if args.existing_policy == "retain":
        retain.create_or_verify(ctx.service_path)
    else:
        oc("apply", "-f", str(ctx.service_path))
    ctx.endpoint_url = f"http://{args.name}.{args.namespace}.svc:{args.port}"
    return f"Service {args.name}, endpoint: {ctx.endpoint_url}"


@retry(attempts=120, delay=15, backoff=1.0)
@task
def wait_deployment_ready(args, ctx):
    """Wait for the sim Deployment to have available replicas."""
    if not args.wait_for_ready:
        return "Simulator readiness delegated to the caller"
    result = oc(
        "get",
        "deployment",
        args.name,
        "-n",
        args.namespace,
        "-o",
        "jsonpath={.status.availableReplicas}",
        log_stdout=True,
    )

    available = result.stdout.strip()
    if not available or int(available) < args.replicas:
        return False

    return f"Deployment {args.name} ready with {available} replicas"


@always
@task
def capture_state(args, ctx):
    """Capture deployment and pod state for debugging."""
    artifacts_dir = args.artifact_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    oc(
        "get",
        "deployment",
        args.name,
        "-n",
        args.namespace,
        "-o",
        "yaml",
        check=False,
        stdout_dest=artifacts_dir / "deployment.yaml",
    )

    oc(
        "get",
        "pods",
        "-l",
        f"app={args.name}",
        "-n",
        args.namespace,
        "-o",
        "wide",
        check=False,
        stdout_dest=artifacts_dir / "pods.txt",
    )

    oc(
        "describe",
        "pods",
        "-l",
        f"app={args.name}",
        "-n",
        args.namespace,
        check=False,
        stdout_dest=artifacts_dir / "pod_descriptions.txt",
    )

    oc(
        "logs",
        "-l",
        f"app={args.name}",
        "-n",
        args.namespace,
        "--tail=200",
        "--all-containers",
        check=False,
        stdout_dest=artifacts_dir / "pod_logs.txt",
    )

    return "Captured sim deployment state"


if __name__ == "__main__":
    run.main()
