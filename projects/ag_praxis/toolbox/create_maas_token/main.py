from __future__ import annotations

import json
import logging
import os
import shlex
import tempfile

from projects.core.dsl import always, entrypoint, execute_tasks, task, user_notification
from projects.core.dsl.utils.k8s import best_effort_oc, oc, oc_exec

logger = logging.getLogger("DSL")

POD_NAME = "maas-token-creator"
POD_IMAGE = "registry.redhat.io/openshift4/ose-cli:latest"
TOKEN_PATH_IN_POD = "/tmp/maas-sa-token"

# curl -w format appended after the response body: a newline, then the HTTP
# status as "FORGE_HTTP_STATUS:<code>". The status is safe to log; the body
# never is (it contains the API key on success).
CURL_STATUS_WRITE_OUT = r"\nFORGE_HTTP_STATUS:%{http_code}"
STATUS_MARKER = "\nFORGE_HTTP_STATUS:"


@entrypoint
def run(
    *,
    namespace: str,
    gateway_url: str,
    curl_connect_to: str,
    subscription_name: str,
    sa_name: str = "default",
):
    """Create an ephemeral MaaS API key from a short-lived pod.

    A temporary pod is created in `namespace`, used to request the API key
    from the MaaS gateway, and deleted afterwards. The API key is written to
    a local temp file. The file path is returned via ctx.api_key_file_path,
    and its length in bytes via ctx.api_key_length (never the key itself).

    Args:
        namespace: Namespace for the temporary pod and of the ServiceAccount
            used for authentication.
        gateway_url: MaaS gateway URL (https://hostname).
        curl_connect_to: curl --connect-to value (hostname:443:svc) for in-cluster routing.
        subscription_name: MaaS subscription name for the API key.
        sa_name: ServiceAccount name to create the token for.
    """
    return execute_tasks(locals())


@task
def create_pod(args, ctx):
    """Create the temporary pod used to talk to the MaaS gateway."""
    best_effort_oc(
        "delete",
        "pod",
        POD_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        "--force",
        "--grace-period=0",
    )

    oc(
        "run",
        POD_NAME,
        f"--image={POD_IMAGE}",
        "-n",
        args.namespace,
        "--restart=Never",
        "--command",
        "--",
        "sleep",
        "inf",
    )

    oc(
        "wait",
        "pod",
        POD_NAME,
        "-n",
        args.namespace,
        "--for=condition=Ready",
        "--timeout=120s",
    )

    return f"Pod {POD_NAME} is ready"


@task
def create_sa_token(args, ctx):
    """Create a ServiceAccount token and write it into the pod."""
    ctx.api_key_length = 0  # set by request_maas_token; default for callers

    token_cmd = f"oc create token {shlex.quote(args.sa_name)} -n {shlex.quote(args.namespace)}"
    # Safe to log: the SA token is only in the command's stdout, which
    # handled_secretly keeps out of the logs — the text carries no secret.
    logger.info(f"<safe command> {token_cmd}")

    token_result = oc(
        "create",
        "token",
        args.sa_name,
        "-n",
        args.namespace,
        handled_secretly=True,
    )
    sa_token = token_result.stdout.strip()

    copy_cmd = (
        f"oc -n {shlex.quote(args.namespace)} exec -i"
        f" {shlex.quote(POD_NAME)} -- sh -c {shlex.quote(f'cat > {TOKEN_PATH_IN_POD}')}"
    )
    # Safe to log: the SA token travels via stdin (input_text), never via the
    # command text.
    logger.info(f"<safe command> {copy_cmd}")

    oc(
        "-n",
        args.namespace,
        "exec",
        "-i",
        POD_NAME,
        "--",
        "sh",
        "-c",
        f"cat > {TOKEN_PATH_IN_POD}",
        input_text=sa_token,
        handled_secretly=True,
    )

    return "SA token created and copied to pod"


@task
def request_maas_token(args, ctx):
    """Request an ephemeral authentication token from the MaaS gateway."""
    # "1h" is the gateway's maximum for ephemeral keys: anything longer is
    # rejected with "ephemeral key expiration (...) cannot exceed 1h0m0s".
    # Long-running callers must refresh the key instead of asking for more.
    payload = json.dumps(
        {
            "name": "forge-test-key",
            "expiresIn": "1h",
            "ephemeral": True,
            "subscription": args.subscription_name,
        }
    )

    curl_cmd = (
        f"curl -sS -k -X POST --connect-to {shlex.quote(args.curl_connect_to)}"
        f" {shlex.quote(args.gateway_url + '/maas-api/v1/api-keys')}"
        f" -H 'Content-Type: application/json'"
        f' -H "Authorization: Bearer $(cat {TOKEN_PATH_IN_POD})"'
        f" -w {shlex.quote(CURL_STATUS_WRITE_OUT)}"
        f" -d {shlex.quote(payload)}"
    )
    # Safe to log: the SA token is referenced via $(cat ...), only substituted
    # inside the pod at runtime — it never appears in the command text.
    # The response (which contains the API key) must never be logged, but its
    # HTTP status is extracted and reported on failure.
    logger.info(f"Requesting MaaS API key: {curl_cmd}")
    logger.info(f"<safe command> {curl_cmd}")

    result = oc_exec(
        "sh",
        "-c",
        curl_cmd,
        namespace=args.namespace,
        pod=POD_NAME,
        handled_secretly=True,
    )

    if STATUS_MARKER in result.stdout:
        body, _, status = result.stdout.rpartition(STATUS_MARKER)
        http_status = status.strip()
    else:
        body = result.stdout
        http_status = "unknown"

    if not body.strip():
        raise RuntimeError(
            f"MaaS API key creation returned empty response "
            f"(http_status={http_status}, "
            f"url={args.gateway_url}/maas-api/v1/api-keys, "
            f"subscription={args.subscription_name})"
        )

    try:
        response = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"MaaS API key creation returned a non-JSON response (http_status={http_status})"
        ) from exc

    api_key = response.get("key")
    if not api_key:
        raise RuntimeError(
            f"Failed to create MaaS API key: response did not contain 'key' "
            f"(http_status={http_status})"
        )

    fd = tempfile.mkstemp(prefix="maas-api-key-", suffix=".key")
    os.write(fd[0], api_key.encode())
    os.close(fd[0])
    ctx.api_key_file_path = fd[1]

    api_key_length = len(api_key.encode())
    ctx.api_key_length = api_key_length
    logger.info(f"API key length: {api_key_length} bytes")

    # CONNLINK-2020: authorino's evaluator cache (freecache) silently refuses
    # entries larger than 1/1024 of its size — 1 kB at the default 1 MB. The
    # apiKeyValidation/auth-valid cache keys of maas-gateway-auth embed the raw
    # API key, so a key longer than ~1 kB disables those caches with no trace
    # in authorino's logs or metrics. Only the length is logged, never the key.
    if api_key_length > 1000:
        message = (
            f"The MaaS API key is {api_key_length} bytes long.\n"
            "\n"
            "Authorino's evaluator cache (freecache) silently refuses entries\n"
            "larger than 1/1024 of its size — 1 kB at the default 1 MB\n"
            "evaluatorCacheSize. The apiKeyValidation and auth-valid cache keys of\n"
            "the MaaS AuthPolicy embed the raw API key, so with a key this long\n"
            "those caches store nothing and every request pays the full\n"
            "authentication pipeline, with no trace in authorino's logs or metrics\n"
            "(CONNLINK-2020).\n"
            "\n"
            "Raise spec.evaluatorCacheSize on the Authorino CR to make the caches\n"
            "effective.\n"
        )
        user_notification.warning("maas-api-key-too-long", message)
        logger.warning(
            f"API key is {api_key_length} bytes: authorino cache entries are capped "
            f"at 1/1024 of evaluatorCacheSize (1 kB at the default 1 MB), so the "
            f"apiKeyValidation/auth-valid caches will silently not store anything "
            f"(CONNLINK-2020). Raise spec.evaluatorCacheSize on the Authorino CR."
        )

    return f"API key written to {fd[1]} (length: {api_key_length} bytes, HTTP {http_status})"


@always
@task
def delete_pod(args, ctx):
    """Delete the temporary pod."""
    best_effort_oc(
        "delete",
        "pod",
        POD_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        "--force",
        "--grace-period=0",
    )
    return f"Deleted pod {POD_NAME}"


if __name__ == "__main__":
    run.main()
