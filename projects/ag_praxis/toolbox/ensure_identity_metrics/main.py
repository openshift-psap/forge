#!/usr/bin/env python3

from __future__ import annotations

import json
import logging

from projects.core.dsl import always, entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")


def find_gateway_authpolicy(gateway_name, ingress_namespace):
    """Name of the AuthPolicy owned by the given Gateway (e.g. maas-gateway-auth).

    The policy name is derived from the gateway by maas-controller, not by a
    stable rule, so it is discovered through the ownerReference instead.
    Shared with ensure_auth_caching, which enforces the cache TTLs on the same
    policy.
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

    This is the single enforcement point of the knob: the orchestration invokes
    it after model registration, right before the test (registration rewrites
    the gateway AuthPolicy under a second, so an activation-time patch would be
    reverted before the benchmark -- enable_maas_praxis deliberately does not
    touch the flag). Fails loudly if the flag never takes effect, so a
    benchmark never silently runs with the expensive per-request evaluation on.

    An always-task captures the gateway AuthPolicy (e.g. maas-gateway-auth)
    after enforcement, whether it succeeded or timed out: the post-mortem
    record of what the policy actually held.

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


def capture_gateway_authpolicy(gateway_name, ingress_namespace, artifact_dir) -> str:
    """Capture the gateway-owned AuthPolicy (e.g. maas-gateway-auth) to the artifacts.

    The post-mortem record of what the policy actually held when enforcement
    ended: the verified end state on success, or what maas-controller kept
    reverting to when enforcement timed out. The identity-metrics values are
    extracted with the shared layout-agnostic walker and reported in the
    returned message; the yaml is the robust record (no credentials in
    AuthPolicies, safe for artifacts).
    """
    import yaml

    from projects.ag_praxis.toolbox.capture_maas_praxis.main import identity_metrics_entries

    policy_name = find_gateway_authpolicy(gateway_name, ingress_namespace)
    if policy_name is None:
        return f"No AuthPolicy owned by Gateway/{gateway_name} in {ingress_namespace}"

    policy = oc_get_json("authpolicy", name=policy_name, namespace=ingress_namespace)

    artifacts = artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    dest = artifacts / "gateway_authpolicy.yaml"
    dest.write_text(yaml.safe_dump(policy, sort_keys=False) + "\n", encoding="utf-8")

    entries = dict(identity_metrics_entries(policy.get("spec")))
    return f"Captured AuthPolicy {policy_name} to {dest} (identity metrics: {entries or 'absent'})"


@always
@task
def capture_authpolicy(args, ctx):
    """Capture the gateway AuthPolicy, even when enforcement failed.

    Delegates to capture_gateway_authpolicy; see its docstring. Runs after
    enforce by task order, so the captured state is the end state of the
    enforcement (or of the failed attempts at it).
    """
    return capture_gateway_authpolicy(args.gateway_name, args.ingress_namespace, args.artifact_dir)
