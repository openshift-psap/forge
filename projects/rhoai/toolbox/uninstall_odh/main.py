#!/usr/bin/env python3

from __future__ import annotations

import logging

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import best_effort_oc, oc, oc_resource_exists

logger = logging.getLogger("DSL")

ODH_NAMESPACES = ["opendatahub", "opendatahub-monitoring", "odh-ai-gateway-infra"]


@entrypoint
def run(
    *,
    operator_namespace: str = "openshift-operators",
    subscription_name: str = "opendatahub-operator",
):
    """Uninstall Open Data Hub operator and all its resources.

    Args:
        operator_namespace: Namespace where the ODH operator subscription lives.
        subscription_name: Name of the ODH operator subscription.
    """
    return execute_tasks(locals())


MAAS_RESOURCE_TYPES = [
    "aitenant",
    "maasmodelref",
    "maastenantconfig",
    "maassubscription",
    "maasauthpolicy",
    "inferenceservice",
    "llminferenceservice",
    "llminferenceserviceconfig",
]

# Operator-owned top-level CRs: deleting them makes the operator tear down its
# operands, so they get their own graceful, bounded deletes further down. The
# finalizer-stripping passes skip them until the operator is gone.
UMBRELLA_RESOURCE_TYPES = [
    "monitorings.services.platform.opendatahub.io",
    "platforms.config.opendatahub.io",
    "datascienceclusters.datasciencecluster.opendatahub.io",
    "dscinitializations.dscinitialization.opendatahub.io",
]


def _odh_resource_types(include_umbrellas: bool) -> list[str]:
    """List the ODH-owned resource types present on the cluster.

    Discovered from the installed CRDs (anything under opendatahub.io) plus
    the KServe serving types of the MaaS stack, so new RHOAI components are
    cleaned up without maintaining a hardcoded list. The top-level operator
    CRs are only included on request: they get their own graceful deletes
    while the operator is up, and are force-deleted once it is gone.
    """
    result = oc("get", "crd", "-o", "name", check=False, log_stdout=True)
    discovered = []
    if result.returncode == 0:
        for line in result.stdout.strip().splitlines():
            resource = line.split("/", 1)[-1]
            if resource.endswith("opendatahub.io"):
                discovered.append(resource)

    resource_types = list(dict.fromkeys([*MAAS_RESOURCE_TYPES, *discovered]))
    if include_umbrellas:
        # Included unconditionally, not only when discovered, so a failed CRD
        # listing never silently skips the catch-all sweep below.
        resource_types = list(dict.fromkeys([*resource_types, *UMBRELLA_RESOURCE_TYPES]))
    else:
        resource_types = [t for t in resource_types if t not in UMBRELLA_RESOURCE_TYPES]
    return resource_types


def _force_delete_stuck_resources(resource_types: list[str]) -> int:
    """Strip the finalizers of the surviving instances, then delete them.

    Anything still listed is blocked on a finalizer — usually held by a
    controller that is already gone or about to be — and would block every
    deletion that waits on it.
    """
    deleted_count = 0
    for resource_type in resource_types:
        result = oc(
            "get",
            resource_type,
            "-A",
            "-o",
            'jsonpath={range .items[*]}{.metadata.namespace}/{.metadata.name}{"\\n"}{end}',
            check=False,
            log_stdout=True,
        )
        if result.returncode != 0 or not result.stdout.strip():
            continue

        for entry in result.stdout.strip().splitlines():
            ns, name = entry.split("/", 1)
            # Cluster-scoped resources (Platform, DSC, ...) have an empty namespace.
            namespace_args = ["-n", ns] if ns else []
            location = f"{resource_type}/{name} in {ns}" if ns else f"{resource_type}/{name}"
            best_effort_oc(
                "patch",
                resource_type,
                name,
                *namespace_args,
                "--type=merge",
                '-p={"metadata":{"finalizers":null}}',
                description=f"Remove finalizers from {location}",
            )
            best_effort_oc(
                "delete",
                resource_type,
                name,
                *namespace_args,
                "--ignore-not-found",
                description=f"Delete {location}",
            )
            deleted_count += 1

    return deleted_count


@task
def delete_maas_resources(args, ctx):
    for resource_type in MAAS_RESOURCE_TYPES:
        best_effort_oc(
            "delete",
            resource_type,
            "--all",
            "-A",
            "--wait=false",
            description=f"Delete all {resource_type}",
        )
    return f"Deleted MaaS/KServe resources: {', '.join(MAAS_RESOURCE_TYPES)}"


@task
def delete_component_resources(args, ctx):
    """Delete all ODH component resources, cluster-wide.

    Runs before the Platform-level deletions: the Platform/DataScienceCluster
    finalizers wait on the resources they own, so a component stuck on a
    finalizer blocks them forever. Fire-and-forget; the force-delete pass
    right after removes whatever does not go away on its own.
    """
    for resource_type in _odh_resource_types(include_umbrellas=False):
        best_effort_oc(
            "delete",
            resource_type,
            "--all",
            "-A",
            "--wait=false",
            description=f"Delete all {resource_type}",
        )
    return "Requested deletion of all ODH component resources"


@task
def force_delete_component_resources(args, ctx):
    """Remove finalizers from component CRs that survived deletion, then delete them.

    Runs before the Platform-level deletions so those finalizers have nothing
    left to wait on.
    """
    deleted_count = _force_delete_stuck_resources(_odh_resource_types(include_umbrellas=False))
    if not deleted_count:
        return "No stuck component resources found"
    return f"Force-deleted {deleted_count} stuck component resources"


@task
def delete_monitoring(args, ctx):
    """Delete all Monitoring resources (services.platform.opendatahub.io)."""
    best_effort_oc(
        "delete",
        "monitoring.services.platform.opendatahub.io",
        "--all",
        "-A",
        "--wait=true",
        "--timeout=120s",
        description="Delete all Monitoring resources",
    )
    return "Deleted Monitoring resources"


@task
def delete_platforms(args, ctx):
    """Delete all Platform resources (platforms.config.opendatahub.io)."""
    best_effort_oc(
        "delete",
        "platforms.config.opendatahub.io",
        "--all",
        "-A",
        "--wait=true",
        "--timeout=120s",
        description="Delete all Platform resources",
    )
    return "Deleted Platform resources"


@task
def delete_datasciencecluster(args, ctx):
    best_effort_oc(
        "delete",
        "datasciencecluster",
        "--all",
        "--wait=true",
        "--timeout=120s",
        description="Delete all DataScienceClusters",
    )
    return "Deleted DataScienceClusters"


@task
def delete_datascienceinitialization(args, ctx):
    best_effort_oc(
        "delete",
        "dscinitialization",
        "--all",
        "--wait=true",
        "--timeout=120s",
        description="Delete all DSCInitializations",
    )
    return "Deleted DSCInitializations"


@task
def delete_subscription(args, ctx):
    best_effort_oc(
        "delete",
        "subscription",
        args.subscription_name,
        "-n",
        args.operator_namespace,
        "--ignore-not-found",
        description="Delete ODH operator subscription",
    )
    return f"Deleted subscription {args.subscription_name}"


@task
def delete_operator_namespace(args, ctx):
    """Delete the operator namespace."""
    if not oc_resource_exists("namespace", args.operator_namespace):
        return f"Namespace {args.operator_namespace} does not exist"

    best_effort_oc(
        "delete",
        "namespace",
        args.operator_namespace,
        "--wait=true",
        "--timeout=180s",
        description=f"Delete namespace {args.operator_namespace}",
    )
    return f"Deleted namespace {args.operator_namespace}"


@task
def delete_csv(args, ctx):
    result = oc(
        "get",
        "csv",
        "-n",
        args.operator_namespace,
        "-l",
        f"operators.coreos.com/{args.subscription_name}.{args.operator_namespace}",
        "-o",
        "name",
        check=False,
        log_stdout=True,
    )
    csv_names = result.stdout.strip()
    if not csv_names:
        return "No CSV found for ODH operator"

    for csv_name in csv_names.splitlines():
        best_effort_oc(
            "delete",
            csv_name,
            "-n",
            args.operator_namespace,
            "--ignore-not-found",
            description=f"Delete {csv_name}",
        )
    return f"Deleted CSVs: {csv_names}"


@task
def delete_odh_webhooks(args, ctx):
    """Delete webhook configurations that reference ODH namespaces."""
    deleted = []
    for webhook_type in ["validatingwebhookconfigurations", "mutatingwebhookconfigurations"]:
        result = oc("get", webhook_type, "-o", "name", check=False, log_stdout=True)
        if result.returncode != 0 or not result.stdout.strip():
            continue

        for webhook_name in result.stdout.strip().splitlines():
            result = oc(
                "get",
                webhook_name,
                "-o",
                "jsonpath={.webhooks[*].clientConfig.service.namespace}",
                check=False,
                log_stdout=True,
            )
            namespaces = result.stdout.strip().split()
            if any(ns in ODH_NAMESPACES for ns in namespaces):
                best_effort_oc(
                    "delete",
                    webhook_name,
                    "--ignore-not-found",
                    description=f"Delete {webhook_name}",
                )
                deleted.append(webhook_name)

    if not deleted:
        return "No ODH webhooks found"
    return f"Deleted webhooks: {', '.join(deleted)}"


@task
def force_delete_stuck_resources(args, ctx):
    """Remove finalizers from CRs that survived deletion, then delete them.

    Runs after the operator removal: anything still listed here is blocked on
    a finalizer held by a controller that is already gone, and would block the
    namespace and CRD deletions below. Includes the Platform-level CRs whose
    bounded deletes timed out.
    """
    deleted_count = _force_delete_stuck_resources(_odh_resource_types(include_umbrellas=True))
    if not deleted_count:
        return "No stuck resources found"
    return f"Force-deleted {deleted_count} stuck resources"


@task
def delete_odh_namespaces(args, ctx):
    deleted = []
    for ns in ODH_NAMESPACES:
        if not oc_resource_exists("namespace", ns):
            continue

        best_effort_oc(
            "delete",
            "all",
            "--all",
            "-n",
            ns,
            "--wait=true",
            "--timeout=60s",
            description=f"Delete all resources in {ns}",
        )
        best_effort_oc(
            "delete",
            "namespace",
            ns,
            "--wait=true",
            "--timeout=180s",
            description=f"Delete namespace {ns}",
        )
        deleted.append(ns)

    if not deleted:
        return "No ODH namespaces to delete"
    return f"Deleted namespaces: {', '.join(deleted)}"


@task
def delete_odh_crds(args, ctx):
    result = oc(
        "get",
        "crd",
        "-o",
        "name",
        check=False,
        log_stdout=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return "No CRDs found"

    odh_crds = [name for name in result.stdout.strip().splitlines() if "opendatahub" in name]
    if not odh_crds:
        return "No OpenDataHub CRDs found"

    for crd in odh_crds:
        best_effort_oc(
            "delete",
            crd,
            "--wait=true",
            "--timeout=60s",
            description=f"Delete {crd}",
        )
    return f"Deleted {len(odh_crds)} OpenDataHub CRDs"


if __name__ == "__main__":
    run.main()
