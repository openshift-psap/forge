#!/bin/bash
# Manually launch a guidellm benchmark against the MaaS praxis endpoint, with a fresh
# ephemeral MaaS API key, a chosen replica count and per-replica concurrency — for rapid
# tweak-and-evaluate loops while debugging the maas/praxis 500s.
#
# Usage:
#   ./launch-guidellm-praxis.sh [REPLICAS] [RATE_PER_REPLICA]
#   ./launch-guidellm-praxis.sh 4 512          # 4 x 512 = 2048 concurrent users (default)
#   REPLICAS=8 RATE=256 ./launch-guidellm-praxis.sh
#   DRY_RUN=1 ./launch-guidellm-praxis.sh      # print the commands only, run nothing
#
# Total concurrency is REPLICAS x RATE. Each replica runs guidellm with
# --profile=kind=concurrent,streams=RATE and a max_requests constraint of
# REQUESTS_PER_STREAM x RATE (all requests run fully through).
#
# Reuses the forge toolbox (run from the repo root, any cwd), invoked with
# `python -m` so the repo root lands on sys.path (a bare `python path/to/main.py`
# does not, unlike inside the CI container):
#   - projects/ag_praxis/toolbox/create_maas_token      — ephemeral MaaS API key
#   - projects/guidellm/toolbox/run_guidellm_benchmark  — the benchmark Job
# The toolbox deletes a previous Job with the same name before creating a new one, so
# rerunning with identical parameters is fine.
#
# Env overrides: NAMESPACE, LLMISVC_NAME, JOB_NAME, TIMEOUT,
# REQUESTS_PER_STREAM, ENDPOINT, GATEWAY_URL, CONNECT_TO, SUBSCRIPTION,
# DEPLOYER_NAMESPACE, DEPLOYER_POD, SA_NAME, IMAGE, PYTHON (default "uv run python").
# The model is hardcoded (simulated-model).
#
# The API key is written to a 0600 temp file by the toolbox and passed on by path; its
# value is never printed. Toolbox artifacts (benchmark JSON, pod logs) land under
# $FORGE_BASE_DIR/forge_<timestamp>/ (default /tmp, see its forge_last symlink).

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../../../.." && pwd)"
cd "$ROOT"

REPLICAS="${REPLICAS:-${1:-4}}"
RATE="${RATE:-${2:-512}}"
NAMESPACE="${NAMESPACE:-forge-praxis}"
LLMISVC_NAME="${LLMISVC_NAME:-sim-llm-maas}"
MODEL="simulated-model"
JOB_NAME="${JOB_NAME:-guidellm-manual}"
TIMEOUT="${TIMEOUT:-3600}"
REQUESTS_PER_STREAM="${REQUESTS_PER_STREAM:-36}"

if [ -z "${GATEWAY_URL:-}" ]; then
    CLUSTER_DOMAIN=$(oc get ingresses.config.openshift.io cluster -o jsonpath='{.spec.domain}')
    GATEWAY_URL="https://maas.${CLUSTER_DOMAIN}"
fi
CONNECT_TO="${CONNECT_TO:-${GATEWAY_URL#https://}:443:maas-default-gateway-openshift-default.openshift-ingress.svc.cluster.local:443}"
ENDPOINT="${ENDPOINT:-${GATEWAY_URL}/${NAMESPACE}/${LLMISVC_NAME}}"
SUBSCRIPTION="${SUBSCRIPTION:-${NAMESPACE}-${LLMISVC_NAME}-subscription}"

PYTHON=(${PYTHON:-uv run python})

echo "endpoint:      ${ENDPOINT}"
echo "model:         ${MODEL}"
echo "job:           ${JOB_NAME} (${REPLICAS} replicas x ${RATE} streams = $((REPLICAS * RATE)) users)"
echo

echo "=== Creating MaaS API key (subscription: ${SUBSCRIPTION}) ==="
TOKEN_CMD=(
    "${PYTHON[@]}" -m projects.ag_praxis.toolbox.create_maas_token.main
    --namespace "$NAMESPACE"
    --gateway-url "$GATEWAY_URL"
    --curl-connect-to "$CONNECT_TO"
    --subscription-name "$SUBSCRIPTION"
    --deployer-namespace "${DEPLOYER_NAMESPACE:-default}"
    --deployer-pod "${DEPLOYER_POD:-maas-deployer}"
    --sa-name "${SA_NAME:-default}"
)

if [ -n "${DRY_RUN:-}" ]; then
    printf '%q ' "${TOKEN_CMD[@]}"; echo
    API_KEY_FILE="(dry-run)"
else
    if ! TOKEN_OUTPUT=$("${TOKEN_CMD[@]}" 2>&1); then
        echo "$TOKEN_OUTPUT"
        echo "ERROR: create_maas_token failed" >&2
        exit 1
    fi
    API_KEY_FILE=$(echo "$TOKEN_OUTPUT" | grep -oE '[^[:space:]]*maas-api-key-[a-zA-Z0-9_]+\.key' | head -1)
    if [ -z "$API_KEY_FILE" ]; then
        echo "$TOKEN_OUTPUT"
        echo "ERROR: no API key file path found in create_maas_token output" >&2
        exit 1
    fi
    echo "API key written to ${API_KEY_FILE}"
fi

echo
echo "=== Launching guidellm benchmark ==="
# Same argument shape as the recorded 2048-user run (workloads.yaml defaults):
# /v1/responses, gpt2 processor, default payload 256/128 tokens, cooldown 0.1.
# One --key=value per element, like build_guidellm_args() produces for orchestration.
GUIDELLM_ARGS=(
    "--processor=gpt2"
    "--request-format=/v1/responses"
    "--cooldown=0.1"
    "--model=${MODEL}"
    "--profile=kind=concurrent,streams={rate}"
    "--data=kind=synthetic_text,prompt_tokens=256,output_tokens=128"
    "--constraint=kind=max_requests,count={${REQUESTS_PER_STREAM}*rate}"
    "--rate=${RATE}"
)
# The CLI parses list parameters as a JSON array (or comma-separated, which would
# corrupt these comma-bearing args), so JSON-encode the array.
GUIDELLM_ARGS_JSON=$("${PYTHON[@]}" -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "${GUIDELLM_ARGS[@]}")

BENCH_CMD=(
    "${PYTHON[@]}" -m projects.guidellm.toolbox.run_guidellm_benchmark.main
    --endpoint-url "$ENDPOINT"
    --name "$JOB_NAME"
    --namespace "$NAMESPACE"
    --timeout "$TIMEOUT"
    --pvc-size 1Gi
    --guidellm-args "$GUIDELLM_ARGS_JSON"
    --no-validate-backend
    --keep-full-benchmark-file
    --api-key-file-path "$API_KEY_FILE"
    --replica-count "$REPLICAS"
)
[ -z "${IMAGE:-}" ] || BENCH_CMD+=(--image "$IMAGE")

if [ -n "${DRY_RUN:-}" ]; then
    printf '%q ' "${BENCH_CMD[@]}"; echo
    exit 0
fi

"${BENCH_CMD[@]}"
