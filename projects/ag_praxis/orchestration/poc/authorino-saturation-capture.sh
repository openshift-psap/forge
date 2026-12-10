#!/bin/sh
# Capture the evidence that authorino's auth evaluation is CPU-saturated (Finding 5,
# maas-praxis-500-ext-proc-overflow.md) — run it WHILE a load test is hitting the
# maas gateway.
#
#   ./authorino-saturation-capture.sh [duration-seconds]   # default 60
#
# What it captures, into ./authorino-saturation-<timestamp>/:
#   1. a Go CPU PROFILE of the authorino process (pprof, port 8083) for the duration
#      — the decisive artifact: if CEL evaluation / regexp / OPA dominate the samples,
#      Finding 3's per-request cost is confirmed at function level. Analyze with:
#        go tool pprof -top authorino-saturation-<ts>/cpu-profile.pb.gz
#   2. Go runtime metrics before/after (port 8080, NOT scraped by cluster
#      Prometheus): go_goroutines, go_threads, GC, and go_sched_latencies_seconds —
#      scheduler-queue latency exploding is the direct CPU-saturation signal
#      (runnable goroutines waiting for cores). Compare before/after histograms.
#   3. Envoy's view of the auth hop: pilot-agent GET clusters on the gateway pod,
#      filtered to kuadrant-auth-service — rq_active (in-flight auth calls),
#      rq_total / rq_success / rq_timeout counters over the window.
#   4. cAdvisor CPU of the authorino pod(s) and gateway 200/500 rates over the last
#      2 minutes, from thanos-querier.
#
# Saturation is CONFIRMED if, during the window: CPU per used pod plateaus near its
# Nov-20 level (~11.6 cores), sched latency jumps by orders of magnitude, the profile
# shows eval code on top, rq_active sits at the per-connection stream ceiling
# (~205-250), and 200s stay flat while 500s climb. It is REFUTED (serialization
# inside authorino or the shim instead) if CPU stays well below ~11 cores while
# auth still times out — then chase locks/queues, not CPU.
#
# No secrets are written out: the thanos token stays in a shell variable.

set -u

DURATION="${1:-60}"
KC="${KC:-/home/kpouget/openshift/clusters/kpouget-llmd/auth/kubeconfig}"
OC="env KUBECONFIG=$KC oc"

OUT="authorino-saturation-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"

AUTHORINO_NS=kuadrant-system
GW_NS=openshift-ingress
GW_DEPLOY=maas-default-gateway-openshift-default

POD=$($OC get pods -n "$AUTHORINO_NS" -o json | jq -r '.items[] | select(.metadata.name | startswith("authorino-")) | select(.metadata.name | test("operator") | not) | .metadata.name' | head -1)
if [ -z "$POD" ]; then
    echo "no authorino pod found in $AUTHORINO_NS" >&2
    exit 1
fi
NODE=$($OC get pod -n "$AUTHORINO_NS" "$POD" -o jsonpath='{.spec.nodeName}')
echo "authorino pod: $POD (node $NODE); capturing for ${DURATION}s -> $OUT/"
echo "$POD" > "$OUT/pod-name.txt"
echo "$NODE" > "$OUT/node-name.txt"

grab_metrics() {  # $1 = output file
    # -m 15: under load the endpoint answers slowly; -m 5 truncated the scrape once.
    # go_sched_latencies_seconds does not exist in this authorino build.
    $OC exec -n "$AUTHORINO_NS" "$POD" -- curl -s -m 15 http://localhost:8080/metrics \
        | grep -E '^(go_goroutines|go_threads|go_gc_duration_seconds|go_memstats_heap_alloc_bytes|process_cpu_seconds_total|authorino_)' \
        > "$1"
}

echo "--- runtime metrics: before"
grab_metrics "$OUT/metrics-before.txt"
GOROUTINES_BEFORE=$(awk '/^go_goroutines /{print $2}' "$OUT/metrics-before.txt")
THREADS_BEFORE=$(awk '/^go_threads /{print $2}' "$OUT/metrics-before.txt")
echo "go_goroutines=$GOROUTINES_BEFORE go_threads=$THREADS_BEFORE"

echo "--- cpu profile: capturing ${DURATION}s (blocks)"
$OC exec -n "$AUTHORINO_NS" "$POD" -- curl -s -m $((DURATION + 30)) \
    "http://localhost:8083/debug/pprof/profile?seconds=$DURATION" \
    > "$OUT/cpu-profile.pb.gz"
ls -la "$OUT/cpu-profile.pb.gz"

echo "--- runtime metrics: after"
grab_metrics "$OUT/metrics-after.txt"
GOROUTINES_AFTER=$(awk '/^go_goroutines /{print $2}' "$OUT/metrics-after.txt")
THREADS_AFTER=$(awk '/^go_threads /{print $2}' "$OUT/metrics-after.txt")
CPU_SECONDS=$(awk '/^process_cpu_seconds_total /{print $2}' "$OUT/metrics-after.txt")
echo "go_goroutines=$GOROUTINES_AFTER go_threads=$THREADS_AFTER process_cpu_seconds_total=$CPU_SECONDS"
echo "  (delta process_cpu over the window / ${DURATION}s = approx cores burned; compare"
echo "   with the pod's cAdvisor usage below)"

echo "--- envoy auth-cluster stats (kuadrant-auth-service)"
# gateway pods are named "<deployment>-<rs-hash>-<suffix>"; select by name prefix
# (their direct owner is the ReplicaSet, not the Deployment).
GW_POD=$($OC get pod -n "$GW_NS" -o json | jq -r --arg d "$GW_DEPLOY" \
    '.items[] | select(.metadata.name | startswith($d)) | .metadata.name' | head -1)
if [ -n "$GW_POD" ]; then
    $OC exec -n "$GW_NS" "$GW_POD" -c istio-proxy -- pilot-agent request GET clusters \
        | grep -E 'kuadrant-auth-service.*(cx_active|cx_total|rq_active|rq_total|rq_success|rq_timeout)' \
        > "$OUT/envoy-auth-cluster.txt" || true
    cat "$OUT/envoy-auth-cluster.txt"
else
    echo "gateway pod for $GW_DEPLOY not found — skipped" | tee "$OUT/envoy-auth-cluster.txt"
fi

echo "--- prometheus: authorino cpu + gateway rates (last 2m)"
TOKEN=$($OC create token prometheus-k8s -n openshift-monitoring --duration=2h)
THANOS=thanos-querier-openshift-monitoring.apps.kpouget-llmd.ibm.rhperfscale.org
{
    echo "# authorino CPU cores per pod (rate 2m):"
    curl -sSk -H "Authorization: Bearer $TOKEN" "https://${THANOS}/api/v1/query" \
        --data-urlencode 'query=sum by (pod) (rate(container_cpu_usage_seconds_total{pod=~".*authorino.*",container!=""}[2m]))' \
        | jq -c '.data.result[]? | {pod: .metric.pod, cores: .value[1]}'
    echo "# gateway rps by response code (rate 2m):"
    curl -sSk -H "Authorization: Bearer $TOKEN" "https://${THANOS}/api/v1/query" \
        --data-urlencode 'query=sum by (response_code) (rate(istio_requests_total{reporter="source",gateway_name="maas-default-gateway"}[2m]))' \
        | jq -c '.data.result[]? | {code: .metric.response_code, rps: .value[1]}'
} > "$OUT/prometheus.txt"
cat "$OUT/prometheus.txt"

echo
echo "done -> $OUT/"
echo "analyze the profile with:  go tool pprof -top $OUT/cpu-profile.pb.gz"
echo "sched-latency delta: compare go_sched_latencies_seconds histograms in metrics-before/after.txt"
