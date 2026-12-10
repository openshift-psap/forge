#!/bin/sh
# Capture HTTP 500 details from inside a running guidellm benchmark pod:
#
#   oc rsh -n <test-namespace> <guidellm-pod> -c guidellm-main sh -s < \
#       projects/ag_praxis/orchestration/poc/capture-500-details.sh
#
# Issues a few chat completion requests and dumps status, headers, body and
# timings. The API key (mounted at /auth-token/auth_token on maas endpoints)
# is used but never printed. TLS verification is off (-k): the goal is the
# error payload, not the certificate.
#
# Env overrides: REQUESTS (default 3), PARALLEL (default 0), PATH_SUFFIX,
# ENDPOINT, MODEL (e.g. the svc endpoint, to bypass the praxis hot path).

set -u

REQUESTS="${REQUESTS:-3}"
PARALLEL="${PARALLEL:-0}"
PATH_SUFFIX="${PATH_SUFFIX:-/v1/chat/completions}"
ENDPOINT="${ENDPOINT:-https://maas.apps.kpouget-llmd.ibm.rhperfscale.org/forge-praxis/sim-llm-maas}"
MODEL="${MODEL:-simulated-model}"

API_KEY=""
[ -f /auth-token/auth_token ] && API_KEY=$(cat /auth-token/auth_token)

URL="${ENDPOINT%/}${PATH_SUFFIX}"
BODY='{"model": "'"$MODEL"'", "messages": [{"role": "user", "content": "Reply with one short sentence."}], "max_tokens": 32, "temperature": 0.7, "stream": true}'

echo "url:   $URL"
echo "model: $MODEL"
echo "auth:  $([ -n "$API_KEY" ] && echo bearer || echo none)"
echo

# $1 = body-out file, $2 = headers-out file
do_request() {
    if [ -n "$API_KEY" ]; then
        curl --show-headers -sS -k -o "$1" -D "$2" \
            -w 'status=%{http_code} connect=%{time_connect}s ttfb=%{time_starttransfer}s total=%{time_total}s\n' \
            -X POST "$URL" -H 'Content-Type: application/json' \
            -H "Authorization: Bearer $API_KEY" -d "$BODY"
    else
        curl --show-headers -sS -k -o "$1" -D "$2" \
            -w 'status=%{http_code} connect=%{time_connect}s ttfb=%{time_starttransfer}s total=%{time_total}s\n' \
            -X POST "$URL" -H 'Content-Type: application/json' -d "$BODY"
    fi
}

show_response() {
    echo "--- headers ---"
    cat "$1"
    echo "--- body (first 2KB) ---"
    head -c 2048 "$2"
    echo
    echo
}

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

i=1
while [ "$i" -le "$REQUESTS" ]; do
    echo "=== request $i/$REQUESTS ==="
    do_request "$TMP/body" "$TMP/headers" || echo "curl exit code: $?"
    show_response "$TMP/headers" "$TMP/body"
    i=$((i + 1))
done

if [ "$PARALLEL" -gt 0 ]; then
    echo "=== burst: $PARALLEL concurrent requests ==="
    j=1
    while [ "$j" -le "$PARALLEL" ]; do
        do_request "$TMP/b$j" "$TMP/h$j" >"$TMP/t$j" 2>&1 &
        j=$((j + 1))
    done
    wait
    j=1
    while [ "$j" -le "$PARALLEL" ]; do
        echo "--- burst $j ---"
        cat "$TMP/t$j"
        grep -i -e '^HTTP/' -e '^x-envoy' -e '^server:' "$TMP/h$j"
        head -c 512 "$TMP/b$j"
        echo
        echo
        j=$((j + 1))
    done
fi

echo "The response body usually names the failing component (envoy / authorino / praxis extproc / backend)."
echo "x-envoy-upstream-service-time present = an upstream answered; compare with ENDPOINT=<svc url>."
