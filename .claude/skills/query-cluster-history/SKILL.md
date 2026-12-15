---
name: query-cluster-history
description: >-
  Query OpenShift cluster metrics history (Prometheus/thanos-querier) to analyze what
  happened on a cluster during a past time window. Use whenever the user asks to look at
  a past time window on a cluster — e.g. "look at 11:17-11:45 UTC where I ran the praxis
  test", "did the benchmark overload authorino yesterday", "check the 500 rate during
  last night's run", "what pods were active during that window". All commands are
  read-only. 
---

# Query cluster history (thanos-querier)

Analyze past test-run windows against OpenShift cluster metrics history.

## Rule #1 — use the cluster already configured in the environment

**Always use the kubeconfig already configured in the environment (`$KUBECONFIG`).**
NEVER hardcode a cluster path or guess a domain. The user's shell may point at any of
their clusters, and querying the wrong one silently returns irrelevant (or deceptively
similar) data. Getting this wrong wastes significant time.

```bash
echo "$KUBECONFIG"
oc whoami --show-server   
```

If it is ambiguous which cluster the test ran on, confirm with the user BEFORE querying.

## Connection recipe

Discover the thanos endpoint from the SAME cluster as the kubeconfig, get a token, query.
Keep the token in a shell variable — never write it to a file.

```bash
THANOS=$(oc get route thanos-querier -n openshift-monitoring -o jsonpath='{.spec.host}')
TOKEN=$(oc create token prometheus-k8s -n openshift-monitoring --duration=2h)
```

Range query:

```bash
curl -sSk -H "Authorization: Bearer $TOKEN" "https://${THANOS}/api/v1/query_range" \
  --data-urlencode "query=<promql>" \
  --data-urlencode "start=<epoch>" \
  --data-urlencode "end=<epoch>" \
  --data-urlencode "step=60"
```

Instant query — pass the timestamp as the separate `time` parameter; do NOT append
`@ <epoch>` to the end of a complete expression (the `@` modifier binds to the
innermost sub-expression, so e.g. `... > 0 @ <epoch>` attaches to the scalar and is a
syntax error; `@` inside a selector like `increase(...[5m] @ <epoch>)` is fine):

```bash
curl -sSk -H "Authorization: Bearer $TOKEN" "https://${THANOS}/api/v1/query" \
  --data-urlencode "query=<promql>" \
  --data-urlencode "time=<epoch>"
```

## Workflow

1. **Confirm the cluster** — `oc whoami --show-server`; ask the user if ambiguous.
2. **Convert the time window to epochs** — state the UTC interpretation explicitly (see
   gotcha 1). `date -u -d "2026-11-23 11:17 UTC" +%s`
3. **Confirm the test actually ran there** — query pod CPU activity in the relevant
   namespaces over the window (query below). This finds guidellm/sim-llm pod names and
   phase boundaries, and proves the window is right BEFORE interpreting anything else.
4. **Gateway traffic by response code**, then per-phase `increase()` counts, then
   component CPU (authorino, limitador, gateway pods) with correct container labels.
5. **Report** — per-phase table of request counts by code, success rate, where 500s
   originate (gateway-local vs backend), component saturation levels.

## Core queries (validated patterns)

Gateway traffic by response code (note `reporter="source"`):

```promql
sum by (response_code) (rate(istio_requests_total{reporter="source", gateway_name="maas-default-gateway"}[1m]))
```

All mesh traffic into a namespace:

```promql
sum by (source_workload, destination_workload, response_code) (rate(istio_requests_total{reporter="source", destination_workload_namespace="<ns>"}[1m]))
```

Request COUNTS over an exact window — better than eyeballing rate charts:

```promql
sum by (response_code) (increase(istio_requests_total{reporter="source", gateway_name="maas-default-gateway"}[<window_s>s] @ <end_epoch>))
```

Pod CPU (always select the real container name — see gotcha 3):

```promql
sum(rate(container_cpu_usage_seconds_total{pod="<pod>", container="<real-container-name>"}[2m]))
```

Find what ran in a window — pods that existed then but are gone now. Non-zero samples
reveal pod names and activity periods even for deleted pods:

```promql
sum by (pod) (rate(container_cpu_usage_seconds_total{namespace="<ns>", container!=""}[2m])) > 0
```

Run this as a `query_range` over the window; the pod names that appear (and when) map
out test phases.

## 500s with `destination_workload=unknown/unknown`

500s where `destination_workload` is `unknown/unknown` are generated INSIDE the gateway
(e.g. auth middleware failure), not returned by the backend workload. This is a key
diagnostic for "who caused the 500s".

To identify the exact trigger, read the gateway's envoy access log — each line carries
`RESPONSE_CODE_DETAILS` (after the response code and flags):

```bash
oc logs -n openshift-ingress <gateway-pod> -c istio-proxy --since=<h>h \
  | grep 'HTTP/2" 500'
# e.g. "... 500 - ext_proc_error_gRPC_error_14{...reset_reason:_overflow{...}}"  → ext-proc circuit breaker
# e.g. "... 500 -  - ..." (empty details, ~1-2s duration)                        → wasm shim auth deny
```

Watch out: under load the container log ROTATES — `oc logs` only returns the current
segment, so early phases of a test window may be missing (older segments live under
/var/log/pods on the node). Cross-check counts against `increase(istio_requests_total...)`.

For ext-proc / circuit-breaker investigation, the envoy config dump holds the limits:

```bash
oc exec -n openshift-ingress <gateway-pod> -c istio-proxy -- pilot-agent request GET config_dump \
  | jq '.. | objects | select(.name? | test("extproc|ext-proc")) | {name, circuit_breakers, typed_extension_protocol_options}'
```

## Reconciliation / informer storms (post-crash watch re-establishment)

When operators crash or lose leader elections, every restarted controller rebuilds its
informer caches — a burst of LIST+WATCH on core types. Detection signals:

```promql
# THE storm signal: watch initializations (baseline ~4/min, storm = hundreds)
sum(rate(apiserver_init_events_total[2m]))
# re-list and reconcile-burst traffic
sum(rate(apiserver_request_total{verb="LIST"}[2m]))
sum(rate(apiserver_request_total{verb=~"PUT|PATCH|POST"}[2m]))
# attribution: which resource types the storm hit (configmaps/secrets/RBAC = informer rebuild)
topk(8, sum by (resource) (rate(apiserver_init_events_total[3m])))
```

Cross-check with `"Handler timeout"` counts in the kube-apiserver log to distinguish a
storm that CAUSED API stalls from one that FOLLOWED a stall (the common case: storage
stall → operators crash → informer rebuild storm, which the API server absorbs fine).

## Critical gotchas — each one caused a real misdiagnosis

1. **Timezones.** The local machine may be CET while the user quotes UTC (or vice versa).
   Convert with `date -u -d "..." +%s` and sanity-check the window BEFORE interpreting
   results. A window that shows no traffic usually means wrong cluster (rule #1) or wrong
   timezone — verify by finding pod activity in the window first (step 3 of the workflow).

2. **Thanos does not evaluate range queries at exactly `start`.** It aligns timestamps to
   its own step grid — the first returned point is typically NOT at `start`. Never assume
   point k is at `start + k*step`; always read the timestamps returned in the result.

3. **CPU double counting.** `container_cpu_usage_seconds_total` includes one series per
   container PLUS a pod-level aggregate series that has NO `container` label at all (the
   pod root cgroup, from the kubelet scrape). Summing without a container selector reads
   ~2x the real usage. Beware the trap: `container!="POD"` does NOT fix it — in PromQL,
   negative matchers also match series where the label is absent, so the label-less
   aggregate is silently INCLUDED. `container!=""` does exclude it, but the robust habit
   is to positively select the real container name (e.g. `container="authorino"` or
   `container=~".+"`) as in the pod CPU query above.

4. **Streaming rps semantics.** `istio_requests_total` counts request COMPLETIONS.
   Successful long-lived streaming LLM requests show LOW rps (e.g. ~40 rps for 256+
   concurrent streams), while fast-failing 500s show HIGH rps (e.g. 1500 rps). Never
   compare raw 200-rps vs 500-rps to judge success rate — integrate with `increase()`
   instead.

5. **Series disappear when pods are recreated.** A gateway/authorino redeploy mid-window
   ends old time series and starts new ones; `rate()`/`increase()` handle counter resets,
   but label changes (new pod name) can split or hide data in `sum by (pod)` queries —
   aggregate over labels you don't need.
