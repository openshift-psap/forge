"""Prepare the standalone gateway once its dependencies are in place."""

from subprocess import CalledProcessError

from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.resources import (
    check_serving_certificate,
    create,
    delete,
    lookup,
    matches_existing,
)
from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.settings import (
    OWNER,
    PRAXIS_SERVICE,
    validate_settings,
)
from projects.cluster.toolbox.deploy_postgres.workloads import capture_workload
from projects.core.dsl import always, entrypoint, execute_tasks, retry, task

from .pod_readiness import deployment_pod_progress
from .render_manifest import render


@entrypoint
def run(*, namespace: str, connection: dict, stack: dict):
    """Prepare Praxis after the caller provisions the simulator.

    In provision mode, standalone_cli.py calls deploy_k8s_vllm_sim with
    wait_for_ready=False to create or retain the simulator Deployment and Service.
    This toolbox waits for the simulator Pod to be Running and Ready, then
    inspects the gateway resources. It keeps or rewrites the Praxis Service, then
    deletes and recreates the Deployment so every run rolls out a fresh Pod, and
    waits for that Pod to become Running and Ready.
    """
    validate_settings(stack)
    return execute_tasks(locals())


@retry(attempts=13, delay=5, backoff=1)
@task
def wait_simulator_running(args, ctx):
    """Wait for the simulator Pod provisioned by the caller to reach Running."""
    return deployment_pod_progress(
        args.namespace, args.stack["simulator"]["name"], "sim", ctx, ready=False
    )


@retry(attempts=121, delay=5, backoff=1)
@task
def wait_simulator_ready(args, ctx):
    """Wait for the selected simulator Pod to be Ready."""
    return deployment_pod_progress(
        args.namespace, args.stack["simulator"]["name"], "sim", ctx, ready=True
    )


@task
def inspect_gateway_resources(args, ctx):
    """Check both gateway resources and serving-certificate ownership before the first write."""
    objects = render(
        namespace=args.namespace,
        image=args.stack["praxis"]["image"],
        ca_configmap=args.connection["ca_configmap"],
    )
    wanted = {obj["kind"]: obj for obj in objects}
    ctx.service, ctx.deployment = wanted["Service"], wanted["Deployment"]
    live_service = lookup(ctx.service)
    if live_service is not None:
        # Drift is rewritten by _ensure; only ownership, liveness and certificates precede writes.
        matches_existing(ctx.service, live_service)
    deployment = lookup(ctx.deployment)
    if deployment is not None:
        matches_existing(ctx.deployment, deployment)
    check_serving_certificate(args.namespace, PRAXIS_SERVICE, live_service)


def _ensure(obj, *, artifact_dir, recreate=False):
    """Create the resource, keep a matching one, or rewrite a drifted one.

    A concurrent creator's object that already carries the reviewed manifest is kept
    as-is, unless recreate is set: the live object is then deleted and recreated from
    the reviewed manifest even when it matches. A live object owned by this
    provisioner but drifted from the reviewed manifest is always deleted and
    recreated from it.
    """
    existing = lookup(obj)
    if existing is None:
        try:
            create(obj, artifact_dir=artifact_dir)
            return
        except CalledProcessError as exc:
            # oc can print warnings before the server error. Only recover from AlreadyExists.
            if not any(
                line.startswith("Error from server (AlreadyExists):")
                for line in (exc.stderr or "").splitlines()
            ):
                raise
            existing = lookup(obj)
            if existing is None:
                raise RuntimeError(
                    f"{obj['kind']}/{obj['metadata']['name']} disappeared during concurrent creation"
                ) from exc

    if matches_existing(obj, existing) and not recreate:
        if obj["kind"] == "Service":
            check_serving_certificate(obj["metadata"]["namespace"], PRAXIS_SERVICE, existing)
        return

    delete(obj)
    create(obj, artifact_dir=artifact_dir)


@task
def create_or_verify_gateway_service(args, ctx):
    """Ensure the Service that requests the OpenShift serving certificate."""
    _ensure(ctx.service, artifact_dir=args.artifact_dir)


@task
def recreate_gateway_deployment(args, ctx):
    """Delete and recreate the gateway so the waits observe a fresh rollout."""
    _ensure(ctx.deployment, artifact_dir=args.artifact_dir, recreate=True)


@retry(attempts=13, delay=5, backoff=1)
@task
def wait_praxis_running(args, ctx):
    """Wait for the selected Praxis Pod to be Running."""
    return deployment_pod_progress(args.namespace, PRAXIS_SERVICE, "praxis", ctx, ready=False)


@retry(attempts=61, delay=5, backoff=1)
@task
def wait_praxis_ready(args, ctx):
    """Wait for the selected Praxis Pod to be Ready."""
    return deployment_pod_progress(args.namespace, PRAXIS_SERVICE, "praxis", ctx, ready=True)


@always
@task
def capture_praxis_state(args, ctx):
    """Record the live Praxis resources and container logs, including failed rollouts."""
    capture_workload(args, PRAXIS_SERVICE, "praxis", owner=OWNER)


@always
@task
def capture_simulator_state(args, ctx):
    """Record simulator state after the readiness checks delegated to this toolbox."""
    capture_workload(args, args.stack["simulator"]["name"], "sim", owner=OWNER)
