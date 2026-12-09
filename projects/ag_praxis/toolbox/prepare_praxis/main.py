"""Prepare the standalone gateway once its dependencies are in place."""

from projects.ag_praxis.toolbox.multiturn_stack.resources import (
    check_existing,
    check_serving_certificate,
    create,
    lookup,
)
from projects.ag_praxis.toolbox.multiturn_stack.settings import PRAXIS_SERVICE, validate_settings
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc

from .manifests import render


@entrypoint
def run(*, namespace: str, connection: dict, stack: dict):
    """Prepare the standalone Praxis Service and Deployment."""
    validate_settings(stack)
    return execute_tasks(locals())


@task
def wait_simulator_rollout(args, ctx):
    """Wait for the selected simulator before starting Praxis."""
    oc(
        "rollout",
        "status",
        f"deployment/{args.stack['simulator']['name']}",
        "-n",
        args.namespace,
        "--timeout=10m",
        timeout_seconds=620,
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
        check_existing(ctx.service, live_service)
    deployment = lookup(ctx.deployment)
    if deployment is not None:
        check_existing(ctx.deployment, deployment)
    check_serving_certificate(args.namespace, PRAXIS_SERVICE, live_service)


def _ensure(obj):
    existing = lookup(obj)
    if existing is None:
        create(obj)
    else:
        check_existing(obj, existing)


@task
def create_or_verify_gateway_service(args, ctx):
    """Ensure the Service that requests the OpenShift serving certificate."""
    _ensure(ctx.service)


@task
def create_or_verify_gateway_deployment(args, ctx):
    """Create the gateway or verify the retained Deployment."""
    _ensure(ctx.deployment)


@task
def wait_praxis_rollout(args, ctx):
    """Wait for Deployment/praxis to complete its rollout."""
    oc(
        "rollout",
        "status",
        "deployment/praxis",
        "-n",
        args.namespace,
        "--timeout=10m",
        timeout_seconds=620,
    )
