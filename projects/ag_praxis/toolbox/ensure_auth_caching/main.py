#!/usr/bin/env python3

from __future__ import annotations

import json
import logging

from projects.ag_praxis.toolbox.ensure_identity_metrics.main import find_gateway_authpolicy
from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")


def cache_ttl_entries(spec) -> list[tuple[str, int | None]]:
    """(json_patch_path, current_ttl) for every rule carrying a cache stanza.

    Walks the whole spec so any AuthPolicy/AuthConfig layout works (rules under
    spec or under defaults/overrides). Only rules that already have a cache
    stanza are returned: raising their TTL is the scope of this command --
    adding caches to uncached rules needs key expressions and is not attempted
    (see projects/ag_praxis/orchestration/poc/auth-review-caching.sh for that
    procedure).
    """
    entries = []

    def pointer(path):
        inner = "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in path)
        return "/spec/" + inner + "/cache/ttl"

    def walk(node, path):
        if isinstance(node, dict):
            cache = node.get("cache")
            if isinstance(cache, dict) and "ttl" in cache:
                entries.append((pointer(path), cache.get("ttl")))
                return
            for key, value in node.items():
                walk(value, path + [key])
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, path + [index])

    walk(spec or {}, [])
    return entries


def _find_authorino_cr(kuadrant_namespace) -> dict | None:
    """The Authorino CR of the kuadrant install, or None when absent.

    Raises on ambiguity: several CRs mean the deployment to verify cannot be
    picked, and silently benchmarking against the wrong cache is worse.
    """
    result = oc(
        "get",
        "authorino",
        "-n",
        kuadrant_namespace,
        "-o",
        "json",
        log_stdout=False,  # parsed for the CR name only: don't log the JSON blob
    )
    items = json.loads(result.stdout).get("items", [])
    if len(items) > 1:
        raise RuntimeError(
            f"Several Authorino CRs in {kuadrant_namespace}: "
            f"{[item['metadata']['name'] for item in items]} -- cannot pick one"
        )
    return items[0] if items else None


def _authorino_deployment_ready(
    kuadrant_namespace, cr_name, evaluator_cache_size
) -> tuple[bool, str]:
    """(ready, reason) for the authorino Deployment rolled from the CR.

    The authorino-operator renders spec.evaluatorCacheSize as the
    --evaluator-cache-size container arg, so the arg is the proof the operator
    has picked the CR change up (the pod roll follows it); readiness completes
    the check.
    """
    deployment = oc_get_json(
        "deployment", name=cr_name, namespace=kuadrant_namespace, ignore_not_found=True
    )
    if deployment is None:
        return False, f"Deployment {cr_name} not found in {kuadrant_namespace} yet"

    flag = f"--evaluator-cache-size={evaluator_cache_size}"
    containers = (
        deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    )
    if not any(flag in (container.get("args") or []) for container in containers):
        return False, (
            f"authorino operator has not rolled the Deployment yet "
            f"(no {flag} in the container args)"
        )

    ready = deployment.get("status", {}).get("readyReplicas", 0)
    desired = deployment.get("spec", {}).get("replicas", 1)
    if ready < desired:
        return False, f"authorino Deployment not ready yet ({ready}/{desired} replicas)"

    return True, f"evaluatorCacheSize {evaluator_cache_size} in effect (CR and Deployment)"


def enforce_once(
    gateway_name,
    ingress_namespace,
    kuadrant_namespace,
    auth_cache_ttl,
    evaluator_cache_size,
):
    """One check-and-heal pass over the auth caching settings.

    Re-applies the JSON patch when maas-controller has reverted the AuthPolicy
    TTLs, waits for kuadrant to propagate them to the derived AuthConfigs, and
    sets evaluatorCacheSize on the Authorino CR (waiting for the
    authorino-operator roll). Returns (True, message) only when every
    configured value is in effect on its ground-truth layer; (False, reason)
    otherwise, for the caller's retry loop.

    maas-controller regenerates the whole gateway AuthPolicy from its template
    on platform reconciles and on model registration (the MaaSAuthPolicy
    reconcile rewrites the gateway policy under a second after the
    MaaSModelRef creation), resetting every cache TTL to its shipped 60: any
    manual TTL patch is therefore transient, and the only workable enforcement
    without an upstream lever is to re-apply and verify until it holds.

    Ground truth is never the object that was patched:
    - the TTL is verified on the AuthConfigs kuadrant derives from the
      AuthPolicy (what authorino actually evaluates; kuadrant propagates
      within seconds of the policy write), not on the AuthPolicy;
    - evaluatorCacheSize is verified on the Deployment the authorino-operator
      rolls from the Authorino CR (the --evaluator-cache-size container arg),
      not on the CR.

    The evaluator cache size is not optional when raising the TTL
    (CONNLINK-2020): authorino's evaluator cache (freecache) silently refuses
    entries larger than 1/1024 of its size -- at the default 1 MB that is
    ~1 kB, and the cache keys embed the raw API key, so with the default
    nothing may store, with no log or metric showing it.
    """
    summaries = []

    if auth_cache_ttl is not None:
        policy_name = find_gateway_authpolicy(gateway_name, ingress_namespace)
        if policy_name is None:
            return False, f"No AuthPolicy owned by Gateway/{gateway_name} yet"

        policy = oc_get_json("authpolicy", name=policy_name, namespace=ingress_namespace)
        entries = cache_ttl_entries(policy.get("spec"))
        if not entries:
            return False, (
                f"AuthPolicy {policy_name} carries no cache stanza -- nowhere to "
                "set the TTL (maas-controller layout changed?)"
            )

        mismatched = [path for path, ttl in entries if ttl != auth_cache_ttl]
        if mismatched:
            ops = [{"op": "replace", "path": path, "value": auth_cache_ttl} for path in mismatched]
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
                f"AuthPolicy {policy_name} had cache ttl != {auth_cache_ttl} on "
                f"{len(mismatched)} rule(s): re-applied the patch, waiting for "
                "kuadrant propagation",
            )

        result = oc(
            "get",
            "authconfig",
            "-n",
            kuadrant_namespace,
            "-o",
            "json",
            log_stdout=False,  # parsed for cache stanzas only: don't log the JSON blob
        )
        total = matching = 0
        for authconfig in json.loads(result.stdout).get("items", []):
            for _, ttl in cache_ttl_entries(authconfig.get("spec")):
                total += 1
                matching += ttl == auth_cache_ttl

        if total == 0:
            return False, "No AuthConfigs with a cache stanza yet (kuadrant lag)"
        if matching < total:
            return (
                False,
                f"AuthConfigs not propagated yet: {matching}/{total} cache stanzas "
                f"at ttl {auth_cache_ttl}",
            )

        summaries.append(
            f"cache ttl={auth_cache_ttl} on {policy_name} and {total}/{total} AuthConfig stanzas"
        )

    if evaluator_cache_size is not None:
        cr = _find_authorino_cr(kuadrant_namespace)
        if cr is None:
            return False, f"No Authorino CR in {kuadrant_namespace} yet"

        cr_name = cr["metadata"]["name"]
        current = (cr.get("spec") or {}).get("evaluatorCacheSize")
        if current != evaluator_cache_size:
            oc(
                "patch",
                "authorino",
                cr_name,
                "-n",
                kuadrant_namespace,
                "--type",
                "merge",
                "-p",
                json.dumps({"spec": {"evaluatorCacheSize": evaluator_cache_size}}),
            )
            return (
                False,
                f"Authorino CR {cr_name} evaluatorCacheSize {current} -> "
                f"{evaluator_cache_size}: waiting for the authorino-operator roll",
            )

        ready, reason = _authorino_deployment_ready(
            kuadrant_namespace, cr_name, evaluator_cache_size
        )
        if not ready:
            return False, reason
        summaries.append(reason)

    if not summaries:
        return True, "Nothing to enforce (no auth caching setting configured)"
    return True, "; ".join(summaries)


@entrypoint
def run(
    *,
    gateway_name: str,
    ingress_namespace: str = "openshift-ingress",
    kuadrant_namespace: str = "kuadrant-system",
    auth_cache_ttl: int | None = None,
    evaluator_cache_size: int | None = None,
):
    """Enforce the authorino auth caching settings, self-healing.

    Two companion knobs of the praxis auth path:

    - auth_cache_ttl sets the TTL (seconds) of the evaluation caches on the
      gateway AuthPolicy (maas-gateway-auth, generated by maas-controller with
      ttl 60 on every cached rule). The workload uses one shared API key, so
      with a long TTL the full auth pipeline (CEL compiles, OPA, maas-api
      metadata hops) runs once per TTL and every other Check is a cheap cache
      hit. This is a perf-run choice: auth-focused runs must keep it low (one
      cache exercise per TTL = the auth path is basically unmeasured). The
      wasm shim still sends a Check per request -- the TTL caches the
      evaluation inside authorino, it does not remove the RPC.
    - evaluator_cache_size sets authorino's evaluator cache size (MB, default
      1). NOT optional when raising the TTL (CONNLINK-2020): freecache
      silently refuses entries larger than 1/1024 of its size, and the cache
      keys embed the raw API key -- at the default 1 MB nothing may store,
      with no log or metric showing it.

    This is the single enforcement point of the knobs: the orchestration invokes
    it after model registration, right before the test (registration rewrites
    the gateway AuthPolicy under a second, so an activation-time patch would be
    reverted before the benchmark -- enable_maas_praxis deliberately does not
    touch the cache settings). Fails loudly if the settings never take effect,
    so a benchmark never silently runs against the 60s TTL and the 1 MB cache.

    Args:
        gateway_name: Name of the MaaS Gateway resource owning the AuthPolicy.
        ingress_namespace: Namespace where the gateway lives.
        kuadrant_namespace: Namespace where kuadrant derives the AuthConfigs
            and the Authorino CR lives.
        auth_cache_ttl: TTL (seconds) to enforce on every cached rule of the
            gateway AuthPolicy. None leaves the TTLs alone.
        evaluator_cache_size: Evaluator cache size (MB) to enforce on the
            Authorino CR. None leaves the cache size alone.
    """
    for knob in (auth_cache_ttl, evaluator_cache_size):
        if knob is not None and knob < 1:
            raise ValueError(
                f"Invalid auth caching value: {knob!r}. "
                "auth_cache_ttl and evaluator_cache_size must be positive."
            )

    return execute_tasks(locals())


@retry(attempts=30, delay=10, backoff=1.0)
@task
def enforce(args, ctx):
    """Re-apply and verify the settings until they hold on every layer.

    Each pass re-patches the AuthPolicy if maas-controller reverted it, so the
    loop converges even against a reconcile that lands mid-verification.
    """
    if args.auth_cache_ttl is None and args.evaluator_cache_size is None:
        return "Skipped: no auth caching setting configured"

    ok, message = enforce_once(
        args.gateway_name,
        args.ingress_namespace,
        args.kuadrant_namespace,
        args.auth_cache_ttl,
        args.evaluator_cache_size,
    )
    if not ok:
        return False, message
    return message
