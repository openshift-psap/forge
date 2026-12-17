#!/usr/bin/bash

set -o pipefail
set -o errexit
set -o nounset
set -o errtrace

API_KEY=$(cat "$1")

PATH_SUFFIX="${PATH_SUFFIX:-/v1/chat/completions}"

ENDPOINT="${ENDPOINT:-https://maas.apps.kpouget-llmd.ibm.rhperfscale.org/forge-praxis/sim-llm-maas}"

MODEL="${MODEL:-simulated-model}"

URL="${ENDPOINT%/}${PATH_SUFFIX}"

BODY='{"model": "'$MODEL'", "messages": [{"role": "user", "content": "Reply with one short sentence."}], "max_tokens": 32, "temperature": 0.7, "stream": true}'

while curl --show-headers $URL -k  -H "Authorization: Bearer $API_KEY" -d "$BODY" -Ssf --fail-with-body -L
do 
  echo ---
done
