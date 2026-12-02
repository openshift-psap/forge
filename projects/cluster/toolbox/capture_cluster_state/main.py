"""
Capture Cluster State

Saves a snapshot of general cluster-level state for post-mortem debugging:
OCP version, nodes, machines, CSVs, and the Forge git revision.

Can be run standalone:
    ./bin/run_toolbox cluster capture_cluster_state
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from projects.core.dsl import entrypoint, execute_tasks, shell, task
from projects.core.dsl.utils.k8s import oc

logger = logging.getLogger("DSL")


def _capture(description: str, path: Path, *command: str) -> str:
    try:
        result = oc(*command, check=False, log_stdout=False, log_stderr=False, stdout_dest=path)
    except Exception as exc:
        logger.warning("Failed to capture %s: %s", description, exc)
        return f"Failed to capture {description}"
    if result.returncode:
        logger.warning(
            "Failed to capture %s (oc exited with status %d)", description, result.returncode
        )
        return f"Failed to capture {description}"
    return f"Captured {description} to {path}"


def _capture_shell(description: str, path: Path, command: str) -> str:
    try:
        result = shell.run(command, check=False, log_stdout=False, stdout_dest=path)
    except Exception as exc:
        logger.warning("Failed to capture %s: %s", description, exc)
        return f"Failed to capture {description}"
    if result.returncode:
        logger.warning(
            "Failed to capture %s (exited with status %d)", description, result.returncode
        )
        return f"Failed to capture {description}"
    return f"Captured {description} to {path}"


@entrypoint
def run(*, kubeconfig_path: str = "", expected_node_count: int | None = None) -> None:
    """Capture general cluster-level state for debugging.

    Saves OCP version info, node and machine listings, ClusterServiceVersions,
    and the Forge git revision to the artifact directory. When expected_node_count
    is supplied, verify cluster access and node readiness before capturing.

    Args:
        kubeconfig_path: Optional path selecting the target cluster.
        expected_node_count: When supplied, require this many Ready cluster nodes.
    """
    if expected_node_count is not None and not kubeconfig_path:
        raise ValueError("kubeconfig_path is required when expected_node_count is set")
    if expected_node_count is not None and (
        not isinstance(expected_node_count, int)
        or isinstance(expected_node_count, bool)
        or expected_node_count < 1
    ):
        raise ValueError("expected_node_count must be a positive integer")

    if not kubeconfig_path:
        return execute_tasks(
            {"kubeconfig_path": kubeconfig_path, "expected_node_count": expected_node_count}
        )

    kubeconfig_path = str(Path(kubeconfig_path).resolve())
    if not Path(kubeconfig_path).is_file():
        raise ValueError("kubeconfig_path must point to a readable kubeconfig file")

    previous_kubeconfig = os.environ.get("KUBECONFIG")
    os.environ["KUBECONFIG"] = kubeconfig_path
    try:
        return execute_tasks(
            {"kubeconfig_path": kubeconfig_path, "expected_node_count": expected_node_count}
        )
    finally:
        if previous_kubeconfig is None:
            os.environ.pop("KUBECONFIG", None)
        else:
            os.environ["KUBECONFIG"] = previous_kubeconfig


@task
def verify_cluster_access(args, ctx):
    """Verify access and readiness when this run targets an explicit cluster."""
    if args.expected_node_count is None:
        return "Cluster access verification not requested"

    logger.info("Checking access to the selected cluster")
    identity = oc("whoami", log_stdout=False, log_stderr=False).stdout.strip()
    logger.info("Connected to the cluster as %s", identity)
    oc(
        "wait",
        "--for=condition=Ready",
        "nodes",
        "--all",
        "--timeout=1h",
        timeout_seconds=3660,
        log_stdout=False,
        log_stderr=False,
    )
    node_count = _verify_expected_node_count(args.expected_node_count)
    oc("get", "pods", "-A", "-o", "name", log_stdout=False, log_stderr=False)
    return f"Cluster access checks passed with {node_count} Ready nodes"


def _verify_expected_node_count(expected_node_count: int) -> int:
    nodes = oc("get", "nodes", "-o", "json", log_stdout=False, log_stderr=False)
    try:
        node_items = json.loads(nodes.stdout)["items"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise RuntimeError("Unable to read the cluster's node list") from None
    if not isinstance(node_items, list):
        raise RuntimeError("Unable to read the cluster's node list")

    node_count = len(node_items)
    if node_count != expected_node_count:
        raise RuntimeError(f"Cluster has {node_count} nodes; expected {expected_node_count}")
    return node_count


@task
def capture_ocp_version(args, ctx):
    """Capture OpenShift version identifiers."""
    dest = Path(args.artifact_dir)
    dest.mkdir(parents=True, exist_ok=True)

    results = []
    results.append(
        _capture_shell(
            "OCP version string",
            dest / "ocp_version.txt",
            "oc version -o json | jq --raw-output '.openshiftVersion'",
        )
    )
    results.append(_capture("OCP version YAML", dest / "ocp_version.yaml", "version", "-oyaml"))
    results.append(
        _capture(
            "ClusterVersion",
            dest / "ocp_clusterversion.yaml",
            "get",
            "clusterversion/version",
            "-oyaml",
        )
    )
    return "; ".join(results)


@task
def capture_nodes(args, ctx):
    """Capture cluster node state."""
    dest = Path(args.artifact_dir)

    results = []
    results.append(_capture("nodes status", dest / "nodes_status.txt", "get", "nodes", "-owide"))
    results.append(_capture("nodes YAML", dest / "nodes.yaml", "get", "nodes", "-oyaml"))
    results.append(_capture("nodes JSON", dest / "nodes.json", "get", "nodes", "-ojson"))
    results.append(
        _capture_shell("nodes description", dest / "nodes_description.txt", "oc describe nodes")
    )
    return "; ".join(results)


@task
def capture_machines(args, ctx):
    """Capture cluster machine state."""
    dest = Path(args.artifact_dir)

    results = []
    results.append(
        _capture(
            "machines status",
            dest / "machines_status.txt",
            "get",
            "machines",
            "-n",
            "openshift-machine-api",
            "-owide",
        )
    )
    results.append(
        _capture(
            "machines YAML",
            dest / "machines.yaml",
            "get",
            "machines",
            "-n",
            "openshift-machine-api",
            "-oyaml",
        )
    )
    results.append(
        _capture_shell(
            "machines description",
            dest / "machines_description.txt",
            "oc describe machines -n openshift-machine-api",
        )
    )
    return "; ".join(results)


@task
def capture_csvs(args, ctx):
    """Capture ClusterServiceVersions (excluding OLM copies)."""
    dest = Path(args.artifact_dir)

    return _capture_shell(
        "CSVs",
        dest / "csv_status.txt",
        "oc get csv -A --show-labels | grep -v olm.copiedFrom",
    )


@task
def capture_forge_version(args, ctx):
    """Capture the Forge git revision and last commit."""
    dest = Path(args.artifact_dir)

    results = []
    results.append(
        _capture_shell(
            "Forge git version",
            dest / "forge_git_version.txt",
            "git describe HEAD --long --always",
        )
    )
    results.append(
        _capture_shell(
            "Forge last git commit",
            dest / "forge_git_commit.txt",
            "git show --no-patch",
        )
    )
    return "; ".join(results)


if __name__ == "__main__":
    run.main()
