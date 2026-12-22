"""Create an IBM Cloud cluster using release scripts and Forge DSL tasks."""

import json
import logging
import re
import shlex
import shutil
import uuid
from pathlib import Path

import yaml

from projects.core.dsl import always, entrypoint, execute_tasks, task

from .. import common
from ..common import run_step_command, state_directory
from ..public import ClusterConfig, validate_vault_directory

SENSITIVE_ENV_NAME_PATTERN = re.compile(
    r"API[_-]?KEY|CREDENTIAL|PASSWORD|PASSWD|PRIVATE[_-]?KEY|SECRET|SSH[_-]?KEY|TOKEN", re.I
)
logger = logging.getLogger("DSL")


@entrypoint
def run(
    *, state_dir: str, vault_dir: str, settings_file_path: str, job_name: str, job_owner: str = ""
) -> dict:
    """Create a cluster, retaining installer assets in the internal workspace.

    Args:
        state_dir: Private persistent directory unique to this pipeline run.
        job_name: FournosJob name, or an explicit standalone run identifier.
        job_owner: Optional FournosJob owner used in the generated cluster name.
        vault_dir: Read-only directory satisfying toolbox.public.CREATE_VAULT_FILES.
        settings_file_path: YAML matching toolbox.public.ClusterConfig (no outer key).
    """
    return execute_tasks(locals()).result


@task
def validate_inputs(args, ctx):
    """Validate cluster settings and the private workspace and vault paths."""
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", args.job_name):
        raise ValueError("job_name must be a lowercase Kubernetes job name")
    ctx.state_dir = state_directory(args.state_dir)
    ctx.settings = ClusterConfig.from_yaml(args.settings_file_path).model_dump()
    ctx.vault_dir = validate_vault_directory(args.vault_dir, for_create=True)
    settings_artifact = Path(args.artifact_dir) / "src" / "ibmcloud-settings.yaml"
    settings_artifact.parent.mkdir(parents=True, exist_ok=True)
    settings_artifact.write_text(yaml.safe_dump(ctx.settings))
    return "Cluster inputs validated"


@task
def prepare_workspace(args, ctx):
    """Create private installation directories and a writable SSH key copy."""
    ctx.state_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in ("shared", "logs", "install"):
        (ctx.state_dir / name).mkdir(mode=0o700)
    ctx.runtime = ctx.state_dir / "install"
    ssh = ctx.runtime / ".ssh"
    ssh.mkdir(mode=0o700)
    shutil.copyfile(ctx.vault_dir / "ssh-privatekey", ssh / "ssh-privatekey")
    (ssh / "ssh-privatekey").chmod(0o600)
    return "Private workspace prepared"


@task
def prepare_release_scripts(args, ctx):
    """Fetch the pinned release steps and save non-secret inputs for teardown."""
    commit = ctx.settings["release"]["commit"]
    release_dir = ctx.state_dir / "release"
    logger.info(
        "Fetching release scripts from https://github.com/openshift/release/commit/%s", commit
    )
    common.prepare(commit, release_dir)
    scripts_dir = Path(args.artifact_dir) / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for step in common.STEPS:
        for suffix in common.STEP_FILE_SUFFIXES:
            filename = f"{step}-{suffix}"
            shutil.copyfile(release_dir / filename, scripts_dir / filename)
    shutil.copyfile(release_dir / "lease.sh", scripts_dir / "lease.sh")

    (scripts_dir / ".caliper_censoring").write_text(
        yaml.safe_dump({"safe_files": ["credentials-commands.sh", "credentials-ref.yaml"]})
    )

    # The DSL publishes task context, so keep the environment limited to non-secret values.
    ctx.install_env = prepare_install_environment(
        ctx.settings, ctx.state_dir, ctx.vault_dir, args.job_name, job_owner=args.job_owner
    )
    (ctx.state_dir / "inputs.json").write_text(json.dumps(ctx.install_env))
    write_install_environment_artifact(args.artifact_dir, ctx.install_env)
    return "Release scripts and teardown inputs saved"


@task
def prepare_config_profile(args, ctx):
    """Normalize pull-secret JSON privately for the release YAML configuration step."""
    try:
        pull_secret = json.loads((ctx.vault_dir / "pull-secret").read_text())
    except json.JSONDecodeError:
        raise ValueError("Vault pull-secret must contain valid JSON") from None
    if not isinstance(pull_secret, dict):
        raise ValueError("Vault pull-secret must contain a JSON object")
    ctx.config_profile = ctx.state_dir / "config-profile"
    ctx.config_profile.mkdir(mode=0o700)
    normalized = ctx.config_profile / "pull-secret"
    normalized.write_text(json.dumps(pull_secret, separators=(",", ":")))
    normalized.chmod(0o600)
    shutil.copyfile(ctx.vault_dir / "ssh-publickey", ctx.config_profile / "ssh-publickey")
    return "Private configuration profile prepared; vault files remain unchanged"


@task
def configure_cluster(args, ctx):
    """Run release configuration steps and apply the requested IBM zones."""
    run_step_command(
        "conf",
        ctx.state_dir,
        ctx.runtime,
        {**ctx.install_env, "CLUSTER_PROFILE_DIR": str(ctx.config_profile)},
    )
    run_step_command("ibmcloud", ctx.state_dir, ctx.runtime, ctx.install_env)
    install_config_path = ctx.state_dir / "shared" / "install-config.yaml"
    try:
        install_config = yaml.safe_load(install_config_path.read_text())
    except yaml.YAMLError:
        raise ValueError("Invalid install-config; inspect the internal workspace") from None
    install_config["controlPlane"]["platform"]["ibmcloud"]["zones"] = ctx.settings["zones"]
    install_config["compute"][0]["platform"]["ibmcloud"]["zones"] = ctx.settings["zones"]
    resource_group = ctx.settings["resource_group"]
    if resource_group:
        # The upstream script emits this unquoted, so YAML can coerce names such as "on".
        install_config["platform"]["ibmcloud"]["resourceGroupName"] = resource_group
    install_config_path.write_text(yaml.safe_dump(install_config, sort_keys=False))
    write_redacted_install_config_artifact(args.artifact_dir, install_config)
    return "Cluster installation configured"


@task
def configure_operator_credentials(args, ctx):
    """Run the release manual-credentials step inside private storage."""
    run_step_command("credentials", ctx.state_dir, ctx.runtime, ctx.install_env)
    return "Operator credential manifests prepared internally"


@task
def install_cluster(args, ctx):
    """Run the release installer with its asset directory on the PVC."""
    (ctx.state_dir / "install.started").touch()
    run_step_command("install", ctx.state_dir, ctx.runtime, ctx.install_env)
    ctx.result = {
        "status": "ready",
        "cluster_name": ctx.install_env["CLUSTER_NAME"],
        "job_name": ctx.install_env["JOB_NAME"],
    }
    return "Cluster installation completed"


@always
@task
def capture_resource_group(args, ctx):
    """Save the installer resource-group name for recovery, including after failure."""
    state_dir = getattr(ctx, "state_dir", None)
    if state_dir is None:
        return "Installer state is not available; skipping resource-group artifact"
    try:
        artifact_path = common.write_resource_group_artifact(state_dir, args.artifact_dir)
    except Exception:
        if not hasattr(ctx, "result"):
            logger.warning(
                "Unable to save resource-group recovery artifact; preserving the create failure"
            )
            return "Resource-group recovery artifact could not be saved after create failure"
        raise
    if artifact_path is None:
        return "Installer resource-group metadata is not available yet"
    return "Installer resource-group name saved for recovery"


def prepare_install_environment(
    settings: dict, state_dir: Path, vault_dir: Path, job_name: str, *, job_owner: str = ""
) -> dict[str, str]:
    # Keep the generated name short; the full job name is retained in saved inputs.
    name_prefix = job_name.replace(".", "-")
    owner_prefix = re.sub(r"[^a-z0-9]+", "-", job_owner.lower()).strip("-")[:8].rstrip("-")
    if owner_prefix:
        name_prefix = f"{owner_prefix}-{name_prefix[-5:].lstrip('-')}"
    elif len(name_prefix) > 14:
        name_prefix = f"{name_prefix[:8].rstrip('-')}-{name_prefix[-5:].lstrip('-')}"
    unique_hash = uuid.uuid4().hex[:12]
    install_env = common.release_environment_defaults(state_dir / "release")
    install_env.update(
        {
            "CLUSTER_TYPE": "ibmcloud",
            "CLUSTER_PROFILE_DIR": str(vault_dir),
            "SHARED_DIR": str(state_dir / "shared"),
            "ARTIFACT_DIR": str(state_dir / "logs"),
            "LEASE_PROXY_CLIENT_SH": str(state_dir / "release" / "lease.sh"),
            "LEASED_RESOURCE": settings["region"],
            "NAMESPACE": name_prefix,
            "UNIQUE_HASH": unique_hash,
            "CLUSTER_NAME": f"{name_prefix}-{unique_hash}",
            "JOB_NAME": job_name,
            "BUILD_ID": "1",
            "BASE_DOMAIN": settings["base_domain"],
            "RESOURCE_GROUP": settings["resource_group"],
            "CONTROL_PLANE_REPLICAS": str(settings["control_plane"]["count"]),
            "CONTROL_PLANE_INSTANCE_TYPE": settings["control_plane"]["type"],
            "WORKERS": str(settings["workers"]["count"]),
            "COMPUTE_NODE_TYPE": settings["workers"]["type"],
            "SIZE_VARIANT": "compact" if settings["workers"]["count"] == 0 else "default",
            "ZONES_COUNT": str(len(settings["zones"])),
            "PUBLISH": "External",
            "RELEASE_IMAGE_LATEST": settings["release"]["image"],
            "OPENSHIFT_INSTALL_RELEASE_IMAGE_OVERRIDE": settings["release"]["image"],
            "CUSTOM_OPENSHIFT_INSTALL_RELEASE_IMAGE_OVERRIDE": settings["release"]["image"],
            "OPENSHIFT_INSTALL_PROMTAIL_ON_BOOTSTRAP": "false",
            "OPENSHIFT_INSTALL_GATHER_BOOTSTRAP": "false",
            "KUBECONFIG": "/dev/null",
        }
    )
    return install_env


def write_install_environment_artifact(artifact_dir: Path, install_env: dict[str, str]) -> None:
    """Write a review copy of installer settings, redacting sensitive-named variables."""
    artifact_path = artifact_dir / "src" / "install_env.txt"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for name, value in sorted(install_env.items()):
        review_value = "<REDACTED>" if SENSITIVE_ENV_NAME_PATTERN.search(name) else value
        lines.append(f"{name}={shlex.quote(review_value)}")
    artifact_path.write_text("\n".join(lines) + "\n")


def write_redacted_install_config_artifact(artifact_dir: Path, install_config: dict) -> None:
    """Write the installer configuration for review without its pull secret or SSH key."""
    redacted_config = install_config.copy()
    for name in ("pullSecret", "sshKey"):
        if name in redacted_config:
            redacted_config[name] = "REDACTED"
    artifact_path = artifact_dir / "src" / "install-config.redacted.yaml"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_text(yaml.safe_dump(redacted_config, sort_keys=False))


if __name__ == "__main__":
    run.main()
