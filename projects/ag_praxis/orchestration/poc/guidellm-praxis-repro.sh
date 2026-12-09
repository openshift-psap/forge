#!/bin/bash
# Standalone GuideLLM reproducer against the MaaS praxis endpoint.
#
# A Forge-free version of launch-guidellm-praxis.sh: no toolbox — just oc,
# curl (run inside the maas-deployer pod), python3 (one JSON parse) and a
# plain Job manifest.
# Same guidellm arguments as the recorded 2048-user run: /v1/responses, gpt2
# tokenizer, synthetic 256/128 tokens, concurrent profile, cooldown 0.1.
#
# The benchmark JSON is NOT retrieved — only the pod log files are captured,
# one file per replica, under the log dir printed at the end.
#
# Usage:
#   ./guidellm-praxis-repro.sh [REPLICAS] [RATE_PER_REPLICA]
#   ./guidellm-praxis-repro.sh 4 512        # 4 x 512 = 2048 concurrent users (default)
#   DRY_RUN=1 ./guidellm-praxis-repro.sh    # print the Job manifest only
#   KEEP=1 ./guidellm-praxis-repro.sh       # keep the Job/Secret for inspection
#
# Interrupting the script (Ctrl-C) leaves the job running on the cluster;
# rerunning deletes the previous same-named job and its pods first.
#
# Env overrides: NAMESPACE, LLMISVC_NAME, JOB_NAME, TIMEOUT (seconds),
# REQUESTS_PER_STREAM, IMAGE, GATEWAY_URL, CONNECT_TO, ENDPOINT, SUBSCRIPTION,
# EXPIRES_IN (API key lifetime, derived from TIMEOUT by default),
# DEPLOYER_NAMESPACE, DEPLOYER_POD, SA_NAME, TOKEN_NAMESPACE, LOG_DIR.
#
# Secret handling: the MaaS API key travels only through files with 0600
# permissions (temp file -> `oc create secret --from-file` -> volume mount);
# it is never printed nor passed as a command-line literal.

set -euo pipefail

REPLICAS="${REPLICAS:-${1:-4}}"
RATE="${RATE:-${2:-512}}"
NAMESPACE="${NAMESPACE:-forge-praxis}"
LLMISVC_NAME="${LLMISVC_NAME:-sim-llm-maas}"
MODEL="simulated-model"
JOB_NAME="${JOB_NAME:-guidellm-repro}"
SECRET_NAME="${JOB_NAME}-auth"
TIMEOUT="${TIMEOUT:-3600}"
# The API key must outlive the benchmark: a 1h key with a 2h TIMEOUT would
# expire mid-run and turn every request into a 401.
EXPIRES_IN="${EXPIRES_IN:-$((TIMEOUT / 3600))h}"
REQUESTS_PER_STREAM="${REQUESTS_PER_STREAM:-36}"
IMAGE="${IMAGE:-ghcr.io/vllm-project/guidellm:v0.8.1}"
DEPLOYER_NAMESPACE="${DEPLOYER_NAMESPACE:-default}"
DEPLOYER_POD="${DEPLOYER_POD:-maas-deployer}"
SA_NAME="${SA_NAME:-default}"
# The gateway authenticates the api-keys request against the openshift-ingress
# namespace SA — NOT the benchmark namespace (unlike create_maas_token).
TOKEN_NAMESPACE="${TOKEN_NAMESPACE:-openshift-ingress}"
TOKEN_PATH_IN_POD="/tmp/maas-sa-token"

if [ -z "${GATEWAY_URL:-}" ]; then
    CLUSTER_DOMAIN=$(oc get ingresses.config.openshift.io cluster -o jsonpath='{.spec.domain}')
    GATEWAY_URL="https://maas.${CLUSTER_DOMAIN}"
fi
CONNECT_TO="${CONNECT_TO:-${GATEWAY_URL#https://}:443:maas-default-gateway-openshift-default.openshift-ingress.svc.cluster.local:443}"
ENDPOINT="${ENDPOINT:-${GATEWAY_URL}/${NAMESPACE}/${LLMISVC_NAME}}"
SUBSCRIPTION="${SUBSCRIPTION:-${NAMESPACE}-${LLMISVC_NAME}-subscription}"

LOG_DIR="${LOG_DIR:-$(pwd)/${JOB_NAME}-logs-$(date +%Y%m%d-%H%M%S)}"

echo "endpoint:      ${ENDPOINT}"
echo "job:           ${JOB_NAME} (${REPLICAS} replicas x ${RATE} streams = $((REPLICAS * RATE)) users)"
echo "logs:          ${LOG_DIR}"
echo

# --- 1. Ephemeral MaaS API key (via the maas-deployer pod) ------------------

API_KEY_FILE=$(mktemp /tmp/maas-api-key-XXXXXX.key)
trap 'rm -f "$API_KEY_FILE"' EXIT
chmod 600 "$API_KEY_FILE"

create_api_key() {
    local sa_token payload response api_key
    # SA token: value only in stdout captured here, never printed
    sa_token=$(oc create token "$SA_NAME" -n "$TOKEN_NAMESPACE")
    printf '%s' "$sa_token" | oc exec -i -n "$DEPLOYER_NAMESPACE" "$DEPLOYER_POD" -- \
        sh -c "cat > ${TOKEN_PATH_IN_POD}"

    payload='{"name":"forge-test-key","expiresIn":"'"${EXPIRES_IN}"'","ephemeral":true,"subscription":"'"${SUBSCRIPTION}"'"}'
    # The SA token is referenced via $(cat ...) and substituted inside the pod
    # only. The Authorization header MUST be in double quotes (not single) so
    # that the pod shell actually runs the substitution — single quotes would
    # send the literal "$(cat ...)" string as the Bearer value and get a 401.
    # The response (which holds the API key) is captured, never printed.
    response=$(oc exec -n "$DEPLOYER_NAMESPACE" "$DEPLOYER_POD" -- sh -c \
        "curl -sS -k -X POST --connect-to '${CONNECT_TO}' '${GATEWAY_URL}/maas-api/v1/api-keys' \
         -H 'Content-Type: application/json' -H \"Authorization: Bearer \$(cat ${TOKEN_PATH_IN_POD})\" \
         -d '${payload}'")

    # On failure, the response holds an error body (not a secret) — print it
    # to make failures like a 401 self-explanatory.
    api_key=$(printf '%s' "$response" | python3 -c 'import json,sys; print(json.load(sys.stdin)["key"])' 2>/dev/null) || {
        echo "ERROR: MaaS API key creation failed, gateway response:" >&2
        printf '%s\n' "${response:-<empty>}" >&2
        return 1
    }
    printf '%s' "$api_key" > "$API_KEY_FILE"

    # CONNLINK-2020: keys longer than ~1 kB silently disable the authorino
    # apiKeyValidation/auth-valid caches — worth knowing when chasing 500s.
    echo "MaaS API key created ($(wc -c < "$API_KEY_FILE") bytes)"
}

# --- 2. Job manifest ---------------------------------------------------------
# Mirrors what the Forge toolbox renders for the same parameters: an Indexed
# Job, backoffLimit 0, one guidellm container per replica, API key mounted
# from the Secret and exported as GUIDELLM__SPEC__BACKEND__API_KEY.
# The benchmark JSON is written to an emptyDir and left behind — only the
# pod logs are collected.

render_job_manifest() {
    cat <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: ${JOB_NAME}
  namespace: ${NAMESPACE}
spec:
  backoffLimit: 0
  completionMode: Indexed
  completions: ${REPLICAS}
  parallelism: ${REPLICAS}
  activeDeadlineSeconds: $((TIMEOUT + 600))
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: guidellm
          image: ${IMAGE}
          env:
            - name: USER
              value: guidellm
            - name: ENDPOINT_URL
              value: ${ENDPOINT}
            - name: RATE
              value: "${RATE}"
            - name: REQUESTS_PER_STREAM
              value: "${REQUESTS_PER_STREAM}"
          command: ["/bin/sh", "-c"]
          args:
            - |
              set -euxo pipefail
              mkdir -p /results
              # set +x around the key: xtrace would print the expanded API key
              # into the pod logs, which are captured and shared (same guard as
              # the Forge toolbox).
              set +x ; declare -x GUIDELLM__SPEC__BACKEND__API_KEY="\$(cat /auth-token/auth_token)" ; set -x
              exec /opt/app-root/bin/guidellm run \\
                --backend=kind=openai_http,target=\${ENDPOINT_URL},model=${MODEL},request_format=/v1/responses,validate_backend=false \\
                --data=kind=synthetic_text,prompt_tokens=256,output_tokens=128 \\
                --profile=kind=concurrent,streams=\${RATE},cooldown=0.1 \\
                --constraint=kind=max_requests,count=\$(( \${REQUESTS_PER_STREAM} * \${RATE} )) \\
                --tokenizer=kind=huggingface_auto,model=gpt2 \\
                --output=kind=json,path=/results/benchmarks-\${JOB_COMPLETION_INDEX}.json
          volumeMounts:
            - name: results
              mountPath: /results
            - name: auth-token
              mountPath: /auth-token
              readOnly: true
      volumes:
        - name: results
          emptyDir: {}
        - name: auth-token
          secret:
            secretName: ${SECRET_NAME}
EOF
}

# --- 3. Run -------------------------------------------------------------------

if [ -n "${DRY_RUN:-}" ]; then
    render_job_manifest
    echo "# DRY_RUN: no API key created, nothing applied" >&2
    exit 0
fi

echo "=== Creating MaaS API key (subscription: ${SUBSCRIPTION}) ==="
create_api_key

echo
echo "=== Launching guidellm benchmark ==="
oc delete secret "$SECRET_NAME" -n "$NAMESPACE" --ignore-not-found=true >/dev/null
oc create secret generic "$SECRET_NAME" --from-file=auth_token="$API_KEY_FILE" -n "$NAMESPACE" >/dev/null
oc delete job "$JOB_NAME" -n "$NAMESPACE" --ignore-not-found=true >/dev/null
# Job deletion garbage-collects the pods asynchronously — delete them directly
# too, so a lingering old pod can't pollute the log capture below.
oc delete pods -n "$NAMESPACE" -l "job-name=${JOB_NAME}" --ignore-not-found=true >/dev/null
render_job_manifest | oc apply -f - >/dev/null
echo "Job ${JOB_NAME} created"

# --- 4. Wait for completion ---------------------------------------------------

echo
echo "Waiting for the job to finish (timeout: ${TIMEOUT}s)..."
deadline=$((SECONDS + TIMEOUT))
job_failed=0
while :; do
    # oc jsonpath emits no trailing newline; the herestring adds one, so `read`
    # cannot fail on an unterminated line (which `set -e` would turn fatal).
    # A failed `oc get` (job deleted outside this script) breaks out below
    # instead of silently polling until the timeout.
    if ! status=$(oc get job "$JOB_NAME" -n "$NAMESPACE" \
        -o 'jsonpath={.status.succeeded}|{.status.failed}|{.status.active}' 2>/dev/null); then
        echo "ERROR: job ${JOB_NAME} not found — deleted outside this script?" >&2
        job_failed=1
        break
    fi
    IFS='|' read -r succeeded failed active <<< "$status" || true
    succeeded=${succeeded:-0}
    failed=${failed:-0}
    active=${active:-0}

    if [ "$failed" -gt 0 ]; then
        echo "Job FAILED (${failed} failed replicas, ${succeeded}/${REPLICAS} succeeded)"
        job_failed=1
        break
    fi
    if [ "$active" -eq 0 ] && [ "$succeeded" -gt 0 ]; then
        echo "Job completed (${succeeded}/${REPLICAS} replicas succeeded)"
        break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        echo "TIMEOUT waiting for job ${JOB_NAME} (active=${active}, succeeded=${succeeded})"
        echo "Pods may still be running — captured logs are partial, and the job is"
        echo "deleted at the end of this script (KEEP=1 would have kept it)."
        job_failed=1
        break
    fi
    echo "  waiting: ${active} active, ${succeeded}/${REPLICAS} succeeded, ${failed} failed (elapsed ${SECONDS}s)"
    sleep 15
done

# --- 5. Capture pod logs (always, even on failure/timeout) --------------------

mkdir -p "$LOG_DIR"
for pod in $(oc get pods -n "$NAMESPACE" -l "job-name=${JOB_NAME}" -o name); do
    pod_name=${pod#pod/}
    echo "capturing logs: ${pod_name}"
    oc logs -n "$NAMESPACE" "$pod_name" > "${LOG_DIR}/${pod_name}.log" 2>&1 || true
done
oc get pods -n "$NAMESPACE" -l "job-name=${JOB_NAME}" -o wide > "${LOG_DIR}/pods.txt" || true

echo
echo "logs captured in: ${LOG_DIR}"

# --- 6. Cleanup ----------------------------------------------------------------

if [ -z "${KEEP:-}" ]; then
    oc delete job "$JOB_NAME" -n "$NAMESPACE" --ignore-not-found=true >/dev/null
    oc delete secret "$SECRET_NAME" -n "$NAMESPACE" --ignore-not-found=true >/dev/null
    echo "job and secret deleted (KEEP=1 to keep them next time)"
else
    echo "job and secret kept for inspection"
fi

exit "$job_failed"
