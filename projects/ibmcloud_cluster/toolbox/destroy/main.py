"""Destroy the saved IBM Cloud installation using Forge DSL tasks."""

import json
import shutil
import tempfile
from pathlib import Path

from projects.core.dsl import EarlyReturn, entrypoint, execute_tasks, task

from ..common import run_step_command, state_directory
from ..public import validate_vault_directory


@entrypoint
def run(*, state_dir: str, vault_dir: str = "") -> dict:
    """Destroy a cluster using its saved release scripts and installer assets.

    Args:
        state_dir: The private persistent directory used by create.
        vault_dir: Read-only directory satisfying toolbox.public.DESTROY_VAULT_FILES.
    """
    return execute_tasks(locals()).result


@task
def check_installation(args, ctx):
    """Check whether cloud teardown or only remaining local cleanup is needed."""
    ctx.state_dir = state_directory(args.state_dir)
    ctx.cloud_destroyed = (ctx.state_dir / "destroy.succeeded").exists()
    if ctx.cloud_destroyed:
        return "Cloud resources already destroyed; resume private output cleanup"
    if not (ctx.state_dir / "install.started").exists():
        ctx.result = {"status": "not_started"}
        return EarlyReturn("Installation never started; no cloud teardown needed")
    ctx.vault_dir = validate_vault_directory(args.vault_dir, for_create=False)
    return "Installation requires teardown"


@task
def load_installer_state(args, ctx):
    """Load original inputs and verify the installer assets belong to this run."""
    if ctx.cloud_destroyed:
        return "Cloud teardown already completed; installer assets are no longer needed"
    ctx.install_env = json.loads((ctx.state_dir / "inputs.json").read_text())
    assets = ctx.state_dir / "install" / "installer"
    if not (assets / "metadata.json").is_file():
        raise RuntimeError(
            "Install was attempted but metadata is missing; inspect internal state and IBM Cloud"
        )
    metadata = json.loads((assets / "metadata.json").read_text())
    if metadata.get("clusterName") != ctx.install_env["CLUSTER_NAME"]:
        raise ValueError("Installer metadata does not match this job")
    ctx.install_env.update(SHARED_DIR=str(assets), CLUSTER_PROFILE_DIR=str(ctx.vault_dir))
    ctx.runtime = Path(tempfile.mkdtemp(prefix="destroy-", dir=ctx.state_dir))
    return "Original release inputs and installer assets loaded"


@task
def destroy_cluster(args, ctx):
    """Run the saved upstream teardown script, preserving files on failure."""
    if ctx.cloud_destroyed:
        return "Cloud teardown already completed; no cloud operations needed"
    run_step_command("destroy", ctx.state_dir, ctx.runtime, ctx.install_env)
    return "Cloud teardown completed"


@task
def remove_private_outputs(args, ctx):
    """Remove generated credentials and runtime files after successful teardown."""
    (ctx.state_dir / "destroy.succeeded").touch()
    for path in list(ctx.state_dir.iterdir()):
        if path.is_dir() and path.name != "release":
            shutil.rmtree(path)
    ctx.result = {"status": "destroyed"}
    return "Private runtime outputs removed; release scripts and inputs retained"


if __name__ == "__main__":
    run.main()
