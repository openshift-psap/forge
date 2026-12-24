#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

from projects.core.dsl import EarlyReturn, always, entrypoint, execute_tasks, retry, task, template
from projects.core.dsl.utils.k8s import (
    best_effort_oc,
    oc,
    oc_apply,
    oc_get_json,
    oc_resource_exists,
)

logger = logging.getLogger("DSL")

DEPLOYER_IMAGE = "registry.redhat.io/openshift4/ose-cli:latest"
JOB_NAME = "maas-deployer"
SECRET_NAME = "maas-deployer-kubeconfig"
SA_NAME = "maas-deployer"
CRB_NAME = "maas-deployer-cluster-admin"
CLONE_DIR = "/tmp/maas"
KUBECONFIG_POD_PATH = "/tmp/kubeconfig"

KUSTOMIZE_INSTALL_URL = (
    "https://raw.githubusercontent.com/kubernetes-sigs/kustomize/master/hack/install_kustomize.sh"
)

WAIT_POLL_INTERVAL_SECONDS = 30
# An upper safety bound for the wait retries only; ctx.wait_deadline enforces
# the per-run timeout.
WAIT_RETRY_ATTEMPTS = 1080
# Extra padding on top of the Forge-side wait deadline, so that the Job
# activeDeadlineSeconds fires strictly AFTER the wait task gives up. When the
# deploy hangs, wait_for_deployer_job raises TimeoutError while the job pods
# still exist, letting capture_deployer_logs collect them before
# cleanup_deployer_job deletes the job. Without this margin, the job
# controller would hit activeDeadlineSeconds first and delete the pods itself,
# leaving nothing to capture.
JOB_DEADLINE_MARGIN_SECONDS = 300


@entrypoint
def run(
    *,
    namespace: str,
    repo_url: str,
    repo_ref: str,
    operator_type: str,
    applications_namespace: str = "redhat-ods-applications",
    skip_conflicting_ns_check: bool = True,
    force_reinstall: bool = False,
    timeout: int = 1800,
):
    """Deploy MaaS by running the upstream deploy.sh in an async Kubernetes Job.

    The whole deployment (dependency installation, repository clone,
    setup-database.sh and deploy.sh) runs as the maas-deployer Job. This
    toolbox only creates the Job, polls its status and collects its logs, so
    no long-lived `oc exec` streaming connection can break the run.

    The Job, its kubeconfig Secret and the local temporary kubeconfig are
    deleted at the end of the deployment.

    Args:
        namespace: Namespace for the deployer Job and ServiceAccount.
        repo_url: URL of the models-as-a-service git repository.
        repo_ref: Git branch, tag, or SHA to checkout.
        operator_type: Operator type passed to deploy.sh (e.g. 'odh').
        applications_namespace: RHOAI applications namespace for setup-database.sh.
        skip_conflicting_ns_check: If True, skip the check for conflicting namespaces.
        force_reinstall: If True, reinstall MaaS even if already available
        timeout: Time budget in seconds for the Job to complete. The Job's
            activeDeadlineSeconds is set strictly above this deadline so that
            a hung deploy fails the wait first and the pods survive for log
            capture.
    """
    return execute_tasks(locals())


CONFLICTING_NAMESPACES = ["opendatahub", "kuadrant-system", "ai-tenants", "opendatahub-monitoring"]

# maas-api is deployed to an infrastructure namespace derived from the operator's
# applications namespace. Mirrors derive_infra_namespace() in the MaaS deploy.sh,
# fallback included: anything else is used as-is.
MAAS_INFRA_NAMESPACE_BY_APPLICATIONS_NAMESPACE = {
    "redhat-ods-applications": "redhat-ai-gateway-infra",
    "opendatahub": "odh-ai-gateway-infra",
}


def maas_api_namespace(applications_namespace: str) -> str:
    """Namespace where maas-api runs, for the given operator applications namespace."""
    return MAAS_INFRA_NAMESPACE_BY_APPLICATIONS_NAMESPACE.get(
        applications_namespace, applications_namespace
    )


def job_active_deadline_seconds(timeout: int) -> int:
    """Compute the Job activeDeadlineSeconds from the deploy timeout.

    The Job deadline must be strictly later than the Forge-side wait deadline
    (set to `timeout` by create_deployer_job), so that on a hung deploy the
    wait task fails first and the job pods can still be captured by
    capture_deployer_logs before cleanup_deployer_job deletes the job.
    """
    return timeout + JOB_DEADLINE_MARGIN_SECONDS


def deployer_job_script(
    *,
    repo_url: str,
    repo_ref: str,
    applications_namespace: str,
    operator_type: str,
) -> str:
    """Build the shell script the deployer Job runs.

    Every dynamic value is shell-quoted (shlex.quote) — never interpolated raw
    into a command line.
    """
    q = shlex.quote
    return "\n".join(
        [
            "set -euxo pipefail",
            "dnf install -y git jq gettext",
            f"curl -sSf {q(KUSTOMIZE_INSTALL_URL)} -o /tmp/install_kustomize.sh",
            "bash /tmp/install_kustomize.sh /usr/local/bin",
            f"git clone {q(repo_url)} {q(CLONE_DIR)}",
            f"cd {q(CLONE_DIR)}",
            f"git fetch origin {q(repo_ref)}",
            f"git checkout {q(repo_ref)}",
            "KUBECONFIG="
            f"{q(KUBECONFIG_POD_PATH)} NAMESPACE={q(applications_namespace)}"
            " ./scripts/setup-database.sh",
            f"KUBECONFIG={q(KUBECONFIG_POD_PATH)} ./scripts/deploy.sh"
            f" --operator-type {q(operator_type)}",
        ]
    )


def render_maas_deployer_job(
    *,
    namespace: str,
    name: str,
    image: str,
    secret_name: str,
    applications_namespace: str,
    active_deadline_seconds: int,
    repo_url: str,
    repo_ref: str,
    operator_type: str,
) -> dict[str, Any]:
    """Render the maas-deployer Job manifest.

    The container script is built by deployer_job_script() and attached
    programmatically (never interpolated into the YAML template) so that shell
    and YAML quoting cannot corrupt each other.
    """
    rendered_yaml = template.render_template(
        "maas_deployer_job.yaml.j2",
        {
            "namespace": namespace,
            "name": name,
            "image": image,
            "secret_name": secret_name,
            "applications_namespace": applications_namespace,
            "active_deadline_seconds": active_deadline_seconds,
        },
    )
    manifest = yaml.safe_load(rendered_yaml)

    container = manifest["spec"]["template"]["spec"]["containers"][0]
    container["command"] = ["/bin/sh", "-c"]
    container["args"] = [
        deployer_job_script(
            repo_url=repo_url,
            repo_ref=repo_ref,
            applications_namespace=applications_namespace,
            operator_type=operator_type,
        )
    ]
    return manifest


@task
def check_maas_already_deployed(args, ctx):
    """Check if MaaS API is already deployed and healthy."""
    namespace = maas_api_namespace(args.applications_namespace)

    if not oc_resource_exists("deployment", "maas-api", namespace=namespace):
        return f"maas-api deployment not found in {namespace}, proceeding with installation"

    deploy = oc_get_json("deployment", name="maas-api", namespace=namespace)
    conditions = {c["type"]: c["status"] for c in deploy.get("status", {}).get("conditions", [])}

    if conditions.get("Available") != "True":
        raise RuntimeError(
            f"maas-api deployment exists but is not healthy: conditions={conditions}"
        )

    if args.force_reinstall:
        return "maas-api already deployed and health, but --force-reinstall flag is sest"

    return EarlyReturn("maas-api is already deployed and healthy, skipping installation")


@task
def check_no_conflicting_namespaces(args, ctx):
    """Verify no conflicting namespaces exist before deployment."""
    if args.skip_conflicting_ns_check:
        return "Skipped conflicting namespace check"

    existing = [ns for ns in CONFLICTING_NAMESPACES if oc_resource_exists("namespace", ns)]
    if existing:
        raise RuntimeError(
            f"Conflicting namespaces must not exist before deploying MaaS: {', '.join(existing)}"
        )
    return "No conflicting namespaces found"


@task
def remove_aitenant_bootstrap_annotation(args, ctx):
    """Remove the default AITenant bootstrap annotation from the MaaS ConfigMap."""
    if not oc_resource_exists("config.maas.opendatahub.io", "default"):
        return "ConfigMap maas.opendatahub.io/default not found, nothing to do"

    oc(
        "annotate",
        "config.maas.opendatahub.io",
        "default",
        "maas.opendatahub.io/default-aitenant-bootstrapped-",
    )
    return "Removed default-aitenant-bootstrapped annotation"


@task
def ensure_namespace(args, ctx):
    """Ensure the deployer namespace exists."""
    if oc_resource_exists("namespace", args.namespace):
        return f"Namespace {args.namespace} exists"
    oc("create", "namespace", args.namespace)
    return f"Created namespace {args.namespace}"


@task
def create_service_account(args, ctx):
    """Create the deployer ServiceAccount and cluster-admin binding."""
    if not oc_resource_exists("serviceaccount", SA_NAME, namespace=args.namespace):
        oc("create", "serviceaccount", SA_NAME, "-n", args.namespace)

    if not oc_resource_exists("clusterrolebinding", CRB_NAME):
        oc(
            "create",
            "clusterrolebinding",
            CRB_NAME,
            "--clusterrole=cluster-admin",
            f"--serviceaccount={args.namespace}:{SA_NAME}",
        )

    return f"ServiceAccount {SA_NAME} with cluster-admin binding ready"


@task
def generate_kubeconfig(args, ctx):
    """Generate a temporary kubeconfig using the deployer SA token."""
    fd, kubeconfig_file = tempfile.mkstemp(prefix="maas-deployer-", suffix="-kubeconfig")
    os.close(fd)
    ctx.kubeconfig_path = Path(kubeconfig_file)

    api_server = oc("whoami", "--show-server", log_stdout=True).stdout.strip()

    token_result = oc(
        "create",
        "token",
        SA_NAME,
        "-n",
        args.namespace,
        "--duration=4h",
        handled_secretly=True,
    )
    token = token_result.stdout.strip()

    kubeconfig = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "cluster": {
                    "server": api_server,
                    "insecure-skip-tls-verify": True,
                },
                "name": "cluster",
            }
        ],
        "contexts": [
            {
                "context": {
                    "cluster": "cluster",
                    "namespace": args.namespace,
                    "user": SA_NAME,
                },
                "name": SA_NAME,
            }
        ],
        "current-context": SA_NAME,
        "users": [{"name": SA_NAME, "user": {"token": token}}],
    }

    with open(ctx.kubeconfig_path, "w") as f:
        yaml.dump(kubeconfig, f, default_flow_style=False)

    os.chmod(ctx.kubeconfig_path, 0o600)

    return f"Generated kubeconfig at {ctx.kubeconfig_path}"


@task
def create_kubeconfig_secret(args, ctx):
    """Store the generated kubeconfig in a Secret for the deployer Job to mount."""
    best_effort_oc(
        "delete",
        "secret",
        SECRET_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description=f"Delete stale {SECRET_NAME} Secret",
    )

    # The temp file lives outside ARTIFACT_DIR (tempfile default) and only its
    # path appears in the command text — the kubeconfig content is never
    # logged nor written to the artifacts.
    oc(
        "create",
        "secret",
        "generic",
        SECRET_NAME,
        "-n",
        args.namespace,
        f"--from-file=kubeconfig={ctx.kubeconfig_path}",
        handled_secretly=True,
    )
    ctx.kubeconfig_path.unlink(missing_ok=True)
    return f"Created kubeconfig Secret {SECRET_NAME} in {args.namespace}"


@task
def create_deployer_job(args, ctx):
    """Create the deployer Job that runs the whole MaaS deployment."""
    best_effort_oc(
        "delete",
        "job",
        JOB_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description=f"Delete stale {JOB_NAME} Job",
    )

    ctx.wait_deadline = time.monotonic() + args.timeout

    src_dir = args.artifact_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    oc_apply(
        src_dir / "maas-deployer-job.yaml",
        render_maas_deployer_job(
            namespace=args.namespace,
            name=JOB_NAME,
            image=DEPLOYER_IMAGE,
            secret_name=SECRET_NAME,
            applications_namespace=args.applications_namespace,
            active_deadline_seconds=job_active_deadline_seconds(args.timeout),
            repo_url=args.repo_url,
            repo_ref=args.repo_ref,
            operator_type=args.operator_type,
        ),
    )
    return (
        f"Created deployer Job {JOB_NAME} in {args.namespace}"
        f" (wait deadline: {args.timeout}s, Job deadline:"
        f" {job_active_deadline_seconds(args.timeout)}s)"
    )


@retry(attempts=WAIT_RETRY_ATTEMPTS, delay=WAIT_POLL_INTERVAL_SECONDS, backoff=1.0)
@task
def wait_for_deployer_job(args, ctx):
    """Poll the deployer Job until it completes."""
    if time.monotonic() >= ctx.wait_deadline:
        raise TimeoutError(f"MaaS deployer Job {JOB_NAME} did not complete within {args.timeout}s")

    job = oc_get_json("job", name=JOB_NAME, namespace=args.namespace)
    status = job.get("status", {})

    if not status or status.get("active"):
        logger.info("Job %s still active (status=%s), waiting...", JOB_NAME, status or "pending")
        return False  # Retry

    succeeded = status.get("succeeded", 0)
    if succeeded:
        return f"MaaS deployer Job {JOB_NAME} succeeded"

    raise RuntimeError(
        f"MaaS deployer Job {JOB_NAME} failed (succeeded={succeeded},"
        f" failed={status.get('failed', 0)})."
        " Check the job logs in artifacts/logs/ for details."
    )


@always
@task
def capture_deployer_logs(args, ctx):
    """Collect the deployer Job pod logs and status, before the Job is deleted."""
    if not oc_resource_exists("job", JOB_NAME, namespace=args.namespace):
        return "No deployer Job to capture"

    logs_dir = args.artifact_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    log_result = oc(
        "logs",
        "-n",
        args.namespace,
        "-l",
        f"job-name={JOB_NAME}",
        "--all-containers=true",
        check=False,
        log_stdout=False,
        stdout_dest=logs_dir / "deploy.log",
    )
    deploy_log = logs_dir / "deploy.log"
    if log_result.returncode != 0 and (not deploy_log.exists() or deploy_log.stat().st_size == 0):
        deploy_log.write_text(
            f"(failed to collect logs: exit_code={log_result.returncode})\n"
            f"{log_result.stderr or ''}",
            encoding="utf-8",
        )
        logger.warning("Could not collect %s pod logs", JOB_NAME)

    pods = oc_get_json(
        "pods",
        namespace=args.namespace,
        selector=f"job-name={JOB_NAME}",
        ignore_not_found=True,
    )
    (logs_dir / "maas-deployer-pods.json").write_text(
        json.dumps(pods or {}, indent=2),
        encoding="utf-8",
    )
    return f"Captured {JOB_NAME} pod logs and status to {logs_dir}"


@always
@task
def cleanup_deployer_job(args, ctx):
    """Delete the deployer Job and its kubeconfig Secret."""
    best_effort_oc(
        "delete",
        "job",
        JOB_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description="Delete deployer Job",
    )
    best_effort_oc(
        "delete",
        "secret",
        SECRET_NAME,
        "-n",
        args.namespace,
        "--ignore-not-found",
        description="Delete deployer kubeconfig Secret",
    )
    return "Cleaned up deployer Job and kubeconfig Secret"


@always
@task
def cleanup_kubeconfig(args, ctx):
    """Delete the local temporary kubeconfig file."""
    kubeconfig_path = getattr(ctx, "kubeconfig_path", None)
    if not kubeconfig_path:
        return "No kubeconfig to clean up"
    try:
        Path(kubeconfig_path).unlink(missing_ok=True)
    except OSError:
        pass
    return f"Deleted local kubeconfig {kubeconfig_path}"


if __name__ == "__main__":
    run.main()
