#!/bin/bash
# One-off override of the maas-api and maas-controller images on kpouget-llmd.
#
# Why the images cannot be set through a CR:
#   maas-controller Deployment (redhat-ods-applications) is owned by the
#   AIGateway CR (default-aigateway), applied by the ai-gateway-controller
#   from kustomize manifests pinned to the RHOAI release — no image field on
#   the AIGateway/Platform/Config CRs, only managementState.
#   maas-api Deployment (redhat-ai-gateway-infra) is owned by the maas
#   Config CR (default), applied by maas-controller — again no image knob.
#   The image digests live in the RELATED_IMAGE_ODH_MAAS_* env vars of the
#   rhods-operator and ai-gateway-operator deployments.
#
# What this script does instead (one-off, tolerated by the reconcilers):
#   - maas-controller: patch the Deployment image directly. The
#     ai-gateway-controller only re-applies on AIGateway reconcile events
#     (quiet in the logs for hours), so the patch sticks until then.
#   - maas-api: set RELATED_IMAGE_ODH_MAAS_API_IMAGE on the maas-controller
#     Deployment (the var is defined there, empty — the standard RHOAI
#     operand-image late-binding pattern) so maas-controller itself deploys
#     the custom image on its ~5-min tenant resync, AND patch the maas-api
#     Deployment image directly so it is effective immediately.
#     CAVEAT: if maas-controller ignores the env var and bakes the digest,
#     it reverts the maas-api image within ~5 min — `status` detects that;
#     re-run `apply` or report back.
#
# unset restores the digests the ai-gateway-operator carries for the
# installed RHOAI version (RELATED_IMAGE_ODH_MAAS_*), so no state from the
# apply time is needed.
#
# Usage:
#   ./maas-image-override.sh apply    # set the custom images, wait for rollouts
#   ./maas-image-override.sh status   # read-only: current vs desired vs stock
#   ./maas-image-override.sh unset    # restore the stock RHOAI images
#
# Env overrides: MAAS_API_IMAGE, MAAS_CONTROLLER_IMAGE, APP_NS, INFRA_NS.

set -euo pipefail

MAAS_API_IMAGE="${MAAS_API_IMAGE:-quay.io/rh-ee-hloboda/authorino_3.6:maas-api}"
MAAS_CONTROLLER_IMAGE="${MAAS_CONTROLLER_IMAGE:-quay.io/rh-ee-hloboda/authorino_3.6:maas-controller}"

APP_NS="${APP_NS:-redhat-ods-applications}"          # maas-controller, ai-gateway-operator
INFRA_NS="${INFRA_NS:-redhat-ai-gateway-infra}"      # maas-api
API_ENV_VAR="RELATED_IMAGE_ODH_MAAS_API_IMAGE"

CONTROLLER_NAME="maas-controller"
CONTROLLER_CONTAINER="manager"
API_NAME="maas-api"
API_CONTAINER="maas-api"
OPERATOR_NAME="ai-gateway-operator"

current_controller_image() {
    oc get deploy "$CONTROLLER_NAME" -n "$APP_NS" \
        -o "jsonpath={.spec.template.spec.containers[?(@.name=='$CONTROLLER_CONTAINER')].image}"
}

current_api_image() {
    oc get deploy "$API_NAME" -n "$INFRA_NS" \
        -o "jsonpath={.spec.template.spec.containers[?(@.name=='$API_CONTAINER')].image}"
}

current_api_env() {
    oc get deploy "$CONTROLLER_NAME" -n "$APP_NS" \
        -o "jsonpath={.spec.template.spec.containers[?(@.name=='$CONTROLLER_CONTAINER')].env[?(@.name=='$API_ENV_VAR')].value}"
}

# The stock digests for the installed RHOAI version, as carried by the operator
stock_controller_image() {
    oc get deploy "$OPERATOR_NAME" -n "$APP_NS" \
        -o "jsonpath={.spec.template.spec.containers[0].env[?(@.name=='RELATED_IMAGE_ODH_MAAS_CONTROLLER_IMAGE')].value}"
}

stock_api_image() {
    oc get deploy "$OPERATOR_NAME" -n "$APP_NS" \
        -o "jsonpath={.spec.template.spec.containers[0].env[?(@.name=='RELATED_IMAGE_ODH_MAAS_API_IMAGE')].value}"
}

wait_rollouts() {
    oc rollout status "deploy/$CONTROLLER_NAME" -n "$APP_NS" --timeout=300s
    oc rollout status "deploy/$API_NAME" -n "$INFRA_NS" --timeout=300s
}

do_apply() {
    echo "Applying custom images:"
    echo "  maas-controller: $MAAS_CONTROLLER_IMAGE"
    echo "  maas-api:        $MAAS_API_IMAGE"
    echo

    oc set image "deploy/$CONTROLLER_NAME" -n "$APP_NS" \
        "$CONTROLLER_CONTAINER=$MAAS_CONTROLLER_IMAGE"
    # late-binding override honored by maas-controller when it (re)deploys maas-api
    oc set env "deploy/$CONTROLLER_NAME" -n "$APP_NS" \
        "$API_ENV_VAR=$MAAS_API_IMAGE"
    # immediate effect, without waiting for the maas-controller resync
    oc set image "deploy/$API_NAME" -n "$INFRA_NS" "$API_CONTAINER=$MAAS_API_IMAGE"

    wait_rollouts
    echo
    echo "Done. Check for reconciliation drift with: $0 status"
}

do_unset() {
    local stock_controller stock_api
    stock_controller=$(stock_controller_image)
    stock_api=$(stock_api_image)
    if [[ -z "$stock_controller" || -z "$stock_api" ]]; then
        echo "ERROR: could not read the stock images from $OPERATOR_NAME (RELATED_IMAGE_ODH_MAAS_*)" >&2
        exit 1
    fi

    echo "Restoring stock images:"
    echo "  maas-controller: $stock_controller"
    echo "  maas-api:        $stock_api"
    echo

    oc set image "deploy/$CONTROLLER_NAME" -n "$APP_NS" \
        "$CONTROLLER_CONTAINER=$stock_controller"
    # back to the original empty value (the aigateway manager applies it empty)
    oc set env "deploy/$CONTROLLER_NAME" -n "$APP_NS" "$API_ENV_VAR="
    oc set image "deploy/$API_NAME" -n "$INFRA_NS" "$API_CONTAINER=$stock_api"

    wait_rollouts
    echo
    echo "Done. The reconcilers will re-assert these values on their next pass."
}

do_status() {
    local cur_controller cur_api cur_env stock_controller stock_api
    cur_controller=$(current_controller_image)
    cur_api=$(current_api_image)
    cur_env=$(current_api_env)
    stock_controller=$(stock_controller_image)
    stock_api=$(stock_api_image)

    echo "maas-controller ($APP_NS/$CONTROLLER_NAME):"
    echo "  current: $cur_controller"
    echo "  custom:  $MAAS_CONTROLLER_IMAGE"
    echo "  stock:   $stock_controller"
    echo
    echo "maas-api ($INFRA_NS/$API_NAME):"
    echo "  current:           $cur_api"
    echo "  custom:            $MAAS_API_IMAGE"
    echo "  stock:             $stock_api"
    echo "  controller env:    $API_ENV_VAR='${cur_env:-<unset>}'"
    echo

    local state="NOT SET"
    if [[ "$cur_controller" == "$MAAS_CONTROLLER_IMAGE" ]] &&
        [[ "$cur_api" == "$MAAS_API_IMAGE" ]]; then
        state="IN EFFECT"
    elif [[ "$cur_controller" == "$stock_controller" ]] &&
        [[ "$cur_api" == "$stock_api" ]]; then
        state="STOCK"
    else
        state="DRIFTED (neither custom nor stock — a reconciler may have partially reverted; re-run apply or unset)"
    fi
    echo "Override state: $state"
}

case "${1:-}" in
    apply) do_apply ;;
    unset) do_unset ;;
    status) do_status ;;
    *)
        echo "Usage: $0 {apply|unset|status}" >&2
        exit 1
        ;;
esac
