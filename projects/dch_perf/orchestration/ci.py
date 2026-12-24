#!/usr/bin/env python3
"""
DCH Forge CI entrypoint — Fournos/Prow compatible.

Mirrors projects/skeleton/orchestration/ci.py exactly: same Click group,
same phase names, same signal handling, same vault/fournos resolve contract.

CI calls:
  ./ci.py prepare
  ./ci.py test
  ./ci.py pre_cleanup
  ./ci.py post_cleanup

Human calls:
  ./cli.py prepare|test|cleanup  (lighter, no vault/fournos)

Both delegate to prepare_dch_perf / test_dch_perf orchestration modules.
"""

from __future__ import annotations

import logging
import pathlib
import signal
import sys
import types
from datetime import datetime

import click

logger = logging.getLogger(__name__)

ORCH = pathlib.Path(__file__).parent

# Optional Forge core — ci.py works standalone (Prow without Fournos) via fallback.
try:
    import prepare_dch_perf
    import test_dch_perf

    from projects.caliper.orchestration.export import (
        ensure_mlflow_destination_marker,  # type: ignore
    )
    from projects.core.agentic_review.config_review import (
        trigger_config_review_for_ci,  # type: ignore
    )
    from projects.core.agentic_review.failure_review import agent_review_on_failure  # type: ignore
    from projects.core.ci_entrypoint.fournos_resolve import (
        create_fournos_resolve_entrypoint,  # type: ignore
    )
    from projects.core.library import ci as ci_lib  # type: ignore
    from projects.core.library import config, env, run, vault  # type: ignore
    from projects.core.library.ci import ensure_kubeconfig_works  # type: ignore
    from projects.core.library.export import (  # type: ignore
        caliper_agentic_list_vaults,
        caliper_export_entrypoint,
        caliper_export_list_optional_vaults,
        caliper_export_list_vaults,
    )
    from projects.core.orchestration.replot import caliper_replot_entrypoint  # type: ignore

    HAS_FORGE = True
except Exception as exc:
    HAS_FORGE = False
    logger.warning(f"Forge core not available, CI will use standalone fallback: {exc}")

    # Minimal shims so the file remains importable without Forge installed
    import prepare_dch_perf  # type: ignore[no-redef]
    import test_dch_perf  # type: ignore[no-redef]

    class _CiLibFallback:  # type: ignore
        class HelpfulGroup(click.Group):
            pass

        def safe_ci_function(fn):  # type: ignore
            return fn

        def safe_ci_entrypoint(fn):  # type: ignore
            def _wrap(*a, **k):
                try:
                    return fn(*a, **k)
                except SystemExit:
                    raise
                except Exception:
                    logger.exception("CI phase failed")
                    sys.exit(1)

            return _wrap

    ci_lib = _CiLibFallback()  # type: ignore
    config = env = run = vault = None  # type: ignore

    def _noop(*_a, **_k):  # type: ignore
        return None

    def create_fournos_resolve_entrypoint(**_kwargs):  # type: ignore
        return click.Command("resolve-fournos-config", callback=lambda: 0)

    caliper_export_entrypoint = caliper_replot_entrypoint = click.Command(
        "noop", callback=lambda: 0
    )  # type: ignore

    def _decorator_noop(*_a, **_k):  # type: ignore
        def _wrap(fn):
            return fn

        return _wrap

    trigger_config_review_for_ci = agent_review_on_failure = _decorator_noop  # type: ignore

    def _empty_list():  # type: ignore
        return []

    caliper_export_list_vaults = caliper_export_list_optional_vaults = (
        caliper_agentic_list_vaults
    ) = _empty_list  # type: ignore
    ensure_mlflow_destination_marker = _noop  # type: ignore
    ensure_kubeconfig_works = _noop  # type: ignore


def init(presets=None):
    env.init()
    run.init()
    run.register_signal_callback(_signal_callback)
    if presets:
        config.write_variables_override(presets=presets)
    config.init(pathlib.Path(__file__).parent)


def _signal_callback(sig, frame, log_file):
    env.reset_artifact_dir()
    sig_name = signal.Signals(sig).name
    logger.info(f"Signal callback: received {sig_name}")
    if not log_file:
        return
    module_name = (
        pathlib.Path(__file__)
        .relative_to(env.FORGE_HOME)
        .with_suffix("")
        .as_posix()
        .replace("/", ".")
    )
    with log_file.open("a") as f:
        f.write(
            f"{datetime.now()}: {module_name}.{_signal_callback.__qualname__} {sig_name} handler\n"
        )


if HAS_FORGE:

    def _catalog_vault() -> str:
        return config.project.get_config("platform.rhoai.custom_catalog.pull_secret.vault.name")  # type: ignore

    def _resolve_nightly_vault(spec: dict) -> None:
        if spec.get("pipeline") == "nightly":
            spec["secretRefs"] = list(
                dict.fromkeys([*spec.get("secretRefs", []), _catalog_vault()])
            )

    def init_vaults_for_phase(phase: str):
        extra_mandatory = []
        if phase == "nightly":
            try:
                extra_mandatory.extend([_catalog_vault(), *caliper_export_list_vaults()])
            except Exception:
                pass
        vault.phase_vault_init(phase, extra_mandatory=(extra_mandatory or None))

    @click.group(cls=ci_lib.HelpfulGroup)
    @click.option("--presets", multiple=True, help="Set preset configuration before starting")
    @click.pass_context
    @ci_lib.safe_ci_function
    def main(ctx: click.Context, presets: tuple[str, ...]) -> None:
        ctx.ensure_object(types.SimpleNamespace)
        presets_list = [p for preset in presets for p in preset.split(",")]
        if presets_list:
            logger.info(f"Setting preset configuration from CLI: {presets_list}")
        init(presets_list)
        if ctx.invoked_subcommand == "resolve-fournos-config":
            logger.info("No need to initialize the vaults for the resolve step")
            return
        init_vaults_for_phase(ctx.invoked_subcommand)
        ensure_mlflow_destination_marker()
        if ctx.invoked_subcommand != "export-artifacts":
            ensure_kubeconfig_works()

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    def nightly(ctx: click.Context) -> None:  # type: ignore
        from projects.core.nightly.handler import run as run_nightly  # type: ignore

        run_nightly()

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    @agent_review_on_failure
    def prepare(ctx: click.Context) -> int:
        return prepare_dch_perf.prepare()

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    @agent_review_on_failure
    def test(ctx: click.Context) -> int:  # type: ignore[no-redef]
        trigger_config_review_for_ci(env.BASE_ARTIFACT_DIR)
        return test_dch_perf.test()

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    @agent_review_on_failure
    def pre_cleanup(ctx: click.Context) -> int:
        return prepare_dch_perf.cleanup()

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    @agent_review_on_failure
    def post_cleanup(ctx: click.Context) -> int:
        return prepare_dch_perf.cleanup()

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    def preflight(ctx: click.Context) -> int:
        logger.info("Preflight: validating cluster readiness for DCH perf")
        from forge.projects.dch_perf.toolbox.preflight.main import run as preflight_run

        rc = preflight_run(strict=True)
        if rc != 0:
            raise click.exceptions.Exit(rc)
        return rc

    @main.command()
    @click.pass_context
    @ci_lib.safe_ci_entrypoint
    def launcher(ctx: click.Context) -> int:
        logger.warning("Launcher: Fournos job fan-out not yet wired — run ci.py test directly")
        return 0

    main.add_command(caliper_export_entrypoint)
    main.add_command(caliper_replot_entrypoint)
    main.add_command(
        create_fournos_resolve_entrypoint(
            vault_list_funcs=[
                vault.phase_vault_list_all,
                caliper_export_list_vaults,
                caliper_export_list_optional_vaults,
                caliper_agentic_list_vaults,
            ],
            spec_resolver_func=_resolve_nightly_vault,
            hardware_resolver_func=test_dch_perf.resolve_hardware_request,
        )
    )

else:
    from forge.projects.dch_perf.orchestration.ci_standalone import fallback_group as _fallback

    main = _fallback()  # type: ignore[no-redef]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
