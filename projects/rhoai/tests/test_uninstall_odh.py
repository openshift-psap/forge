"""Offline tests for the uninstall_odh toolbox logic.

Covers the resource-type discovery and the finalizer-stripping force-delete
pass, without any cluster access. The cleanup order they support: all ODH
component CRs are deleted and force-deleted BEFORE the Platform-level CRs
(whose finalizers would otherwise wait forever on a stuck component), and a
final catch-all sweep (umbrellas included) runs before the namespace and CRD
deletions.
"""

from types import SimpleNamespace
from unittest.mock import Mock

from projects.rhoai.toolbox.uninstall_odh import main as uninstall_odh


def _oc_result(stdout="", returncode=0):
    return SimpleNamespace(stdout=stdout, returncode=returncode)


def test_odh_resource_types_discovery(monkeypatch):
    crds = "\n".join(
        [
            "customresourcedefinition.apiextensions.k8s.io/aitenants.maas.opendatahub.io",
            "customresourcedefinition.apiextensions.k8s.io/kserves.components.platform.opendatahub.io",
            "customresourcedefinition.apiextensions.k8s.io/platforms.config.opendatahub.io",
            "customresourcedefinition.apiextensions.k8s.io/monitorings.services.platform.opendatahub.io",
            "customresourcedefinition.apiextensions.k8s.io/datascienceclusters.datasciencecluster.opendatahub.io",
            "customresourcedefinition.apiextensions.k8s.io/dscinitializations.dscinitialization.opendatahub.io",
            "customresourcedefinition.apiextensions.k8s.io/clusterinterceptors.triggers.tekton.dev",
        ]
    )
    monkeypatch.setattr(uninstall_odh, "oc", Mock(return_value=_oc_result(crds)))

    types = uninstall_odh._odh_resource_types(include_umbrellas=False)

    # The MaaS/KServe serving types are always included ...
    assert "aitenant" in types
    assert "llminferenceservice" in types
    # ... discovered ODH CRDs are added ...
    assert "aitenants.maas.opendatahub.io" in types
    assert "kserves.components.platform.opendatahub.io" in types
    # ... the Platform-level CRs are excluded until the operator is gone ...
    for umbrella in uninstall_odh.UMBRELLA_RESOURCE_TYPES:
        assert umbrella not in types
    # ... and non-ODH CRDs are ignored.
    assert not any("tekton" in resource_type for resource_type in types)

    full_types = uninstall_odh._odh_resource_types(include_umbrellas=True)
    assert set(uninstall_odh.UMBRELLA_RESOURCE_TYPES) <= set(full_types)


def test_odh_resource_types_without_crd_access(monkeypatch):
    monkeypatch.setattr(uninstall_odh, "oc", Mock(return_value=_oc_result("", returncode=1)))
    assert uninstall_odh._odh_resource_types(include_umbrellas=False) == (
        uninstall_odh.MAAS_RESOURCE_TYPES
    )
    assert uninstall_odh._odh_resource_types(include_umbrellas=True) == (
        uninstall_odh.MAAS_RESOURCE_TYPES + uninstall_odh.UMBRELLA_RESOURCE_TYPES
    )


def test_force_delete_handles_namespaced_and_cluster_scoped(monkeypatch):
    listings = {
        "aitenants.maas.opendatahub.io": _oc_result("redhat-ods-applications/tenant-one\n"),
        # Cluster-scoped resources list with an empty namespace before the slash.
        "platforms.config.opendatahub.io": _oc_result("/default\n"),
        # A type with no remaining instance contributes nothing.
        "kserves.components.platform.opendatahub.io": _oc_result(""),
    }

    def fake_oc(*args, **kwargs):
        assert args[0] == "get"
        return listings[args[1]]

    best_effort = Mock()
    monkeypatch.setattr(uninstall_odh, "oc", Mock(side_effect=fake_oc))
    monkeypatch.setattr(uninstall_odh, "best_effort_oc", best_effort)

    deleted = uninstall_odh._force_delete_stuck_resources(
        [
            "aitenants.maas.opendatahub.io",
            "platforms.config.opendatahub.io",
            "kserves.components.platform.opendatahub.io",
        ]
    )

    assert deleted == 2
    commands = [call.args for call in best_effort.call_args_list]
    # Namespaced: patch and delete both target the namespace.
    assert (
        "patch",
        "aitenants.maas.opendatahub.io",
        "tenant-one",
        "-n",
        "redhat-ods-applications",
        "--type=merge",
        '-p={"metadata":{"finalizers":null}}',
    ) in commands
    assert (
        "delete",
        "aitenants.maas.opendatahub.io",
        "tenant-one",
        "-n",
        "redhat-ods-applications",
        "--ignore-not-found",
    ) in commands
    # Cluster-scoped: no -n flag.
    assert (
        "patch",
        "platforms.config.opendatahub.io",
        "default",
        "--type=merge",
        '-p={"metadata":{"finalizers":null}}',
    ) in commands
    assert (
        "delete",
        "platforms.config.opendatahub.io",
        "default",
        "--ignore-not-found",
    ) in commands


def test_force_delete_skips_undiscovered_resource_types(monkeypatch):
    # A listing that fails (resource type not on the cluster) must be skipped,
    # not raise.
    monkeypatch.setattr(uninstall_odh, "oc", Mock(return_value=_oc_result("", returncode=1)))
    monkeypatch.setattr(uninstall_odh, "best_effort_oc", Mock())

    assert uninstall_odh._force_delete_stuck_resources(["maassubscription"]) == 0
    uninstall_odh.best_effort_oc.assert_not_called()
