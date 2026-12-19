from __future__ import annotations

from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
    restore_extproc_operator_chain,
)
from projects.core.dsl import entrypoint, execute_tasks, retry, task


@entrypoint
def run(
    *,
    tenant_namespace: str = "models-as-a-service",
    tenant_name: str = "default-tenant",
    operator_namespace: str = "redhat-ods-applications",
    rhoai_operator_namespace: str = "redhat-ods-operator",
):
    """Restart the ext_proc operator chain a hard-budget run scaled to zero.

    A run with platform.praxis.extproc_max_requests above the controller
    ceiling scales the chain (rhods-operator, ai-gateway-operator,
    ai-gateway-controller) to zero to hand-apply the budget. This command
    brings it back up at the snapshotted replica counts and clears the
    hard-budget markers from the MaasTenantConfig (see
    enable_maas_praxis.restore_extproc_operator_chain for the semantics).

    Invoked by the ag_praxis test-phase cleanup finalizer so the controllers
    never stay down past the end of a run, and manually to recover a cluster a
    crashed run left behind:

        ./bin/run_toolbox ag_praxis restart_extproc_operators

    No-op on runs that never scaled the chain down: no snapshot means the
    deployments are left at their current replica counts, and absent markers
    are not removed.

    Args:
        tenant_namespace: Namespace of the MaasTenantConfig resource.
        tenant_name: Name of the MaasTenantConfig resource.
        operator_namespace: Namespace of ai-gateway-operator/ai-gateway-controller.
        rhoai_operator_namespace: Namespace of the RHOAI operator (rhods-operator).
    """
    return execute_tasks(locals())


@retry(attempts=30, delay=10, backoff=1.0)
@task
def restart_operators(args, ctx):
    """Scale the chain back up at its snapshotted replicas, clear the markers.

    Retries while the deployments come back: the restore is only complete when
    every deployment is ready again, and a finalizer must not report success
    on a half-restarted chain.
    """
    return restore_extproc_operator_chain(args)
