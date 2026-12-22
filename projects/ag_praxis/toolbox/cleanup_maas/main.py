#!/usr/bin/env python3

from __future__ import annotations

import logging

from projects.cluster.toolbox.cleanup_operators import main as cleanup_operators_command
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import best_effort_oc
from projects.rhoai.toolbox.uninstall_odh import main as uninstall_odh_command

logger = logging.getLogger("DSL")

SA_NAME = "maas-deployer"
CRB_NAME = "maas-deployer-cluster-admin"
JOB_NAME = "maas-deployer"
KUBECONFIG_SECRET_NAME = "maas-deployer-kubeconfig"
MAAS_INFRA_NAMESPACE = "redhat-ai-gateway-infra"
MAAS_NAMESPACES = [
    "models-as-a-service",
    "ai-tenants",
    "ai-tenant-maas",
    "ai-tenant-forge-praxis",
]

# cert-manager is effectively a cluster singleton. The MaaS deploy.sh applies
# scripts/data/cert-manager-subscription.yaml, whose OperatorGroup has no
# targetNamespaces and therefore selects every namespace. Any other cert-manager
# install provides the same APIs, so whichever of the two is installed second
# fails with InterOperatorGroupOwnerConflict.
#
# Cleanup removes every known install rather than only the one MaaS created, so
# that a run which crashed before its own cleanup cannot block the next one.
# Other projects sharing the cluster do the same (llm_d, which installs into
# `openshift-cert-manager-operator`, through `cleanup.preserve_operators` and
# `cleanup.extra_operators`), which is what lets the projects run in any order.
#
# The operand in the `cert-manager` namespace has no ownerReferences and so
# outlives its operator: certificates already issued to other namespaces keep
# working until the next run installs an operator that adopts it. It must NOT be
# deleted here.
CERT_MANAGER_PACKAGE = "openshift-cert-manager-operator"
CERT_MANAGER_NAMESPACES = [
    "cert-manager-operator",
    "openshift-cert-manager-operator",
]
# The only one of the above that MaaS creates, and so the only one to remove.
MAAS_CERT_MANAGER_NAMESPACE = "cert-manager-operator"


@entrypoint
def run(
    *,
    namespace: str,
):
    """Clean up MaaS deployment resources.

    This includes the cert-manager operator namespace that the MaaS deploy.sh
    recreates on every run (its CSV fails with InterOperatorGroupOwnerConflict
    when the platform cert-manager operator is already installed).

    Args:
        namespace: Namespace where the deployer ServiceAccount was created.
    """
    return execute_tasks(locals())


@task
def uninstall_odh(args, ctx):
    """Uninstall the RHOAI operator."""
    uninstall_odh_command.run(
        operator_namespace="redhat-ods-operator",
        subscription_name="rhods-operator",
    )
    return "Uninstalled RHOAI"


@task
def delete_aitenants(args, ctx):
    """Delete all AITenant resources."""
    best_effort_oc(
        "delete", "aitenant", "--all", "-n", "ai-tenants", description="Delete AITenants"
    )
    return "Deleted AITenants"


@task
def delete_maas_model_refs(args, ctx):
    """Delete all MaaSModelRef resources cluster-wide."""
    best_effort_oc("delete", "maasmodelref", "--all", "-A", description="Delete MaaSModelRefs")
    return "Deleted MaaSModelRefs"


@task
def delete_maas_tenant_configs(args, ctx):
    """Delete all MaasTenantConfig resources cluster-wide."""
    best_effort_oc(
        "delete", "maastenantconfig", "--all", "-A", description="Delete MaasTenantConfigs"
    )
    return "Deleted MaasTenantConfigs"


@task
def delete_maas_namespaces(args, ctx):
    """Delete the MaaS-related namespaces."""
    for ns in MAAS_NAMESPACES:
        best_effort_oc(
            "delete", "namespace", ns, "--ignore-not-found", description=f"Delete namespace {ns}"
        )
    return f"Deleted namespaces: {', '.join(MAAS_NAMESPACES)}"


@task
def delete_cert_manager_operators(args, ctx):
    """Remove every cert-manager operator install, in any namespace.

    Removing the Subscription, CSV and OperatorGroup is what clears the
    InterOperatorGroupOwnerConflict for the next install; an empty namespace
    without an OperatorGroup is harmless. Installs that do not exist are
    skipped by the toolbox, so this is a no-op on a clean cluster.
    """
    cleanup_operators_command.run(
        operators=[
            {"name": CERT_MANAGER_PACKAGE, "namespace": namespace}
            for namespace in CERT_MANAGER_NAMESPACES
        ],
    )

    # Only the namespace MaaS itself created is deleted. The others belong to
    # the project that installed them and are left in place, now empty.
    best_effort_oc(
        "delete",
        "namespace",
        MAAS_CERT_MANAGER_NAMESPACE,
        "--ignore-not-found",
        "--wait=true",
        "--timeout=180s",
        description=f"Delete namespace {MAAS_CERT_MANAGER_NAMESPACE}",
    )
    return f"Removed cert-manager operator installs: {', '.join(CERT_MANAGER_NAMESPACES)}"


@task
def delete_postgres(args, ctx):
    """Delete the PostgreSQL deployment and MaaS DB config secret."""
    best_effort_oc(
        "delete",
        "deployment",
        "postgres",
        "-n",
        MAAS_INFRA_NAMESPACE,
        "--ignore-not-found",
        description="Delete postgres deployment",
    )
    best_effort_oc(
        "delete",
        "secret",
        "maas-db-config",
        "-n",
        MAAS_INFRA_NAMESPACE,
        "--ignore-not-found",
        description="Delete maas-db-config secret",
    )
    return "Deleted postgres deployment and maas-db-config secret"


@task
def delete_maas_gateway(args, ctx):
    """Delete the MaaS default gateway."""
    best_effort_oc(
        "delete",
        "gateway",
        "maas-default-gateway",
        "-n",
        "openshift-ingress",
        "--ignore-not-found",
        description="Delete MaaS default gateway",
    )
    return "Deleted MaaS default gateway"


@task
def delete_deployer_resources(args, ctx):
    """Delete the deployer ServiceAccount and ClusterRoleBinding."""
    best_effort_oc(
        "delete",
        "clusterrolebinding",
        CRB_NAME,
        "--ignore-not-found",
        description="Delete deployer ClusterRoleBinding",
    )
    best_effort_oc(
        "delete",
        "serviceaccount",
        SA_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description="Delete deployer ServiceAccount",
    )
    # Leftovers from a deploy run that crashed before its own cleanup: a stale
    # Job blocks the fixed-name recreate on the next run.
    best_effort_oc(
        "delete",
        "job",
        JOB_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description="Delete leftover deployer Job",
    )
    best_effort_oc(
        "delete",
        "secret",
        KUBECONFIG_SECRET_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description="Delete leftover deployer kubeconfig Secret",
    )
    return "Deleted deployer SA, ClusterRoleBinding, Job and kubeconfig Secret"


if __name__ == "__main__":
    run.main()
