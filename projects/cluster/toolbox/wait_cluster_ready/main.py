"""Wait for the expected control plane and worker nodes to become Ready."""

import json
from time import monotonic

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc

WAIT_SECONDS = 3600
POLL_SECONDS = 30


@entrypoint
def run(*, expected_control_plane_count: int, expected_worker_count: int) -> None:
    """Wait up to one hour for the selected OpenShift cluster to become ready.

    Uses the current kubeconfig. A cluster with no dedicated workers can pass zero.

    Args:
        expected_control_plane_count: Number of Ready control plane nodes required.
        expected_worker_count: Number of Ready dedicated worker nodes required.

    Example:
        ./bin/run_toolbox cluster wait_cluster_ready --expected-control-plane-count 3 --expected-worker-count 3
    """
    if expected_control_plane_count < 1 or expected_worker_count < 0:
        raise ValueError("Expected at least one control plane node and a nonnegative worker count")
    return execute_tasks(locals())


@task
def start_readiness_wait(args, ctx):
    """Start the cluster readiness deadline."""
    ctx.readiness_deadline = monotonic() + WAIT_SECONDS
    ctx.readiness_progress = "No node status collected yet"


def _get_items(ctx, resource: str, *options: str) -> list:
    remaining = ctx.readiness_deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Cluster readiness timed out: {ctx.readiness_progress}")
    result = oc(
        "get",
        resource,
        *options,
        "-o",
        "json",
        timeout_seconds=min(15, remaining),
        log_stdout=False,
    )
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or not isinstance(items := payload.get("items"), list):
        raise ValueError(f"Expected a Kubernetes list when reading {resource}")
    return items


@retry(attempts=1 + WAIT_SECONDS // POLL_SECONDS, delay=POLL_SECONDS)
@task
def wait_for_nodes(args, ctx):
    """Report node readiness and fail early if OpenShift reports a failed machine."""
    nodes = _get_items(ctx, "nodes")
    control_plane_ready = worker_ready = 0
    unready = []
    for node in nodes:
        labels = node["metadata"].get("labels", {})
        ready = next(
            (
                item
                for item in node.get("status", {}).get("conditions", [])
                if item["type"] == "Ready"
            ),
            {},
        )
        if ready.get("status") != "True":
            unready.append(
                f"{node['metadata']['name']} ({ready.get('reason') or 'no Ready reason'})"
            )
        elif (
            "node-role.kubernetes.io/control-plane" in labels
            or "node-role.kubernetes.io/master" in labels
        ):
            control_plane_ready += 1
        elif "node-role.kubernetes.io/worker" in labels:
            worker_ready += 1

    expected_control_plane = args.expected_control_plane_count
    expected_workers = args.expected_worker_count
    expected_total = expected_control_plane + expected_workers
    progress = (
        f"{control_plane_ready}/{expected_control_plane} control plane Ready, "
        f"{worker_ready}/{expected_workers} workers Ready, {len(nodes)}/{expected_total} nodes registered"
    )
    if unready:
        progress += f"; unready: {', '.join(unready)}"
    ctx.readiness_progress = progress
    if (control_plane_ready, worker_ready, len(nodes)) == (
        expected_control_plane,
        expected_workers,
        expected_total,
    ):
        return progress

    machines = _get_items(ctx, "machines.machine.openshift.io", "-n", "openshift-machine-api")
    pending_machines = []
    for machine in machines:
        name = machine["metadata"]["name"]
        status = machine.get("status", {})
        phase = status.get("phase")
        if phase == "Failed":
            reason = status.get("errorReason") or "phase Failed"
            raise RuntimeError(f"Machine {name} failed: {reason}. {progress}")
        if phase != "Running":
            pending_machines.append(f"{name} ({phase or 'phase unknown'})")
    if pending_machines:
        progress += f"; machines pending: {', '.join(pending_machines)}"
        ctx.readiness_progress = progress
    return False, progress


if __name__ == "__main__":
    run.main()
