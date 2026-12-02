#!/usr/bin/env python3

from __future__ import annotations

import json
import logging

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")


def find_gateway_authpolicy(gateway_name, ingress_namespace):
    """Name of the AuthPolicy owned by the given Gateway (e.g. maas-gateway-auth).

    The policy name is derived from the gateway by maas-controller, not by a
    stable rule, so it is discovered through the ownerReference instead.
    Shared with enable_maas_praxis, which enforces the flag at activation.
    """
    result = oc(
        "get",
        "authpolicy",
        "-n",
        ingress_namespace,
        "-o",
        "json",
        log_stdout=False,  # parsed for ownerReferences only: don't log the JSON blob
    )
    for item in json.loads(result.stdout).get("items", []):
        for owner in item.get("metadata", {}).get("ownerReferences", []):
            if owner.get("kind") == "Gateway" and owner.get("name") == gateway_name:
                return item["metadata"]["name"]
    return None


def enforce_once(gateway_name, ingress_namespace, kuadrant_namespace, desired):
    """One check-and-heal pass over the identity-metrics flag.

    Re-applies the JSON patch when maas-controller has reverted the AuthPolicy,
    then waits for kuadrant to propagate to the derived AuthConfigs. Returns
    (True, message) only when both layers carry `desired`; (False, reason)
    otherwise, for the caller's retry loop.

    maas-controller hardcodes `metrics: true` on the identity response filter
    and regenerates the whole AuthPolicy from its template on platform
    reconciles: the ipp->praxis transition (observed 2026-12-01: a patch at
    generation 10 was reverted by the controller's "gateway AuthPolicy
    updated" once its platform reconcile -- delayed by an IPP-writer
    termination -- completed) and model registration (the MaaSAuthPolicy
    reconcile rewrites the gateway policy under a second after the
    MaaSModelRef creation). Any manual patch is therefore transient, and the
    only workable enforcement without an upstream lever is to re-apply and
    verify until it holds.

    Ground truth is both layers: the AuthPolicy itself and the AuthConfigs
    kuadrant derives from it (what authorino actually evaluates; kuadrant
    propagates within seconds of the policy write).
    """
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import identity_metrics_entries

    policy_name = find_gateway_authpolicy(gateway_name, ingress_namespace)
    if policy_name is None:
        return False, f"No AuthPolicy owned by Gateway/{gateway_name} yet"

    policy = oc_get_json("authpolicy", name=policy_name, namespace=ingress_namespace)
    entries = identity_metrics_entries(policy.get("spec"))
    if not entries:
        return False, f"AuthPolicy {policy_name} has no identity filter with a metrics field yet"

    mismatched = [path for path, value in entries if value is not desired]
    if mismatched:
        ops = [{"op": "replace", "path": path, "value": desired} for path in mismatched]
        oc(
            "patch",
            "authpolicy",
            policy_name,
            "-n",
            ingress_namespace,
            "--type",
            "json",
            "-p",
            json.dumps(ops),
        )
        return (
            False,
            f"AuthPolicy {policy_name} had metrics != {desired} on {mismatched}: "
            "re-applied the patch, waiting for kuadrant propagation",
        )

    result = oc(
        "get",
        "authconfig",
        "-n",
        kuadrant_namespace,
        "-o",
        "json",
        log_stdout=False,  # parsed for identity filters only: don't log the JSON blob
    )
    total = matching = 0
    for authconfig in json.loads(result.stdout).get("items", []):
        for _, value in identity_metrics_entries(authconfig.get("spec")):
            total += 1
            matching += value is desired

    if total == 0:
        return False, "No AuthConfigs with an identity filter yet (kuadrant lag)"
    if matching < total:
        return False, f"AuthConfigs not propagated yet: {matching}/{total} match {desired}"

    return True, f"identity metrics={desired} on {policy_name} and {total}/{total} AuthConfigs"


@entrypoint
def run(
    *,
    gateway_name: str,
    ingress_namespace: str = "openshift-ingress",
    kuadrant_namespace: str = "kuadrant-system",
    desired: bool,
):
    """Enforce the identity-metrics flag on the gateway AuthPolicy, self-healing.

    With the flag on, authorino re-compiles and re-evaluates the identity
    filter's CEL metric-label expressions on every request (metricLabels:
    72-88% of its CPU in pprof profiles); turning it off cut authorino CPU per
    successful auth by ~38%. The labels feed usage metering that is broken on
    streamed /v1/responses anyway (token metering fails open -- Finding 2 of
    maas-praxis-500-ext-proc-overflow.md).

    This is the re-entrable half of enable_maas_praxis's identity-metrics
    control: the activation command enforces the flag once its hot-path waits
    have passed (the ipp->praxis platform transition rewrites the AuthPolicy),
    and the orchestration re-invokes this command after model registration,
    which rewrites it again. Fails loudly if the flag never takes effect, so a
    benchmark never silently runs with the expensive per-request evaluation on.

    Args:
        gateway_name: Name of the MaaS Gateway resource owning the AuthPolicy.
        ingress_namespace: Namespace where the gateway lives.
        kuadrant_namespace: Namespace where kuadrant derives the AuthConfigs.
        desired: Value to enforce for the `metrics` field of the identity
            response filter.
    """
    return execute_tasks(locals())


@retry(attempts=30, delay=10, backoff=1.0)
@task
def enforce(args, ctx):
    """Re-apply and verify the flag until it holds on both layers.

    Each pass re-patches the AuthPolicy if maas-controller reverted it, so the
    loop converges even against a reconcile that lands mid-verification.
    """
    ok, message = enforce_once(
        args.gateway_name, args.ingress_namespace, args.kuadrant_namespace, args.desired
    )
    if not ok:
        return False, message
    return message
