"""Prepare the standalone gateway once its dependencies are in place."""

from projects.ag_praxis.toolbox.multiturn_stack.resources import check_existing, create, lookup
from projects.ag_praxis.toolbox.multiturn_stack.templates import (
    OWNER,
    render_group,
    validate_settings,
)
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc


@entrypoint
def run(*, namespace: str, connection: dict, stack: dict):
    """Prepare the standalone Praxis Deployment using the selected stack settings."""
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
def create_or_verify_gateway_deployment(args, ctx):
    """Create the gateway or verify the retained Deployment."""
    gateway = next(
        obj
        for obj in render_group("praxis", args.namespace, args.connection, args.stack)
        if obj["kind"] == "Deployment"
    )
    gateway["metadata"].setdefault("labels", {}).update(OWNER)
    existing = lookup(gateway)
    if existing:
        check_existing(gateway, existing)
    else:
        create(gateway)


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
