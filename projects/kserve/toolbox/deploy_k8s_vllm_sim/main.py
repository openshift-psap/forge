from __future__ import annotations

import logging

from projects.core.dsl import (
    always,
    entrypoint,
    execute_tasks,
    retry,
    task,
)
from projects.core.dsl.utils.k8s import oc, oc_apply, oc_get_json
from projects.kserve.toolbox.deploy_k8s_vllm_sim import manifests, retain

logger = logging.getLogger("TOOLBOX")

SIM_IMAGE = "ghcr.io/llm-d/llm-d-inference-sim:latest"


@entrypoint
def run(
    *,
    namespace: str,
    name: str = "sim-llm",
    model_name: str = "simulated-model",
    served_model_names: list[str] | None = None,
    image: str = SIM_IMAGE,
    port: int = manifests.PORT,
    replicas: int = manifests.REPLICAS,
    max_num_seqs: int = manifests.MAX_NUM_SEQS,
    max_model_len: int = manifests.MAX_MODEL_LEN,
    time_to_first_token: str = manifests.TTFT,
    inter_token_latency: str = "30ms",
    mode: str = manifests.MODE,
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
    src_dir = args.artifact_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    manifest = manifests.deployment(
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
        ctx.simulator_uid = retain.create_or_verify(manifest, args.resource_labels)
        return f"Deployment {args.name} created or verified"
    oc_apply(src_dir / "deployment.yaml", manifest)
    return f"Deployment {args.name} applied"


@task
def create_service(args, ctx):
    """Render and apply the sim Service with ownerReference to the Deployment."""
    src_dir = args.artifact_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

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

    if args.existing_policy == "retain" and deployment_uid != ctx.simulator_uid:
        raise ValueError(f"Deployment/{args.name} changed while preparing its Service")
    manifest = manifests.service(
        name=args.name, namespace=args.namespace, port=args.port, deployment_uid=deployment_uid
    )
    if args.existing_policy == "retain":
        retain.create_or_verify(manifest, args.resource_labels)
    else:
        oc_apply(src_dir / "service.yaml", manifest)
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
