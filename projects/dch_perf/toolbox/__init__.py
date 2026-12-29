"""Shared identities for resources created by this Fournos job."""

from projects.core.dsl.utils.k8s import oc, oc_get_json

OWNER = "dch.openshift-psap.org/run-id"
DCS = "default-dataconnectservice"
GROUP = "dataconnecthub.opendatahub.io"
CRDS = tuple(
    f"{kind}.{GROUP}"
    for kind in ("dataconnectservices", "initdataconnections", "initdataconnectiontypes")
)
# Per-test database objects. The claim, the credential Secret and the
# deploy_postgres Service and Deployment share one name.
DATABASE = "postgres"
DATABASE_CA = "postgres-ca"
DATABASE_CONFIG = "dch-database-config"


def owned(kind, name, namespace=None):
    """Report whether the object exists. Refuse objects labeled for another run."""
    resource = oc_get_json(kind, name=name, namespace=namespace, ignore_not_found=True)
    if resource is None:
        return False
    if resource["metadata"].get("labels", {}).get(OWNER) != (namespace or name):
        raise RuntimeError(f"Refusing to remove {kind}/{name} owned by another run")
    return True


def capture_status(args, ctx, error):
    """Preserve rollout state before post-cleanup removes the namespace."""
    if not owned("namespace", args.namespace):
        return
    oc(
        "-n",
        args.namespace,
        "get",
        "deployments,pods,pvc",
        check=False,
        timeout_seconds=20,
        stdout_dest=args.artifact_dir / "rollout-status.txt",
    )
    oc(
        "-n",
        args.namespace,
        "get",
        "events",
        "--field-selector=type=Warning",
        "-o",
        "custom-columns=KIND:.involvedObject.kind,NAME:.involvedObject.name,REASON:.reason",
        check=False,
        timeout_seconds=20,
        stdout_dest=args.artifact_dir / "warning-reasons.txt",
    )
