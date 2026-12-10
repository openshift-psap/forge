"""Standalone Forge entrypoint for the shared nightly pipeline project."""

from __future__ import annotations

import re
import types
from pathlib import Path

import click
import yaml

from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci as ci_lib
from projects.core.library import config, env, run, vault
from projects.core.library.export import caliper_export_entrypoint
from projects.nightly.orchestration.handler import run as run_nightly


def _load_target_project_nightly_config() -> None:
    project_name = config.project.get_config("nightly.project", None, print=False)
    if not isinstance(project_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", project_name):
        raise ValueError("Set nightly.project to the Forge project this nightly run targets")

    nightly_config_path = (
        env.FORGE_HOME / "projects" / project_name / "nightly_resolvers" / "nightly.yaml"
    )
    if not nightly_config_path.is_file():
        raise FileNotFoundError(
            f"Nightly config for project '{project_name}' not found: {nightly_config_path}"
        )

    project_config = yaml.safe_load(nightly_config_path.read_text(encoding="utf-8")) or {}
    target_nightly = project_config["nightly"]
    mlflow_config = project_config["caliper"]["export"]["backend"]["mlflow"]["config"]

    workspace = mlflow_config["workspace"]
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError(
            f"Nightly config for '{project_name}' must set "
            "caliper.export.backend.mlflow.config.workspace"
        )

    experiment = mlflow_config["experiment"]
    if not isinstance(experiment, str) or not experiment.strip():
        raise ValueError(
            f"Nightly config for '{project_name}' must set "
            "caliper.export.backend.mlflow.config.experiment"
        )

    single_run_name = mlflow_config["run_naming"]["single_run"]
    if not isinstance(single_run_name, str) or not single_run_name.strip():
        raise ValueError(
            f"Nightly config for '{project_name}' must set "
            "caliper.export.backend.mlflow.config.run_naming.single_run"
        )

    config.project.set_config("nightly", {**target_nightly, "project": project_name}, print=False)
    mlflow_config_path = "caliper.export.backend.mlflow.config"
    current_mlflow_config = config.project.get_config(mlflow_config_path, print=False)
    current_mlflow_config.update(
        {key: mlflow_config[key] for key in ("workspace", "experiment", "run_naming")}
    )
    config.project.set_config(mlflow_config_path, current_mlflow_config, print=False)


@click.group(cls=ci_lib.HelpfulGroup)
@click.pass_context
@ci_lib.safe_ci_function
def main(ctx: click.Context) -> None:
    """Run the shared nightly pipeline and its artifact export."""
    ctx.ensure_object(types.SimpleNamespace)
    env.init()
    run.init()
    config.init(Path(__file__).parent)

    phase = ctx.invoked_subcommand
    if phase not in {"nightly", "export-artifacts"}:
        return

    _load_target_project_nightly_config()
    vault.phase_vault_init(phase)


@click.command("nightly")
@ci_lib.safe_ci_entrypoint
def nightly_command() -> None:
    """Check the target project's latest image and submit a test FJob if needed."""
    run_nightly()


main.add_command(nightly_command)
main.add_command(caliper_export_entrypoint)
main.add_command(create_fournos_resolve_entrypoint(vault_list_funcs=[vault.phase_vault_list_all]))

if __name__ == "__main__":
    main()
