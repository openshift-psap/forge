from __future__ import annotations

import json
import logging

from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
    EXTPROC_MAX_REQUESTS_ANNOTATION_KEY,
    build_hot_path_targets,
)
from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
    ANNOTATION_KEY,
    AUTH_SERVICE_TIMEOUT,
    DEPLOYMENTS_TO_CHECK,
    GATEWAY_PODMONITOR_NAME,
    apply_auth_timeout,
    find_kuadrant_operator,
    find_operator_subscription,
    restore_extproc_operator_chain,
)
from projects.ag_praxis.toolbox.ensure_auth_caching.main import enforce_once, find_authorino_cr
from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")


@entrypoint
def run(
    *,
    tenant_namespace: str = "models-as-a-service",
    tenant_name: str = "default-tenant",
    ingress_namespace: str = "openshift-ingress",
    kuadrant_namespace: str = "kuadrant-system",
    gateway_name: str = "maas-default-gateway",
    operator_namespace: str = "redhat-ods-applications",
    rhoai_operator_namespace: str = "redhat-ods-operator",
    authorino_replicas: int = 1,
):
    """Ensure the MaaS deployment is in its default configuration.

    The maas/default endpoint benchmarks the platform defaults; this command
    converges the cluster to them instead of trusting they are in effect.
    Every forge-owned knob that a previous praxis/ipp run can leave behind
    and that survives reconciles is reset:

    - the maas.opendatahub.io/payload-processing-type annotation on the
      MaasTenantConfig (set by enable_maas_praxis in both directions; absent
      means the operator default -- praxis on 3.6+, whatever the platform
      ships on earlier versions)
    - the maas.opendatahub.io/experimental-extproc-max-requests annotation
      (set on praxis activation, never removed on deactivation)
    - spec.payloadProcessing / spec.payloadPreProcessing on the
      MaasTenantConfig (replicas/resources patched on praxis activation)
    - AUTH_SERVICE_TIMEOUT on the kuadrant operator's OLM Subscription
      (forge's auth-timeout override) -- removed through the same
      Subscription -> Deployment -> EnvoyFilter flow as enable_maas_praxis,
      waiting for the operator rollout and the EnvoyFilter regeneration
    - the praxis gateway PodMonitor in the ingress namespace (left over from
      an aborted praxis activation)
    - the ext_proc operator chain (ai-gateway-operator, ai-gateway-controller)
      scaled to zero by a hard-budget run (extproc_max_requests above the
      controller ceiling): restored here so a baseline is never benchmarked
      against a frozen render, with the hard-budget marker removed from the
      MaasTenantConfig
    - spec.replicas on the Authorino CR (raised by a praxis run through
      platform.praxis.auth_replicas): scaled back to authorino_replicas, so
      the baseline is not benchmarked against more auth capacity than the
      platform ships

    Then the hot-path pods (payload extprocs, gateway, authorino, limitador)
    are bumped so the benchmark starts from fresh pods -- the same hygiene
    enable_maas_praxis applies on every toggle -- and the default state is
    verified at the end: the run fails if a knob survived the reset.

    The identity-metrics and cache-TTL knobs are neither reset nor verified:
    they live on the gateway AuthPolicy, which is rewritten from the
    maas-controller template on every model registration -- run by the
    maas/default endpoint after this command -- so they are back at the
    controller defaults before the benchmark anyway. The Authorino CR fields
    have no such self-revert, which is why the replica count is reset here.
    spec.evaluatorCacheSize is deliberately left as-is: a larger evaluator
    cache changes nothing when the TTLs are back at 60 and nothing is being
    cached across requests.

    KNOWN LIMITATION: after removing the payload-processing-type annotation,
    the controller may roll the payload deployments' images only on its
    resync (annotation-only changes are not always reconciled immediately).
    The settle wait below checks readiness at the observed generation, which
    cannot distinguish "nothing to roll" from "roll not started yet". On a
    fresh deployment -- the maas/default baseline scenario -- there is
    nothing to roll; on a cluster reused across endpoints, prefer running
    maas/default first or after the cleanup phase.

    Args:
        tenant_namespace: Namespace of the MaasTenantConfig resource.
        tenant_name: Name of the MaasTenantConfig resource.
        ingress_namespace: Namespace where the gateway and payload-processing deployments live.
        kuadrant_namespace: Namespace where the authorino and limitador deployments live.
        gateway_name: Name of the MaaS Gateway resource.
        operator_namespace: Namespace of the ext_proc operator chain
            (ai-gateway-operator, ai-gateway-controller) a hard-budget run may
            have scaled down.
        rhoai_operator_namespace: Namespace of the RHOAI operator
            (rhods-operator), the outermost reverter of the chain.
        authorino_replicas: Replica count to restore on the Authorino CR --
            the platform baseline, which kuadrant ships at 1.
    """
    return execute_tasks(locals())


@retry(attempts=30, delay=10, backoff=1.0)
@task
def restore_extproc_operators(args, ctx):
    """Restore the ext_proc operator chain a hard-budget run scaled down.

    A run with platform.praxis.extproc_max_requests above the controller
    ceiling scales the operator chain (rhods-operator, ai-gateway-operator,
    ai-gateway-controller) to zero and hand-patches the EnvoyFilter;
    benchmarking the default configuration with the chain still down would
    freeze that hand override in effect. Runs first so every later reconcile
    (knob removal, image roll) is driven by a live controller, and restores
    each deployment at its snapshotted replica count, clearing the hard-budget
    markers once the chain runs again: from then on the controller's render is
    the truth.
    """
    return restore_extproc_operator_chain(args)


@task
def reset_tenant_knobs(args, ctx):
    """Remove the forge-set knobs from the MaasTenantConfig.

    Annotations are stripped with `oc annotate <key>-`, spec fields nulled
    with a merge patch -- both idempotent, both skipped when already clean.
    """
    tenant = oc_get_json("maastenantconfig", name=args.tenant_name, namespace=args.tenant_namespace)
    annotations = tenant.get("metadata", {}).get("annotations") or {}
    spec = tenant.get("spec") or {}

    removed = []
    for key in (ANNOTATION_KEY, EXTPROC_MAX_REQUESTS_ANNOTATION_KEY):
        if key not in annotations:
            continue
        oc("annotate", "maastenantconfig", args.tenant_name, "-n", args.tenant_namespace, f"{key}-")
        removed.append(f"annotation {key}={annotations[key]}")

    knob_fields = [
        field for field in ("payloadProcessing", "payloadPreProcessing") if spec.get(field)
    ]
    if knob_fields:
        oc(
            "patch",
            "maastenantconfig",
            args.tenant_name,
            "-n",
            args.tenant_namespace,
            "--type=merge",
            "-p",
            json.dumps({"spec": dict.fromkeys(knob_fields)}),
        )
        removed.append(f"spec.{', spec.'.join(knob_fields)}")

    if not removed:
        return f"MaasTenantConfig {args.tenant_name} already in its default configuration"

    return f"Removed from MaasTenantConfig {args.tenant_name}: {'; '.join(removed)}"


@retry(attempts=10, delay=20, backoff=1.0)
@task
def reset_auth_timeout(args, ctx):
    """Remove forge's AUTH_SERVICE_TIMEOUT override from the kuadrant operator.

    Delegates to enable_maas_praxis's apply_auth_timeout with desired=None:
    patches the Subscription, waits for the OLM propagation and the operator
    rollout, and triggers the kuadrant reconcile that regenerates the
    wasm-shim EnvoyFilter -- restoring the platform baseline (the RHCL 200ms
    default). No-op when the override is already gone.
    """
    return apply_auth_timeout(
        None,
        kuadrant_namespace=args.kuadrant_namespace,
        gateway_name=args.gateway_name,
        ingress_namespace=args.ingress_namespace,
    )


@retry(attempts=30, delay=10, backoff=1.0)
@task
def reset_authorino_replicas(args, ctx):
    """Scale authorino back to the platform replica count.

    platform.praxis.auth_replicas raises spec.replicas on the Authorino CR
    for the praxis endpoint, and nothing reverts it: unlike the AuthPolicy
    cache TTLs, the CR is not regenerated by maas-controller on model
    registration. A baseline left on the praxis replica count would be
    benchmarked with more auth capacity than the platform ships, which is
    exactly the comparison the maas/default endpoint exists to make.

    Delegates to ensure_auth_caching's enforce_once with only the replica
    count set: same CR patch, same ground truth (the Deployment the
    authorino-operator rolls), same self-healing retry. Runs before the hot
    path is bumped, so wait_hot_path_ready waits on the scaled-down
    Deployment. No-op when authorino already runs at that count.
    """
    ok, message = enforce_once(
        args.gateway_name,
        args.ingress_namespace,
        args.kuadrant_namespace,
        None,
        None,
        args.authorino_replicas,
    )
    if not ok:
        return False, message
    return message


@task
def delete_podmonitors(args, ctx):
    """Remove the praxis gateway PodMonitor left over from an aborted activation."""
    oc(
        "delete",
        "podmonitor",
        GATEWAY_PODMONITOR_NAME,
        "-n",
        args.ingress_namespace,
        "--ignore-not-found",
    )
    return (
        f"Deleted PodMonitor {GATEWAY_PODMONITOR_NAME} from {args.ingress_namespace} (if present)"
    )


@retry(attempts=60, delay=10, backoff=1.0)
@task
def wait_payload_deployments_settled(args, ctx):
    """Wait for the payload deployments to settle after the knob removal.

    Version-agnostic: the expected images are the operator default, which is
    praxis on 3.6+ and ipp before, so readiness at the observed generation is
    waited for instead of any image assertion. See the KNOWN LIMITATION in
    the run() docstring for the resync race this cannot close.
    """
    not_settled = []
    for deploy_name in DEPLOYMENTS_TO_CHECK:
        deploy = oc_get_json(
            "deployment",
            name=deploy_name,
            namespace=args.ingress_namespace,
            ignore_not_found=True,
        )
        if deploy is None:
            continue

        ready = deploy.get("status", {}).get("readyReplicas", 0)
        desired = deploy.get("spec", {}).get("replicas", 1)
        generation = deploy.get("metadata", {}).get("generation", 0)
        observed = deploy.get("status", {}).get("observedGeneration", -1)

        if ready < desired:
            not_settled.append(f"{deploy_name} not ready ({ready}/{desired} replicas)")
        elif observed < generation:
            not_settled.append(
                f"{deploy_name} not settled (observedGeneration {observed}/{generation})"
            )

    if not_settled:
        return False, "; ".join(not_settled)
    return "Payload deployments settled"


@task
def bump_hot_path_pods(args, ctx):
    """Delete the pods of the gateway-side hot-path deployments.

    Same benchmark hygiene as enable_maas_praxis: each endpoint starts from
    fresh pods (no leftover connection pools, auth caches or log windows from
    previous runs). Runs after the settle wait so it does not race the
    controller's image roll.
    """
    ctx.hot_path_targets = build_hot_path_targets(
        args.ingress_namespace, args.kuadrant_namespace, args.gateway_name
    )

    for target in ctx.hot_path_targets:
        oc(
            "delete",
            "pod",
            "-l",
            target.selector,
            "-n",
            target.namespace,
            "--ignore-not-found",
        )

    names = ", ".join(f"{t.name} ({t.namespace})" for t in ctx.hot_path_targets)
    return f"Bumped pods of: {names}"


@retry(attempts=60, delay=10, backoff=1.0)
@task
def wait_hot_path_ready(args, ctx):
    """Wait for the hot-path deployments and the authorino/limitador CRs after the bump."""
    not_ready = []
    for target in ctx.hot_path_targets:
        deploy = oc_get_json(
            "deployment",
            name=target.name,
            namespace=target.namespace,
            ignore_not_found=True,
        )
        if deploy is None:
            not_ready.append(f"{target.name} does not exist in {target.namespace}")
            continue

        ready = deploy.get("status", {}).get("readyReplicas", 0)
        desired = deploy.get("spec", {}).get("replicas", 1)
        if ready < desired:
            not_ready.append(f"{target.name} not ready ({ready}/{desired} replicas)")

    for kind in ("authorino", "limitador"):
        resource = oc_get_json(
            kind, name=kind, namespace=args.kuadrant_namespace, ignore_not_found=True
        )
        if resource is None:
            not_ready.append(f"{kind} CR not found")
            continue

        conditions = {
            condition.get("type"): condition.get("status")
            for condition in resource.get("status", {}).get("conditions", [])
        }
        if conditions.get("Ready") != "True":
            not_ready.append(f"{kind} CR not Ready")

    if not_ready:
        return False, "; ".join(not_ready)
    return "All hot-path deployments and CRs ready after bump"


@task
def verify_default_state(args, ctx):
    """Verify no forge knob survived the reset (ground truth: the live CRs).

    The ensure counterpart of the reset tasks: the run fails if anything is
    still active, instead of silently benchmarking a skewed "default".
    """
    tenant = oc_get_json("maastenantconfig", name=args.tenant_name, namespace=args.tenant_namespace)
    annotations = tenant.get("metadata", {}).get("annotations") or {}
    spec = tenant.get("spec") or {}

    leftovers = {}
    for key in (ANNOTATION_KEY, EXTPROC_MAX_REQUESTS_ANNOTATION_KEY):
        if key in annotations:
            leftovers[f"annotation {key}"] = annotations[key]
    for field in ("payloadProcessing", "payloadPreProcessing"):
        if spec.get(field):
            leftovers[f"spec.{field}"] = spec[field]

    if leftovers:
        raise RuntimeError(
            f"MaasTenantConfig {args.tenant_namespace}/{args.tenant_name} still carries "
            f"active knobs after the reset: {leftovers}."
        )

    deployment = find_kuadrant_operator(args.kuadrant_namespace)
    subscription = find_operator_subscription(deployment)
    sub_ref = f"{subscription['metadata']['namespace']}/{subscription['metadata']['name']}"

    env = (subscription.get("spec", {}).get("config") or {}).get("env") or []
    leftover = next((entry for entry in env if entry.get("name") == AUTH_SERVICE_TIMEOUT), None)
    if leftover is not None:
        raise RuntimeError(
            f"Subscription {sub_ref} still carries {AUTH_SERVICE_TIMEOUT}="
            f"{leftover.get('value')!r} after the reset."
        )

    # Re-checked after the hot-path bump: reset_authorino_replicas verified
    # the scale-down earlier, nothing should have raised it since.
    cr = find_authorino_cr(args.kuadrant_namespace)
    if cr is not None:
        current = (cr.get("spec") or {}).get("replicas")
        if current is not None and current != args.authorino_replicas:
            raise RuntimeError(
                f"Authorino CR {cr['metadata']['name']} still carries replicas={current} "
                f"after the reset (expected {args.authorino_replicas})."
            )

    return (
        f"MaaS is in its default configuration (MaasTenantConfig {args.tenant_name} clean, "
        f"{AUTH_SERVICE_TIMEOUT} unset on {sub_ref}, authorino at "
        f"{args.authorino_replicas} replica(s))"
    )


if __name__ == "__main__":
    run.main()
