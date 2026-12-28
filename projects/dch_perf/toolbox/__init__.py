"""Shared identities for resources created by this Fournos job."""

OWNER = "dch.openshift-psap.org/run-id"
DCS = "default-dataconnectservice"
GROUP = "dataconnecthub.opendatahub.io"
CRDS = tuple(
    f"{kind}.{GROUP}"
    for kind in ("dataconnectservices", "initdataconnections", "initdataconnectiontypes")
)
