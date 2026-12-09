#!/usr/bin/env python3
"""
Kubeadmin Credentials Rotation Toolbox

Rotates the kubeadmin password of the connected OpenShift cluster, then
verifies that the new password is actually accepted by the cluster OAuth
server (propagation of the new credential can take a while).

Two storage formats are supported, detected automatically:

- bcrypt hash (recent OpenShift, e.g. 4.21): the kube-system/kubeadmin secret
  stores a bcrypt hash of the password under the 'kubeadmin' key. The new
  password is generated locally and only its bcrypt hash is patched into the
  secret (through stdin, with secret handling): the password itself never
  leaves the local machine.

- plaintext password (older OpenShift): the secret stores the password under
  the 'password' key. The secret is deleted and the authentication operator
  recreates it with a new randomly-generated password, which is then read back.

NEVER delete the secret on a bcrypt-hash cluster: the operator would generate
a new random password and store only its hash - the plaintext would be lost
forever, and the kubeadmin password would be unusable until a known hash is
set again.

The new password is written to a local file with 0600 permissions. This
command is intended to run locally, from a terminal authenticated against the
target cluster. The password and its hash are never logged and never written
under the artifact directory.

Run 'create-kubeadmin-kubeconfig' first to hold a second, independent admin
credential before invalidating the old password: its client certificate
bypasses OAuth entirely and can recover the new password from the cluster if
this file is lost.
"""

import base64
import hashlib
import hmac
import logging
import os
import secrets
import tempfile
from pathlib import Path

import bcrypt
import requests
import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json, oc_resource_exists

logger = logging.getLogger("TOOLBOX")

KUBEADMIN_SECRET_NAME = "kubeadmin"
KUBEADMIN_SECRET_NAMESPACE = "kube-system"
KUBEADMIN_USER = "kubeadmin"

# legacy format (older OpenShift): plaintext password
KUBEADMIN_PASSWORD_KEY = "password"
# recent format (e.g. OCP 4.21): bcrypt hash of the password
KUBEADMIN_HASH_KEY = "kubeadmin"

STORAGE_FORMAT_PLAINTEXT = "plaintext"
STORAGE_FORMAT_BCRYPT_HASH = "bcrypt-hash"

# consecutive consistent reads required to trust that the authentication
# operator accepted the patched hash (it would overwrite it within seconds
# if it rejected external patches)
HASH_CONFIRMATIONS = 3


@entrypoint
def run(password_file: str) -> int:
    """
    Rotate the kubeadmin credentials of the connected cluster

    Generates a new kubeadmin password, activates it, and verifies that the
    cluster OAuth server accepts it:
    - on clusters storing a bcrypt hash in the kubeadmin secret, the hash of
      the new password is patched into the secret
    - on clusters storing the password itself, the secret is deleted and the
      authentication operator recreates it with a new password

    Args:
        password_file: Local output file for the new kubeadmin password (written with 0600 permissions)
    """

    execute_tasks(locals())
    return 0


@task
def validate_parameters(args, ctx):
    """Validate the output password file path"""

    password_file = Path(args.password_file).expanduser().resolve()

    if str(password_file) == "/":
        raise ValueError(f"Invalid password_file path: {args.password_file}")

    if args.artifact_dir:
        artifact_dir = Path(args.artifact_dir).resolve()
        if artifact_dir == password_file or artifact_dir in password_file.parents:
            raise ValueError(
                f"password_file must not be under the artifact directory ({artifact_dir}) "
                "- artifact directories are public"
            )

    parent = password_file.parent
    if not parent.is_dir():
        raise FileNotFoundError(f"Parent directory of password_file does not exist: {parent}")

    ctx.password_file_path = password_file

    return f"New kubeadmin password will be written to {ctx.password_file_path}"


@task
def inspect_kubeadmin_secret(args, ctx):
    """Inspect the kubeadmin secret and detect its storage format"""

    exists = oc_resource_exists(
        "secret", KUBEADMIN_SECRET_NAME, namespace=KUBEADMIN_SECRET_NAMESPACE
    )
    if not exists:
        raise RuntimeError(
            f"Secret {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} not found - "
            "the cluster likely has an identity provider configured, in which case the "
            "authentication operator removed kubeadmin and its password cannot be rotated"
        )

    secret = oc_get_json(
        "secret",
        name=KUBEADMIN_SECRET_NAME,
        namespace=KUBEADMIN_SECRET_NAMESPACE,
        handled_secretly=True,
    )
    data = secret.get("data", {})

    if KUBEADMIN_PASSWORD_KEY in data:
        ctx.storage_format = STORAGE_FORMAT_PLAINTEXT
        # keep only a digest of the current password, to later verify the
        # rotation actually happened - the password itself is never stored
        old_password = base64.b64decode(data[KUBEADMIN_PASSWORD_KEY])
        ctx.old_password_digest = hashlib.sha256(old_password).hexdigest()
        return "kubeadmin secret stores a plaintext password (legacy format)"

    if KUBEADMIN_HASH_KEY in data:
        old_hash = base64.b64decode(data[KUBEADMIN_HASH_KEY])
        if not old_hash.startswith(b"$2"):
            raise RuntimeError(
                f"Unexpected value in {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME}"
                f"[{KUBEADMIN_HASH_KEY}] - not a bcrypt hash, refusing to rotate"
            )
        ctx.storage_format = STORAGE_FORMAT_BCRYPT_HASH
        return "kubeadmin secret stores a bcrypt password hash"

    raise RuntimeError(
        f"Secret {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} has neither a "
        f"'{KUBEADMIN_PASSWORD_KEY}' nor a '{KUBEADMIN_HASH_KEY}' data key - "
        "unknown storage format, refusing to rotate"
    )


@task
def extract_cluster_info(args, ctx):
    """Extract the API server URL and CA certificate from the current kubeconfig"""

    result = oc(
        "config",
        "view",
        "--minify",
        "-o",
        "jsonpath={.clusters[0].cluster.server}",
        log_stdout=False,
    )
    ctx.api_server = result.stdout.strip()
    if not ctx.api_server:
        raise RuntimeError("Could not extract API server URL from current kubeconfig")

    result = oc(
        "config",
        "view",
        "--minify",
        "--flatten",
        "-o",
        "jsonpath={.clusters[0].cluster.certificate-authority-data}",
        log_stdout=False,
    )
    ctx.ca_data = result.stdout.strip()

    if not ctx.ca_data:
        if _is_insecure_context():
            logger.warning(
                "No CA certificate in current kubeconfig - TLS verification will be skipped"
            )
        else:
            raise RuntimeError(
                "Could not extract the cluster CA certificate from current kubeconfig"
            )

    return f"Extracted cluster info: API server {ctx.api_server}"


def _is_insecure_context() -> bool:
    """Determine if the current kubeconfig context skips TLS verification."""

    result = oc(
        "config",
        "view",
        "--minify",
        "-o",
        "jsonpath={.clusters[0].cluster.insecure-skip-tls-verify}",
        log_stdout=False,
        check=False,
    )

    return result.stdout.strip() == "true"


@task
def generate_new_password(args, ctx):
    """Generate the new kubeadmin password locally (bcrypt-hash storage)"""

    if ctx.storage_format != STORAGE_FORMAT_BCRYPT_HASH:
        return "Plaintext storage - the authentication operator will generate the new password"

    # generated in memory, kept in the in-memory task context, never logged;
    # only written to the output file by write_new_password
    ctx.new_password = secrets.token_urlsafe(24)

    return "Generated a new random kubeadmin password"


@task
def apply_new_password_hash(args, ctx):
    """Patch the kubeadmin secret with the bcrypt hash of the new password"""

    if ctx.storage_format != STORAGE_FORMAT_BCRYPT_HASH:
        return "Plaintext storage - the secret will be deleted and recreated instead"

    password_hash = bcrypt.hashpw(ctx.new_password.encode(), bcrypt.gensalt(rounds=10))
    ctx.new_password_hash = password_hash

    secret_manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": KUBEADMIN_SECRET_NAME,
            "namespace": KUBEADMIN_SECRET_NAMESPACE,
        },
        "type": "Opaque",
        "data": {KUBEADMIN_HASH_KEY: base64.b64encode(password_hash).decode()},
    }

    # apply through stdin with secret handling: the hash never appears in the
    # logs and nothing is written to the artifact directory
    oc(
        "apply",
        "-f",
        "-",
        input_text=yaml.safe_dump(secret_manifest, sort_keys=False),
        handled_secretly=True,
    )

    return "Patched the kubeadmin secret with the bcrypt hash of the new password"


@task
def invalidate_old_password(args, ctx):
    """Delete the kubeadmin secret to invalidate the current password (plaintext storage)"""

    if ctx.storage_format != STORAGE_FORMAT_PLAINTEXT:
        return "Bcrypt-hash storage - the patched hash already replaced the credential"

    oc("delete", "secret", KUBEADMIN_SECRET_NAME, "-n", KUBEADMIN_SECRET_NAMESPACE)

    return (
        f"Deleted {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} - "
        "the authentication operator will recreate it with a new password"
    )


@retry(attempts=30, delay=2, backoff=1.0)
@task
def wait_for_new_password(args, ctx):
    """Wait for the new password to be active"""

    secret = oc_get_json(
        "secret",
        name=KUBEADMIN_SECRET_NAME,
        namespace=KUBEADMIN_SECRET_NAMESPACE,
        ignore_not_found=True,
        handled_secretly=True,
    )
    if secret is None:
        return (
            False,
            f"Secret {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} not recreated yet",
        )

    data = secret.get("data", {})

    if ctx.storage_format == STORAGE_FORMAT_BCRYPT_HASH:
        current_hash = base64.b64decode(data.get(KUBEADMIN_HASH_KEY, ""))
        if not hmac.compare_digest(current_hash, ctx.new_password_hash):
            return False, "kubeadmin secret does not hold the new password hash"

        ctx.hash_confirmations = getattr(ctx, "hash_confirmations", 0) + 1
        if ctx.hash_confirmations < HASH_CONFIRMATIONS:
            return (
                False,
                f"New password hash present (confirmation {ctx.hash_confirmations}/{HASH_CONFIRMATIONS})",
            )

        return f"New password hash active (confirmed on {HASH_CONFIRMATIONS} consecutive reads)"

    password_b64 = data.get(KUBEADMIN_PASSWORD_KEY)
    if not password_b64:
        return (
            False,
            f"Secret {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} recreated "
            "but password not populated yet",
        )

    new_password = base64.b64decode(password_b64)
    if hashlib.sha256(new_password).hexdigest() == ctx.old_password_digest:
        return False, "kubeadmin secret still holds the previous password"

    return (
        f"Secret {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} recreated with a new password"
    )


def _extract_rotated_password(ctx):
    """Fetch the operator-generated password from the recreated secret (plaintext storage)"""

    secret = oc_get_json(
        "secret",
        name=KUBEADMIN_SECRET_NAME,
        namespace=KUBEADMIN_SECRET_NAMESPACE,
        handled_secretly=True,
    )
    password_b64 = secret.get("data", {}).get(KUBEADMIN_PASSWORD_KEY)
    if not password_b64:
        raise RuntimeError(
            f"Secret {KUBEADMIN_SECRET_NAMESPACE}/{KUBEADMIN_SECRET_NAME} has no password field"
        )

    password = base64.b64decode(password_b64).decode("utf-8")

    if hashlib.sha256(password.encode()).hexdigest() == ctx.old_password_digest:
        raise RuntimeError("Fetched password matches the previous one - rotation did not happen")

    return password


@task
def write_new_password(args, ctx):
    """Write the new password to the output file with 0600 permissions"""

    if ctx.storage_format == STORAGE_FORMAT_BCRYPT_HASH:
        password = ctx.new_password
    else:
        password = _extract_rotated_password(ctx)

    if not password:
        raise RuntimeError("New kubeadmin password is empty")

    # kept in the in-memory task context for verify_new_password_login,
    # never logged
    ctx.kubeadmin_password = password

    with open(ctx.password_file_path, "w") as f:
        f.write(password + "\n")

    os.chmod(ctx.password_file_path, 0o600)

    return f"Wrote new kubeadmin password to {ctx.password_file_path} (permissions: 0600)"


def _oauth_authorize_request(ctx, headers):
    """Send a request to the OAuth authorize endpoint, with cluster TLS verification.

    The cluster CA is public material, but still written outside the artifact
    directory and deleted right after use.
    """

    url = (
        f"{ctx.api_server.rstrip('/')}/oauth/authorize"
        "?response_type=token&client_id=openshift-challenging-client"
    )

    ca_file = None
    try:
        verify_tls = True
        if ctx.ca_data:
            ca_file = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False)
            ca_file.write(base64.b64decode(ctx.ca_data).decode())
            ca_file.close()
            verify_tls = ca_file.name
        else:
            verify_tls = False  # insecure development context

        return requests.get(
            url,
            headers=headers,
            verify=verify_tls,
            allow_redirects=False,
            timeout=30,
        )
    finally:
        if ca_file:
            Path(ca_file.name).unlink(missing_ok=True)


@retry(attempts=30, delay=5, backoff=1.0)
@task
def check_password_login_served(args, ctx):
    """Check that the cluster serves password-based OAuth login at all"""

    # credential-less probe: on a cluster serving password logins, the OAuth
    # endpoint answers 401 with a WWW-Authenticate challenge. On clusters that
    # do not serve password logins (no identity providers, kubeadmin login not
    # wired), the request falls through to the API server RBAC handler, which
    # answers 403 for every request to /oauth/authorize - credentials are
    # irrelevant and no amount of waiting changes the answer.
    try:
        response = _oauth_authorize_request(ctx, headers={})
    except requests.RequestException as e:
        return False, f"Could not reach the OAuth server yet: {e}"

    if response.status_code == 401:
        return "Password login is served (basic-auth challenge received)"

    if response.status_code in (502, 503, 504):
        return False, f"OAuth server not ready yet (HTTP {response.status_code})"

    if response.status_code == 403:
        logger.warning(
            "The cluster does not serve password-based OAuth login "
            "(HTTP 403 on /oauth/authorize even without credentials) - the "
            "kubeadmin password cannot be verified nor used to log in"
        )
        ctx.password_login_served = False
        return (
            "Password login is NOT served by this cluster - skipping the "
            "verification. The rotation itself succeeded"
        )

    raise RuntimeError(
        f"Unexpected OAuth server response to the anonymous probe: HTTP {response.status_code}"
    )


@retry(attempts=120, delay=5, backoff=1.0)
@task
def verify_new_password_login(args, ctx):
    """Verify that the cluster OAuth server accepts the new kubeadmin password"""

    if not getattr(ctx, "password_login_served", True):
        return (
            "Skipped - this cluster does not serve password-based logins, the "
            "kubeadmin password cannot be verified"
        )

    # Same flow as 'oc login': challenge the OAuth server with the
    # openshift-challenging-client and HTTP basic authentication. The password
    # only travels in the Authorization header, in memory - never on a command
    # line. Redirects are not followed, so the access token issued on success
    # is never received nor logged.
    credentials = base64.b64encode(f"{KUBEADMIN_USER}:{ctx.kubeadmin_password}".encode()).decode()
    headers = {"Authorization": f"Basic {credentials}"}

    try:
        response = _oauth_authorize_request(ctx, headers=headers)
    except requests.RequestException as e:
        # the OAuth server may briefly cycle when the secret changes
        return False, f"Could not reach the OAuth server yet: {e}"

    if response.status_code == 401:
        return False, "New password not accepted yet (credential propagation delay)"

    if response.status_code in (200, 302):
        return f"New kubeadmin password accepted by the OAuth server (HTTP {response.status_code})"

    if response.status_code in (502, 503, 504):
        return False, f"OAuth server not ready yet (HTTP {response.status_code})"

    raise RuntimeError(
        f"Unexpected OAuth server response: HTTP {response.status_code} - "
        "check the authentication operator. Note: the rotation itself "
        f"completed, the new password was already written to {ctx.password_file_path}"
    )


@task
def display_usage_instructions(args, ctx):
    """Display usage instructions"""

    if not getattr(ctx, "password_login_served", True):
        print(
            f"""
# kubeadmin password rotated.

## WARNING: this cluster does not serve password-based logins
# (no identity providers, /oauth/authorize not served) - the kubeadmin
# password cannot be used to log in with 'oc login'.

## The effective admin credentials on this cluster are certificate-based:
# - kubeadmin client certificate kubeconfig (see 'create-kubeadmin-kubeconfig')
# - the system:admin kubeconfig from the installer

## Security notes:
- Password file has 0600 permissions - keep it out of version control and shared locations
- The previous kubeadmin password is now invalid
- Store {ctx.password_file_path} somewhere safe in case an identity provider
  is configured later: it would make the kubeadmin password usable again
"""
        )
        return "kubeadmin credentials rotated (login verification not applicable)"

    print(
        f"""
# kubeadmin password rotated and verified!

## Log in with the new password (from your own terminal):
oc login -u kubeadmin -p "$(cat {ctx.password_file_path})"

## Security notes:
- Password file has 0600 permissions - keep it out of version control and shared locations
- Delete {ctx.password_file_path} once the new password has been used or stored safely
- The previous kubeadmin password is now invalid
- OAuth tokens issued to kubeadmin before the rotation are still valid;
  to kill live kubeadmin sessions:
  oc delete oauthaccesstoken --field-selector=userName=kubeadmin
"""
    )

    return "kubeadmin credentials rotated"


if __name__ == "__main__":
    run.main()
