#!/usr/bin/env python3
"""DCH Forge CLI — human entrypoint.

Replicates projects/skeleton/orchestration/cli.py Click group with --presets,
plus a `matrix` subcommand to inspect the plan (dch-perf matrix --json).

Usage:
  ./cli.py --help
  ./cli.py --presets quick matrix --config ~/dch-perf-forge-settings.yaml
  ./cli.py --presets quick prepare --config ~/...
  ./cli.py --presets quick test     --config ~/... --dry-run
  ./cli.py cleanup
"""

from __future__ import annotations

import logging
import pathlib
import sys
import types

import click

logger = logging.getLogger(__name__)

ORCH = pathlib.Path(__file__).parent
ROOT = ORCH.parents[3]

# Forge DSL is optional: CLI works standalone (no Forge checkout) via fallback.
try:
    from projects.core.library import config as forge_config  # type: ignore
    from projects.core.library.cli import safe_cli_command  # type: ignore
    from projects.core.library.postprocess import postprocess_command  # type: ignore

    HAS_FORGE = True
except Exception:
    HAS_FORGE = False

    def safe_cli_command(fn):  # type: ignore
        return fn

    forge_config = None  # type: ignore


def _apply_presets(presets: tuple[str, ...]) -> None:
    if not presets:
        return
    if not HAS_FORGE or forge_config is None:
        logger.warning(
            "Forge not installed — presets are no-ops without config library; using fallback parser"
        )
        return
    for name in presets:
        logger.info(f"Applying preset: {name}")
        try:
            forge_config.project.apply_preset(name)  # type: ignore[union-attr]
        except Exception as exc:
            logger.error(f"Failed to apply preset {name!r}: {exc}")
            sys.exit(1)
        # log what changed (mirrors skeleton)
        try:
            cfg = forge_config.project.get_config("dch_perf", print=False)  # type: ignore[union-attr]
            logger.info(
                f"preset[{name}] effective cells={(cfg or {}).get('matrix', {}).get('cells')}"
            )
        except Exception:
            pass


def _init_forge(presets: tuple[str, ...]) -> None:
    if not HAS_FORGE:
        return
    # replicate skeleton.init(strict_vault_validation=False)
    try:
        import prepare_dch_perf  # noqa: F401  # triggers config init via ci.py pattern

        # ci.py does env.init()/config.init(); cli.py mirrors it lightly:
        from projects.core.library import env, run  # type: ignore

        env.init()
        run.init()
        forge_config.init(ORCH)  # type: ignore[union-attr]
    except Exception as exc:
        logger.warning(f"Forge init skipped: {exc}")


@click.group()
@click.option("--presets", multiple=True, help="Apply preset(s) from presets.d/presets.yaml")
@click.option(
    "--target-kubeconfig",
    type=click.Path(path_type=pathlib.Path),
    help="Explicit kubeconfig (must be absolute)",
)
@click.option("--target-context", help="Explicit kube context")
@click.option("--target-api-server", help="Expected API server https://...")
@click.pass_context
def main(
    ctx: click.Context,
    presets: tuple[str, ...],
    target_kubeconfig: pathlib.Path | None,
    target_context: str | None,
    target_api_server: str | None,
) -> None:
    """DCH performance & scale — Forge CLI."""
    ctx.ensure_object(types.SimpleNamespace)
    ctx.obj.presets = presets
    ctx.obj.target_kubeconfig = target_kubeconfig
    ctx.obj.target_context = target_context
    ctx.obj.target_api_server = target_api_server
    # PR 598: trio must be all or none, absolute, https
    trio = (target_kubeconfig, target_context, target_api_server)
    if any(v is not None for v in trio) and not all(v is not None for v in trio):
        raise click.UsageError(
            "--target-kubeconfig, --target-context and --target-api-server must be supplied together"
        )
    if target_kubeconfig and not target_kubeconfig.is_absolute():
        raise click.UsageError("--target-kubeconfig must be an absolute path")
    if target_api_server and not target_api_server.startswith("https://"):
        raise click.UsageError("--target-api-server must be https://")
    # inject into Forge config variables so orchestration sees it
    if all(v is not None for v in trio):
        import os

        os.environ["DCH_TARGET_KUBECONFIG"] = str(target_kubeconfig)
        os.environ["DCH_TARGET_CONTEXT"] = str(target_context)
        os.environ["DCH_TARGET_API_SERVER"] = str(target_api_server)
        if HAS_FORGE:
            try:
                from projects.core.library import config as _cfg

                # will be applied in _init_forge via write_variables_override
                pass
            except Exception:
                pass
    _init_forge(presets)
    # push target into Forge config if present
    if all(v is not None for v in trio) and HAS_FORGE:
        try:
            forge_config.project.set_config("target.kubeconfig", str(target_kubeconfig))  # type: ignore
            forge_config.project.set_config("target.context", str(target_context))  # type: ignore
            forge_config.project.set_config("target.expected_api_server", str(target_api_server))  # type: ignore
        except Exception:
            pass
    _apply_presets(presets)


@main.command()
@click.option(
    "--config",
    type=click.Path(exists=True, path_type=pathlib.Path),
    help="Settings YAML (endpoint, connection_ids, token)",
)
@click.option("--dry-run", is_flag=True, help="Only describe the plan, don't touch the cluster")
@click.pass_context
@safe_cli_command
def prepare(ctx: click.Context, config: pathlib.Path | None, dry_run: bool) -> None:
    """Prepare phase — deploy DCH, backends, seed, smoke gate."""
    import prepare_dch_perf

    if config:
        logger.info(f"Using settings: {config}")
        # standalone: pass via env so toolbox can read it
        import os

        os.environ["DCH_FORGE_SETTINGS"] = str(config)
    if dry_run:
        logger.info(
            "[dry-run] prepare would run: preflight, deploy, backends, seed, fixtures, smoke"
        )
        return

    code = prepare_dch_perf.prepare()
    sys.exit(code)


@main.command()
@click.option("--config", type=click.Path(exists=True, path_type=pathlib.Path))
@click.option("--dry-run", is_flag=True, help="Matrix dry-run (no cluster)")
@click.option("--results", type=click.Path(path_type=pathlib.Path), help="Override results_dir")
@click.pass_context
@safe_cli_command
def test(
    ctx: click.Context, config: pathlib.Path | None, dry_run: bool, results: pathlib.Path | None
) -> None:
    """Test phase — run the campaign and produce KPIs."""
    import test_dch_perf

    if config:
        import os

        os.environ["DCH_FORGE_SETTINGS"] = str(config)
    if results:
        import os

        os.environ["DCH_FORGE_RESULTS"] = str(results)
    if dry_run:
        logger.info("[dry-run] test would run: loadgen campaign + analyze")
        # quick matrix dump without cluster
        from forge.projects.dch_perf.toolbox.loadgen.main import describe_matrix

        describe_matrix()
        return
    code = test_dch_perf.test()
    sys.exit(code)


@main.command()
@click.pass_context
@safe_cli_command
def cleanup(ctx: click.Context) -> None:
    """Cleanup — prune loadgen pods, keep DCH for next preset."""
    import prepare_dch_perf

    code = prepare_dch_perf.cleanup()
    sys.exit(code)


@main.command("matrix")
@click.option("--config", type=click.Path(exists=True, path_type=pathlib.Path))
@click.option("--json", "as_json", is_flag=True, help="Machine-readable plan expansion")
@click.pass_context
def matrix_cmd(ctx: click.Context, config: pathlib.Path | None, as_json: bool) -> None:
    """Describe the effective matrix (cells × arms × rungs × repeats)."""
    if config:
        import os

        os.environ["DCH_FORGE_SETTINGS"] = str(config)
    try:
        from forge.projects.dch_perf.toolbox.loadgen.main import describe_matrix

        describe_matrix(as_json=as_json)
    except Exception as exc:
        logger.error(f"matrix failed: {exc}")
        sys.exit(1)


if HAS_FORGE:
    try:
        main.add_command(postprocess_command)  # type: ignore[name-defined]
    except Exception:
        pass

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
