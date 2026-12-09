#!/usr/bin/env python3
"""
Kubeadmin Kubeconfig Generation Toolbox

Generates a kubeconfig file authenticating as the 'kubeadmin' user with a fresh
client certificate signed by the cluster (kubernetes.io/kube-apiserver-client signer).

The client key is generated in memory with the 'cryptography' library: it is
never written to disk outside the output kubeconfig file (0600 permissions),
never passed on a command line, and never logged.

This command is intended to run locally, from a terminal authenticated against
the target cluster with admin rights (required to approve the
CertificateSigningRequest). The certificate validity is controlled by the
cluster signing configuration.

Run this BEFORE rotating the kubeadmin password ('rotate-kubeadmin'): the
resulting kubeconfig authenticates with a client certificate, bypassing OAuth
entirely, and thus stays valid while the password (and any OAuth session
token) is being rotated.
"""

import base64
import logging
import os
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json, oc_resource_exists

logger = logging.getLogger("DSL")

KUBEADMIN_USER = "kubeadmin"
CSR_SIGNER_NAME = "kubernetes.io/kube-apiserver-client"
# Requesting a client certificate with the system:masters group is rejected by the
# API server ("use of kubernetes.io/kube-apiserver-client signer with system:masters
# group is not allowed"). The CSR subject is therefore limited to the kubeadmin
# identity, and cluster-admin rights are granted to that identity explicitly
# through a ClusterRoleBinding (see ensure_cluster_admin_rights).
KUBEADMIN_CLUSTERROLEBINDING_NAME = "kubeadmin-cluster-admin"


@entrypoint
def run(
    kubeconfig_file: str,
    *,
    csr_name: str = "kubeadmin-kubeconfig",
) -> int:
    """
    Generate a kubeconfig file for the kubeadmin user with a freshly signed client certificate

    Creates a client certificate signed by the cluster for the kubeadmin user
    and builds a kubeconfig file from it.

    Args:
        kubeconfig_file: Output file path for the kubeadmin kubeconfig (written with 0600 permissions)
        csr_name: Name of the CertificateSigningRequest created on the cluster
    """

    execute_tasks(locals())
    return 0


@task
def validate_parameters(args, ctx):
    """Validate the output kubeconfig file path"""

    kubeconfig_file = Path(args.kubeconfig_file).expanduser().resolve()

    if str(kubeconfig_file) == "/":
        raise ValueError(f"Invalid kubeconfig_file path: {args.kubeconfig_file}")

    if args.artifact_dir:
        artifact_dir = Path(args.artifact_dir).resolve()
        if artifact_dir == kubeconfig_file or artifact_dir in kubeconfig_file.parents:
            raise ValueError(
                f"kubeconfig_file must not be under the artifact directory ({artifact_dir}) "
                "- artifact directories are public"
            )

    parent = kubeconfig_file.parent
    if not parent.is_dir():
        raise FileNotFoundError(f"Parent directory of kubeconfig_file does not exist: {parent}")

    ctx.kubeconfig_path = kubeconfig_file

    return f"New kubeadmin kubeconfig will be written to {ctx.kubeconfig_path}"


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
                "No CA certificate in current kubeconfig - TLS verification will be disabled"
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
def ensure_cluster_admin_rights(args, ctx):
    """Make sure the kubeadmin identity holds cluster-admin rights"""

    # The client certificate authenticates as the kubeadmin user, and RBAC applies
    # to the identity regardless of the authentication method: password-based and
    # certificate-based kubeadmin share the same rights.
    # 'oc auth can-i' exits 1 when the answer is 'no' - a normal answer, not a failure.
    result = oc("auth", "can-i", "*", "*", f"--as={KUBEADMIN_USER}", check=False)
    answer = result.stdout.strip()
    if answer == "yes":
        return f"User '{KUBEADMIN_USER}' already has cluster-admin rights"
    if answer != "no":
        raise RuntimeError(
            f"Could not check the rights of user '{KUBEADMIN_USER}': {result.stderr.strip()}"
        )

    if oc_resource_exists("clusterrolebinding", KUBEADMIN_CLUSTERROLEBINDING_NAME):
        return f"ClusterRoleBinding '{KUBEADMIN_CLUSTERROLEBINDING_NAME}' already exists"

    oc(
        "create",
        "clusterrolebinding",
        KUBEADMIN_CLUSTERROLEBINDING_NAME,
        "--clusterrole=cluster-admin",
        f"--user={KUBEADMIN_USER}",
    )

    return (
        f"Created ClusterRoleBinding '{KUBEADMIN_CLUSTERROLEBINDING_NAME}' "
        f"(cluster-admin for user '{KUBEADMIN_USER}')"
    )


@task
def generate_key_and_csr(args, ctx):
    """Generate a local private key and certificate signing request for kubeadmin"""

    # everything happens in memory - the private key never touches the disk
    # outside the output kubeconfig file, and is never logged
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    # plain CN=kubeadmin: requesting privileged groups (e.g. system:masters) in the
    # subject is rejected by the API server for this signer
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, KUBEADMIN_USER)]))
        .sign(key, hashes.SHA256())
    )

    # the CSR is public material, safe to keep in the context
    ctx.csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode()

    # the private key stays in the in-memory task context, never logged;
    # it is only embedded in the output kubeconfig by generate_kubeconfig
    ctx.key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()

    return f"Generated client key and CSR for user '{KUBEADMIN_USER}'"


@task
def create_csr(args, ctx):
    """Create the CertificateSigningRequest on the cluster"""

    # Remove any stale CSR left over from a previous run
    oc("delete", "csr", args.csr_name, "--ignore-not-found=true")

    csr_manifest = {
        "apiVersion": "certificates.k8s.io/v1",
        "kind": "CertificateSigningRequest",
        "metadata": {"name": args.csr_name},
        "spec": {
            "request": base64.b64encode(ctx.csr_pem.encode()).decode(),
            "signerName": CSR_SIGNER_NAME,
            "usages": ["digital signature", "key encipherment", "client auth"],
        },
    }

    # apply through stdin - nothing written to the artifact directory
    oc("apply", "-f", "-", input_text=yaml.safe_dump(csr_manifest, sort_keys=False))

    return f"Created CertificateSigningRequest '{args.csr_name}'"


@task
def approve_csr(args, ctx):
    """Approve the CertificateSigningRequest"""

    oc("adm", "certificate", "approve", args.csr_name)

    return f"Approved CertificateSigningRequest '{args.csr_name}'"


@retry(attempts=30, delay=2, backoff=1.0)
@task
def wait_for_signed_certificate(args, ctx):
    """Wait for the cluster signer to populate the signed certificate"""

    csr = oc_get_json("csr", name=args.csr_name)

    conditions = csr.get("status", {}).get("conditions", [])
    if any(condition.get("type") == "Denied" for condition in conditions):
        raise RuntimeError(f"CertificateSigningRequest '{args.csr_name}' was denied")

    certificate_b64 = csr.get("status", {}).get("certificate")
    if not certificate_b64:
        return False, "Certificate not signed yet"

    # the certificate is public material, safe to keep in the context
    ctx.certificate_pem = base64.b64decode(certificate_b64).decode()

    return "Client certificate signed by the cluster"


@task
def generate_kubeconfig(args, ctx):
    """Build the kubeadmin kubeconfig with the signed client certificate"""

    cluster = {"server": ctx.api_server}
    if ctx.ca_data:
        cluster["certificate-authority-data"] = ctx.ca_data
    else:
        cluster["insecure-skip-tls-verify"] = True

    kubeadmin_kubeconfig = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"cluster": cluster, "name": "cluster"}],
        "contexts": [
            {
                "context": {"cluster": "cluster", "user": KUBEADMIN_USER},
                "name": KUBEADMIN_USER,
            }
        ],
        "current-context": KUBEADMIN_USER,
        "users": [
            {
                "name": KUBEADMIN_USER,
                "user": {
                    "client-certificate-data": base64.b64encode(
                        ctx.certificate_pem.encode()
                    ).decode(),
                    "client-key-data": base64.b64encode(ctx.key_pem.encode()).decode(),
                },
            }
        ],
    }

    with open(ctx.kubeconfig_path, "w") as f:
        yaml.dump(kubeadmin_kubeconfig, f, default_flow_style=False)

    os.chmod(ctx.kubeconfig_path, 0o600)

    return f"Generated kubeadmin kubeconfig: {ctx.kubeconfig_path} (permissions: 0600)"


@task
def validate_kubeconfig(args, ctx):
    """Validate that the generated kubeconfig authenticates as kubeadmin with admin rights"""

    result = oc("--kubeconfig", str(ctx.kubeconfig_path), "whoami", check=True)
    username = result.stdout.strip()
    if username != KUBEADMIN_USER:
        raise RuntimeError(
            f"Kubeconfig validation failed - authenticated as '{username}', "
            f"expected '{KUBEADMIN_USER}'"
        )

    # 'oc auth can-i' exits 1 when the answer is 'no' - a normal answer, not a failure
    result = oc("--kubeconfig", str(ctx.kubeconfig_path), "auth", "can-i", "*", "*", check=False)
    if result.stdout.strip() != "yes":
        raise RuntimeError("Kubeadmin kubeconfig does not have cluster-admin rights")

    return f"Kubeconfig validation successful - authenticated as: {username} (cluster-admin)"


@task
def display_usage_instructions(args, ctx):
    """Display usage instructions"""

    print(
        f"""
# kubeadmin kubeconfig generated successfully!

## Usage:
export KUBECONFIG={ctx.kubeconfig_path}
oc get pods

# Or specify the kubeconfig file explicitly
oc --kubeconfig={ctx.kubeconfig_path} get pods

## Security notes:
- Kubeconfig file contains the kubeadmin client certificate and private key
- File has restrictive permissions (0600) - only readable by owner
- The client key was generated in memory and never written anywhere else
- The certificate validity is controlled by the cluster signing configuration
"""
    )

    return f"kubeadmin kubeconfig ready: {ctx.kubeconfig_path}"


if __name__ == "__main__":
    run.main()
