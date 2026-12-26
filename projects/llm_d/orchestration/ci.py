#!/usr/bin/env python3
"""
LLM-D Project CI Operations

"""

import json
import logging
import signal
import types
from datetime import datetime
from pathlib import Path

import click

from projects.caliper.orchestration.export import (
    PARAMETERS_FILE,
    discover_run_dirs,
    ensure_mlflow_destination_marker,
)
from projects.caliper.orchestration.postprocess import POSTPROCESS_STATUS_FILENAME
from projects.caliper.orchestration.postprocess_outcome import TestPhaseOutcome
from projects.caliper.public.postprocess_models import (
    PostprocessStatus,
    save_postprocess_status_yaml,
)
from projects.core.agentic_review.config_review import trigger_config_review_for_ci
from projects.core.agentic_review.failure_review import agent_review_on_failure
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.dsl.utils import write_json
from projects.core.library import ci as ci_lib
from projects.core.library import config, env, run, vault
from projects.core.library.ci import ExitCategory, ensure_kubeconfig_works
from projects.core.library.export import (
    caliper_agentic_list_vaults,
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.core.library.postprocess import run_postprocess_after_test
from projects.core.nightly.entrypoint import nightly_entrypoint
from projects.core.orchestration.replot import caliper_replot_entrypoint
from projects.llm_d.orchestration import dashboard_csv, profiler_phase
from projects.llm_d.orchestration.cleanup_phase import (
    cleanup_operators,
)
from projects.llm_d.orchestration.cleanup_phase import (
    run as cleanup_toolbox_run,
)
from projects.llm_d.orchestration.preflight_phase import run as preflight_toolbox_run
from projects.llm_d.orchestration.prepare_sequence import run_prepare_sequence
from projects.rhoai.library.deploy import list_mandatory_vaults as rhoai_list_mandatory_vaults

logger = logging.getLogger(__name__)

EPP_DIGEST_PARAMETER = "epp_image_digest"


def init(presets=None):
    """Initialize LLM-D orchestration environment"""
    env.init()
    run.init()

    run.register_signal_callback(_signal_callback)

    # Set presets configuration if provided
    if presets:
        config.write_variables_override(presets=presets)

    config.init(Path(__file__).parent)


def init_vaults_for_phase(phase: str):
    """Initialize vaults for a specific CI phase, including conditional vaults."""

    extra_mandatory = []
    if phase == "prepare":
        extra_mandatory.extend(rhoai_list_mandatory_vaults())
    elif phase == "test":
        extra_mandatory.extend(dashboard_csv.list_vaults())
    elif phase == "nightly":
        extra_mandatory.extend(_nightly_catalog_vaults())
        extra_mandatory.extend(caliper_export_list_vaults())

    vault.phase_vault_init(phase, extra_mandatory=(extra_mandatory or None))


def _signal_callback(sig, frame, log_file):
    env.reset_artifact_dir()

    sig_name = signal.Signals(sig).name
    logger.info(f"Signal callback: received {sig_name}")
    if not log_file:
        return

    module_name = (
        Path(__file__).relative_to(env.FORGE_HOME).with_suffix("").as_posix().replace("/", ".")
    )
    with log_file.open("a") as f:
        f.write(
            f"{datetime.now()}: {module_name}.{_signal_callback.__qualname__} {sig_name} handler\n"
        )


@click.group(cls=ci_lib.HelpfulGroup)
@click.option("--preset", multiple=True, help="Set preset configuration before starting")
@click.pass_context
@ci_lib.safe_ci_function
@agent_review_on_failure
def main(ctx, preset):
    """LLM-D Project CI Operations for FORGE."""
    ctx.ensure_object(types.SimpleNamespace)

    presets_list = [p for item in preset for p in item.split(",")]

    if presets_list:
        logger.info(f"Setting preset configuration from CLI: {presets_list}")

    init(presets_list)

    if ctx.invoked_subcommand == "resolve-fournos-config":
        logger.info("No need to initialize the vaults for the resolve step")
        return

    init_vaults_for_phase(ctx.invoked_subcommand)
    ensure_mlflow_destination_marker()

    if ctx.invoked_subcommand == "export-artifacts":
        ctx.obj.prepare_artifact_export = _remove_epp_digest_from_kpi_parameters
        if config.project.get_config("notifications.slack.channel_id"):
            from projects.llm_d.orchestration.nightly_slack import EppNightlySlackProvider

            ctx.obj.notification_provider = EppNightlySlackProvider()

    if ctx.invoked_subcommand not in ("export-artifacts", "replot", "nightly"):
        ensure_kubeconfig_works()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def prepare(ctx) -> int:
    """Prepare phase - Set up environment and dependencies."""
    return run_prepare_sequence()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def preflight(ctx) -> int:
    """Preflight check phase - Validate required CRDs exist before testing."""
    return preflight_toolbox_run()


def _sync_dashboard_csv() -> None:
    try:
        dashboard_csv.sync_dashboard_csv(dashboard_csv.find_dashboard_csv())
    except Exception as e:
        ci_lib.add_notification_file(
            "DASHBOARD_CSV_SYNC_FAILED", f"Could not append the results to the dashboard CSV: {e}"
        )
        raise


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def test(ctx) -> int:
    """Test phase - Execute the main testing logic."""
    # Trigger config review analysis asynchronously (don't block test execution)
    trigger_config_review_for_ci(env.BASE_ARTIFACT_DIR, async_mode=True)

    # Run all tests first
    from projects.llm_d.orchestration.test_phase import run_all_tests

    max_exit_code = run_all_tests(stop_on_error=False)

    hard_failed = max_exit_code != 0
    failure_message = f"Tests completed with exit code {max_exit_code}" if hard_failed else None

    # Soft failures recorded as *-failed notification files (e.g. the
    # profiler phase) fail the run without discarding its results, matching
    # the rhaiis warning semantics: post-processing still runs and the
    # dashboard CSV is still synced, but the job exits red.
    test_warnings = ci_lib.get_failure_notification_names()
    warning_message = None
    if test_warnings:
        warning_message = f"Test completed with {len(test_warnings)} warning(s): " + "; ".join(
            test_warnings
        )
        logger.warning(warning_message)
        if not hard_failed:
            max_exit_code = 1

    exit_msg = None
    # Run post-processing once after all tests
    try:
        if hard_failed:
            outcome = TestPhaseOutcome("FAILED", failure_message)
        else:
            # A warning-only failure still produced valid benchmark data: the
            # post-processing outcome stays a success so the KPI and MLflow
            # exports are not marked as test-failed.
            outcome = TestPhaseOutcome("SUCCESS", warning_message)

        status = run_postprocess_after_test(env.BASE_ARTIFACT_DIR, test_outcome=outcome)

        if status is None or not status.get("success", False):
            if max_exit_code == 0:
                max_exit_code = 1  # Set exit code to 1 if post-processing failed but tests passed

        # Export the profiler traces captured by the test phase (no-op when
        # none were captured): the test phase captures data, the exports run
        # here with the other post-test exports — regardless of the test
        # outcome, the captured traces are valid data.
        profiler_phase.upload_captured_traces(env.BASE_ARTIFACT_DIR)

        # Only results of test runs that did not hard-fail go to the
        # dashboard: a warning-only failure still produced valid data.
        if not hard_failed and dashboard_csv.is_enabled():
            _sync_dashboard_csv()

        if max_exit_code == 0 and status.get("base_directory"):
            digest = config.project.get_config("runtime.requested_epp_digest")
            if digest:
                postprocess_status = PostprocessStatus.from_orchestration_result(status)
                postprocess_status.extra_mlflow_parameters[EPP_DIGEST_PARAMETER] = digest
                status_path = (
                    Path(postprocess_status.base_directory)
                    / "status_files"
                    / POSTPROCESS_STATUS_FILENAME
                )
                pending_path = status_path.with_suffix(".tmp")
                save_postprocess_status_yaml(postprocess_status, pending_path)
                pending_path.replace(status_path)

    except Exception as e:
        exit_msg = f"Test failed: {e}"
        logger.exception(e)
        if max_exit_code == 0:
            max_exit_code = 1  # Set exit code to 1 if post-processing failed but tests passed

    if not max_exit_code:
        return 0, ExitCategory.SUCCESS, ""

    return (
        max_exit_code,
        ExitCategory.TEST_FAILURE,
        exit_msg
        or failure_message
        or warning_message
        or f"Tests failed with exit code {max_exit_code}",
    )


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def pre_cleanup(ctx) -> int:
    """Cleanup phase - Clean up resources and finalize."""
    from projects.llm_d.orchestration import runtime_config

    for run_spec in runtime_config.get_run_specs():
        with runtime_config.activate_run_spec(run_spec):
            cleanup_toolbox_run(namespace=run_spec.namespace)
    cleanup_operators()
    return 0


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def post_cleanup(ctx) -> int:
    """Cleanup phase - Clean up resources and finalize."""
    from projects.llm_d.orchestration import runtime_config

    for run_spec in runtime_config.get_run_specs():
        with runtime_config.activate_run_spec(run_spec):
            cleanup_toolbox_run(namespace=run_spec.namespace)
    cleanup_operators()
    return 0


def _nightly_catalog_vaults() -> list[str]:
    if config.project.get_config("nightly.source") != "quay":
        return []
    return [config.project.get_config("platform.rhoai.custom_catalog.pull_secret.vault.name")]


def _remove_epp_digest_from_kpi_parameters(artifact_root: Path) -> None:
    if not config.project.get_config("runtime.requested_epp_digest"):
        return

    # The digest in kpis.json identifies the measured image. Only the final
    # test status should supply the MLflow parameter that the checker reads.
    for run_dir in discover_run_dirs(artifact_root):
        path = run_dir / PARAMETERS_FILE
        if path.is_file():
            parameters = json.loads(path.read_text(encoding="utf-8"))
            if EPP_DIGEST_PARAMETER in parameters:
                del parameters[EPP_DIGEST_PARAMETER]
                write_json(path, parameters)


def _resolve_spec_defaults(spec: dict) -> None:
    if spec.get("pipeline") == "nightly":
        secret_refs = spec.get("secretRefs") or []
        spec["secretRefs"] = list(dict.fromkeys([*secret_refs, *_nightly_catalog_vaults()]))

    if not spec.get("cluster") and not spec.get("clusterless"):
        default_cluster = config.project.get_config("ci_job.llm_d.default_cluster", None)
        if default_cluster:
            spec["cluster"] = default_cluster
            logger.info(f"Set spec.cluster to default: {default_cluster}")


main.add_command(
    create_fournos_resolve_entrypoint(
        vault_list_funcs=[
            vault.phase_vault_list_all,
            rhoai_list_mandatory_vaults,
            vault.phase_vault_list_all,
            caliper_export_list_vaults,
            caliper_export_list_optional_vaults,
            caliper_agentic_list_vaults,
            dashboard_csv.list_vaults,
        ],
        spec_resolver_func=_resolve_spec_defaults,
    )
)
main.add_command(caliper_export_entrypoint)
main.add_command(caliper_replot_entrypoint)
main.add_command(nightly_entrypoint)

if __name__ == "__main__":
    main()
