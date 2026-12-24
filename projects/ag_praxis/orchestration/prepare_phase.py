import json
import logging
from pathlib import Path

from projects.ag_praxis.toolbox.cleanup_maas import main as cleanup_maas_command
from projects.cluster.toolbox.wait_for_crds import main as wait_for_crds_command
from projects.core.dsl.utils.k8s import oc, oc_get_json, oc_resource_exists
from projects.core.library import config
from projects.rhoai.library.deploy import (
    cleanup_rhoai_custom_catalog,
)
from projects.rhoai.library.deploy import (
    prepare_rhoai_operator as rhoai_prepare_rhoai_operator,
)
from projects.rhoai.toolbox.apply_datasciencecluster import main as apply_datasciencecluster_command
from projects.rhoai.toolbox.wait_datasciencecluster_ready import (
    main as wait_datasciencecluster_ready_command,
)

logger = logging.getLogger(__name__)
RHOAI_ICSP_MANIFEST = Path(__file__).resolve().parent / "manifests" / "rhoai-registry-icsp.yaml"

# Installed by the MaaS operator; its absence means MaaS was never deployed,
# as opposed to deployed and then partially torn down.
MAAS_SUBSCRIPTION_CRD = "maassubscriptions.maas.opendatahub.io"


def check_maas_installed():
    """Raise an actionable error when the MaaS platform is not deployed.

    The `maas/*` endpoints assume MaaS is already on the cluster. Without this
    check the first operation that touches it fails as a bare `oc get` error
    (CalledProcessError on the Gateway, several steps into the test phase),
    which says nothing about MaaS being absent. Report every missing piece at
    once, so a partial deployment is as legible as a missing one.
    """
    from projects.ag_praxis.toolbox.deploy_maas import main as deploy_maas_command

    maas_cfg = config.project.get_config("platform.maas")
    gateway = maas_cfg["gateway"]
    applications_namespace = config.project.get_config("platform.rhoai.namespace")
    infra_namespace = deploy_maas_command.maas_api_namespace(applications_namespace)

    missing = []
    if not oc_resource_exists("crd", MAAS_SUBSCRIPTION_CRD):
        missing.append(f"CRD {MAAS_SUBSCRIPTION_CRD}")
    if not oc_resource_exists("deployment", "maas-api", namespace=infra_namespace):
        missing.append(f"Deployment maas-api in {infra_namespace}")
    if not oc_resource_exists("gateway", gateway["name"], namespace=gateway["namespace"]):
        missing.append(f"Gateway {gateway['name']} in {gateway['namespace']}")

    if not missing:
        logger.info("MaaS is deployed (maas-api in %s)", infra_namespace)
        return

    raise RuntimeError(
        f"MaaS is not deployed on this cluster: {', '.join(missing)} not found. "
        "Run the prepare phase, or deploy it with "
        "`./bin/run_toolbox ag_praxis deploy_maas`, before testing a `maas/*` endpoint."
    )


def preflight():
    """Validate that the cluster is ready for the selected endpoints."""
    selected = config.project.get_config("test.endpoints")

    if not any(ep.startswith("maas") for ep in selected):
        logger.info("No maas endpoint selected, nothing to check")
        return

    check_maas_installed()


def _register_namespace_in_gateway(namespace, gateway_name, gateway_namespace):
    """Patch the Gateway to allow routes from the given namespace, preserving existing values."""

    gateway = oc_get_json("gateway", name=gateway_name, namespace=gateway_namespace)
    listeners = gateway.get("spec", {}).get("listeners", [])
    if not listeners:
        raise RuntimeError(f"Gateway {gateway_name} has no listeners")

    listener = listeners[0]
    allowed = listener.get("allowedRoutes", {}).get("namespaces", {})

    if allowed.get("from") == "All":
        logger.info(f"Gateway {gateway_name} already allows all namespaces")
        return

    selector = allowed.get("selector", {})
    match_expressions = selector.get("matchExpressions", [])

    target_expr = None
    for expr in match_expressions:
        if expr.get("key") == "kubernetes.io/metadata.name" and expr.get("operator") == "In":
            target_expr = expr
            break

    if target_expr is not None:
        existing_values = target_expr.get("values", [])
        if namespace in existing_values:
            logger.info(f"Namespace {namespace} already registered in gateway {gateway_name}")
            return
        target_expr["values"] = existing_values + [namespace]
    else:
        match_expressions.append(
            {
                "key": "kubernetes.io/metadata.name",
                "operator": "In",
                "values": [namespace],
            }
        )
        selector["matchExpressions"] = match_expressions

    allowed["from"] = "Selector"
    allowed["selector"] = selector

    patch = [
        {
            "op": "replace",
            "path": "/spec/listeners/0/allowedRoutes/namespaces",
            "value": allowed,
        }
    ]

    oc(
        "patch",
        "gateway",
        gateway_name,
        "-n",
        gateway_namespace,
        "--type=json",
        f"-p={json.dumps(patch)}",
    )
    logger.info(f"Registered namespace {namespace} in gateway {gateway_name}")


def apply_rhoai_icsp() -> None:
    logger.info("Applying RHOAI ICSP manifest: %s", RHOAI_ICSP_MANIFEST)
    oc("apply", "-f", str(RHOAI_ICSP_MANIFEST))


def prepare_rhoai_operator() -> None:
    platform = config.project.get_config("platform")
    rhoai_prepare_rhoai_operator(
        platform=platform,
        rhoai=platform["rhoai"],
        icsp_applier=apply_rhoai_icsp,
    )


def apply_datasciencecluster() -> None:
    platform = config.project.get_config("platform")
    rhoai = platform["rhoai"]
    apply_datasciencecluster_command.run(
        datasciencecluster_name=rhoai["datasciencecluster_name"],
        namespace=rhoai["namespace"],
        components=rhoai.get("components", ["kserve"]),
    )


def wait_for_datasciencecluster_ready() -> None:
    platform = config.project.get_config("platform")
    rhoai = platform["rhoai"]
    wait_datasciencecluster_ready_command.run(
        datasciencecluster_name=rhoai["datasciencecluster_name"],
        namespace=rhoai["namespace"],
    )


def ensure_required_crds() -> None:
    platform = config.project.get_config("platform")
    rhoai = platform["rhoai"]
    crds = rhoai.get("required_crds_after_dsc", [])
    if not crds:
        logger.info("No post-DSC CRDs to wait for")
        return
    wait_for_crds_command.run(
        crd_names=crds,
        display_name="RHOAI post-DSC CRDs",
    )


def ensure_default_gateway():
    """Ensure the default (non-MaaS) gateway exists and is programmed."""
    from projects.llm_d.toolbox.ensure_gateway import main as ensure_gateway_command

    gw_cfg = config.project.get_config("platform.default_gateway")
    ensure_gateway_command.run(
        config_dir=str(Path(__file__).resolve().parent),
        namespace=gw_cfg["namespace"],
        name=gw_cfg["name"],
        gateway_class_name=gw_cfg["gateway_class_name"],
        status_address_name=gw_cfg["status_address_name"],
        create_if_missing=gw_cfg["create_if_missing"],
    )


def prepare():
    logger.info("=== AG Praxis Project Prepare Phase ===")

    from projects.cluster.library.prom.collection import prepare_user_workload_monitoring
    from projects.core.library.ci import ensure_kubeconfig_works

    # Fail fast if no kubeconfig is available: without it, oc falls back to the
    # pod service account and user workload monitoring fails with a confusing
    # 'Forbidden' error on the openshift-monitoring configmap.
    ensure_kubeconfig_works()

    if config.project.get_config("multiturn.enabled"):
        logger.info("=== AG Praxis STANDALONE Project Prepare Phase ===")

        import standalone_cli

        inputs = standalone_cli.selected_inputs(praxis_image=None, praxis_version=None)
        lifecycle = config.project.get_config("multiturn.lifecycle")
        return standalone_cli.prepare_stack(**inputs, lifecycle=lifecycle)

    prepare_user_workload_monitoring(during="prepare")

    prepare_rhoai_operator()
    apply_datasciencecluster()

    selected = config.project.get_config("test.endpoints")
    has_maas = any(ep.startswith("maas") for ep in selected)
    has_gw = "gw" in selected

    if has_maas:
        maas_cfg = config.project.get_config("platform.maas")

        from projects.ag_praxis.toolbox.deploy_maas import main as deploy_maas_command

        deploy_maas_command.run(
            namespace=maas_cfg["namespace"],
            repo_url=maas_cfg["repo_url"],
            repo_ref=maas_cfg["repo_ref"],
            operator_type=maas_cfg["operator_type"],
        )

    wait_for_datasciencecluster_ready()
    ensure_required_crds()

    test_namespace = config.project.get_config("test.namespace")

    if has_maas:
        maas_cfg = config.project.get_config("platform.maas")
        gateway_cfg = maas_cfg["gateway"]
        _register_namespace_in_gateway(
            test_namespace,
            gateway_name=gateway_cfg["name"],
            gateway_namespace=gateway_cfg["namespace"],
        )

    if has_gw:
        ensure_default_gateway()


def cleanup():
    logger.info("=== AG Praxis Project Cleanup Phase ===")

    if config.project.get_config("multiturn.enabled"):
        logger.info("=== AG Praxis STANDALONE Project Cleanup Phase ===")

        import standalone_cli

        return standalone_cli.do_cleanup()

    maas_cfg = config.project.get_config("platform.maas")

    cleanup_maas_command.run(
        namespace=maas_cfg.get("namespace", "default"),
    )

    # Delete the forge-managed custom CatalogSource deployed by
    # prepare_rhoai_operator(). Runs even when the custom catalog is disabled
    # in this run, so that leftovers from a previous run are removed.
    platform = config.project.get_config("platform")
    cleanup_rhoai_custom_catalog(rhoai=platform["rhoai"])
