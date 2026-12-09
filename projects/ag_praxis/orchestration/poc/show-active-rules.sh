#!/bin/sh
# Show which DestinationRule is actually in effect for an LLMInferenceService's clusters.
#
#   ./show-active-rules.sh [llmisvc-name] [gateway-namespace] [gateway-deployment]
#
# Prints two views:
#   1. CANDIDATES -- every DestinationRule whose host mentions the llmisvc, any namespace,
#      and whether it sets tls / connectionPool.
#   2. EFFECTIVE  -- what the gateway's Envoy actually runs: the owning CR, the circuit
#      breaker limits, and whether the connection is TLS.
#
# The second view is the answer. Istio stamps the owning config into each cluster's
# metadata, so there is no need to reason about precedence rules -- just read what won.
#
# Resolution order, for reference: a DestinationRule in the *client's* namespace (where the
# gateway runs) beats one in the service's namespace, which beats one in the root namespace.
# Istio may also merge non-conflicting fields across namespaces depending on version, so
# trust the printed limits over the single owner name.
#
# Do NOT use Envoy *stats* to check any of this: Istio's stats_matcher means most stats are
# never instantiated, so "no output" looks identical to "not configured". config_dump is
# unaffected, which is why this script uses it.

set -u

LLMISVC="${1:-sim-llm-maas}"
GW_NS="${2:-openshift-ingress}"
GW_DEPLOY="${3:-deploy/maas-default-gateway-openshift-default}"

echo "=== DestinationRule candidates matching '$LLMISVC' (all namespaces) ==="
oc get destinationrule -A -o json | LLMISVC="$LLMISVC" python3 -c '
import json, os, sys

needle = os.environ["LLMISVC"]
found = False
for item in json.load(sys.stdin)["items"]:
    host = item["spec"].get("host", "")
    if needle not in host:
        continue
    found = True
    meta = item["metadata"]
    policy = item["spec"].get("trafficPolicy") or {}
    print("%s/%s" % (meta["namespace"], meta["name"]))
    print("   host :", host)
    print("   sets : tls=%s connectionPool=%s" % ("tls" in policy, "connectionPool" in policy))
if not found:
    print("(none)")
'

echo
echo "=== Effective Envoy clusters on $GW_NS/$GW_DEPLOY ==="
oc exec -n "$GW_NS" "$GW_DEPLOY" -- \
    pilot-agent request GET 'config_dump?resource=dynamic_active_clusters' \
| LLMISVC="$LLMISVC" python3 -c '
import json, os, sys

needle = os.environ["LLMISVC"]
found = False
for config in json.load(sys.stdin).get("configs", []):
    cluster = config["cluster"]
    name = cluster.get("name", "")
    if needle not in name:
        continue
    found = True
    istio = cluster.get("metadata", {}).get("filter_metadata", {}).get("istio", {})
    print(name)
    print("   owner    :", istio.get("config", "(none -- Istio defaults)"))
    # Print every threshold, not just the first: an EnvoyFilter MERGE *appends* to a
    # repeated field rather than replacing it, so a botched patch shows up here as two
    # entries with the old limits still in front.
    for thresholds in cluster.get("circuit_breakers", {}).get("thresholds") or [{}]:
        print(
            "   limits   : max_requests=%s max_pending=%s max_connections=%s priority=%s"
            % (
                thresholds.get("max_requests"),
                thresholds.get("max_pending_requests"),
                thresholds.get("max_connections"),
                thresholds.get("priority", "DEFAULT"),
            )
        )
    print("   transport:", "TLS" if cluster.get("transport_socket") else "plaintext")
if not found:
    print("(no cluster matching %r)" % needle)
'
