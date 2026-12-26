"""Nightly pipeline handler — single phase that orchestrates:

1. Resolve the latest available image version (via project's ImageReceiver)
2. Compare against last tested version (via project's NightlyVerifier)
3. Create a FournosJob if a new version is detected

Error visibility is provided via notification files in the CI metadata directory.
"""

from __future__ import annotations

import importlib
import json
import logging
import os

from projects.caliper.engine.kpi.dataclasses import CompletionData
from projects.core.dsl.runtime import TaskExecutionError
from projects.core.library import ci as ci_lib
from projects.core.library import config, env
from projects.core.library.config import requires
from projects.core.library.postprocess import create_test_metadata
from projects.core.nightly.base_receiver import ResolvedImage

logger = logging.getLogger(__name__)
NIGHTLY_OUTCOME_FILE = "nightly_outcome.txt"
NIGHTLY_COMPLETION_MESSAGES = {
    "no-op": "No new image version was detected, so no child job was launched.",
    "success": "The nightly child job completed successfully.",
    "error": "The nightly run failed. See task logs for failure details.",
}


def _get_source_config() -> tuple[str, dict]:
    """Load the selected source bundle, including its receiver and verifier."""
    source_name = config.project.get_config("nightly.source")
    if not isinstance(source_name, str) or not source_name.strip():
        raise ValueError("nightly.source must be a non-empty string")

    source_cfg = config.project.get_config(f"nightly.sources.{source_name}")
    if not isinstance(source_cfg, dict):
        raise TypeError(f"nightly.sources.{source_name} must be a mapping")

    for kind in ("receiver", "verifier"):
        plugin_cfg = source_cfg.get(kind)
        if not isinstance(plugin_cfg, dict):
            raise TypeError(f"nightly.sources.{source_name}.{kind} must be a mapping")
        if not isinstance(plugin_cfg.get("class"), str):
            raise ValueError(
                f"nightly.sources.{source_name}.{kind}.class must be a dotted class path"
            )

    if (launcher_cfg := source_cfg.get("launcher")) is not None:
        if not isinstance(launcher_cfg, dict):
            raise TypeError(f"nightly.sources.{source_name}.launcher must be a mapping")
        if not isinstance(launcher_cfg.get("class"), str):
            raise ValueError(
                f"nightly.sources.{source_name}.launcher.class must be a dotted class path"
            )

    return source_name, source_cfg


def _resolve_class(dotted_path: str):
    """Import a class from a dotted path like 'projects.foo.bar.MyClass'."""
    module_path, class_name = dotted_path.rsplit(".", 1)
    mod = importlib.import_module(module_path)
    return getattr(mod, class_name)


def _get_fjob_env(fjob_env: dict, extra_env: dict | None = None) -> dict[str, str]:
    """Build the env passed to the child FournosJob.

    ``fjob_env`` (``nightly.fjob.env``) maps env keys to their configured
    values (null = inherit from the parent job).

    A configured value is an explicit selection: the first key with a value is
    forwarded alone, beating the parent job's environment.

    When no key is configured, every key set in the parent job's environment
    is forwarded. The child then keeps the parent's resolved commit
    (``PULL_PULL_SHA``) *and* its PR identity (``PULL_NUMBER``): the Fournos
    bootstrap pins the child checkout on the SHA, while the PR number makes
    the child run report its result on the parent's PR.

    Configured or inherited extraEnv values override matching env entries.
    """
    if not isinstance(fjob_env, dict) or not fjob_env:
        raise ValueError("nightly.fjob.env must be a non-empty mapping of env keys")

    def validate_env(mapping, config_name, *, optional=False):
        if mapping is None and optional:
            return
        if not isinstance(mapping, dict):
            raise ValueError(f"{config_name} must be a mapping of environment variables")
        for env_key, configured in mapping.items():
            if not isinstance(env_key, str) or not env_key.strip():
                raise ValueError(f"{config_name} keys must be non-empty strings, got {env_key!r}")
            if configured is None or isinstance(configured, str):
                continue
            if isinstance(configured, int) and not isinstance(configured, bool):
                continue
            raise ValueError(
                f"{config_name}['{env_key}'] must be a string, an integer, or null, "
                f"got {type(configured).__name__}"
            )

    validate_env(fjob_env, "nightly.fjob.env")
    validate_env(extra_env, "nightly.fjob.extraEnv", optional=True)

    for env_key, configured in fjob_env.items():
        if configured:
            selected_env = {env_key: str(configured)}
            break
    else:
        selected_env = {
            env_key: inherited for env_key in fjob_env if (inherited := os.environ.get(env_key))
        }

    for env_key, configured in (extra_env or {}).items():
        value = configured if configured is not None else os.environ.get(env_key)
        if value is not None:
            selected_env[env_key] = str(value)

    return selected_env


def _receive_image(receiver_name: str, receiver_cfg: dict) -> ResolvedImage:
    """Resolve the latest available version using the selected receiver."""
    receiver_cls = _resolve_class(receiver_cfg["class"])
    receiver = receiver_cls(receiver_cfg)

    logger.info("Using receiver '%s': %s", receiver_name, type(receiver).__name__)
    image = receiver.resolve()
    version = image.version
    logger.info("Resolved version: %s", version)

    version_file = env.BASE_ARTIFACT_DIR / "resolved_version.txt"
    version_file.write_text(version)

    (env.ARTIFACT_DIR / "resolved_version.txt").write_text(version)
    return image


def _confirm_nightly(
    project: str,
    image: ResolvedImage,
    source_name: str,
    verifier_cfg: dict,
    launcher_cfg: dict | None = None,
) -> dict[str, str] | None:
    """Compare resolved version against last tested, create FournosJob if new."""
    verifier_cls = _resolve_class(verifier_cfg["class"])
    verifier = verifier_cls(verifier_cfg)

    logger.info("Using verifier from source bundle '%s': %s", source_name, type(verifier).__name__)
    last_version = verifier.get_last_tested_version()
    if last_version is None:
        logger.info("No previous tested version found; this is the initial nightly run.")
    logger.info("Last tested version: '%s'", last_version or "<none>")

    image_version = image.version

    if config.project.get_config("nightly.force"):
        logger.info(
            "nightly.force is set: ignoring the verifier verdict "
            "(resolved version %s, last tested %s) and retriggering the child job.",
            image_version,
            last_version or "<none>",
        )
        ci_lib.add_notification_file(
            "nightly-forced",
            f"nightly.force is set: retriggering the child job for version {image_version} "
            f"despite the verifier verdict (last tested: {last_version or '<none>'}).",
        )
    elif image_version == last_version:
        logger.info("Version %s already tested. No new run needed.", image_version)
        ci_lib.add_notification_file(
            "nightly-noop", f"Version {image_version} already tested — no-op."
        )
        (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("no-op")
        return None
    else:
        logger.info(
            "New version detected: %s (previous: %s)", image_version, last_version or "<none>"
        )
    if launcher_cfg is not None:
        launcher_cls = _resolve_class(launcher_cfg["class"])
        launcher = launcher_cls(launcher_cfg)
        logger.info(
            "Using launcher from source bundle '%s': %s", source_name, type(launcher).__name__
        )
        child_mlflow_run_metadata = launcher.launch(
            project=project,
            image=image,
            last_version=last_version,
            verifier_cfg=verifier_cfg,
            verifier=verifier,
        )
    else:
        child_mlflow_run_metadata = _create_fournos_job(project, image, verifier_cfg, verifier)

    result_msg = f"FournosJob completed for {project} version {image_version}"
    ci_lib.add_notification_file("nightly-triggered", result_msg)
    if child_mlflow_run_metadata and child_mlflow_run_metadata.get("run_url"):
        _notify_child_job(child_mlflow_run_metadata)
    (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("success")
    return child_mlflow_run_metadata


def _notify_child_job(child_run_metadata: dict[str, str]) -> None:
    """Report the spawned child job (name + MLflow link) as a markdown notification.

    The markdown twin overrides the plain-text ``nightly-triggered``
    notification in the rendered GitHub notification.
    """
    job_name = child_run_metadata.get("fjob_name", "<unknown>")
    run_url = child_run_metadata["run_url"]
    message = f"Spawned the child job [`{job_name}`]({run_url})."
    ci_lib.add_notification_file("nightly-triggered", message, markdown=True)


def _child_job_failed(verifier, job_error) -> ci_lib.CIError:
    """Build the CIError reporting a failed child FournosJob.

    A failed child job is the test verdict, not a nightly-internal error:
    the exit category distinguishes a pipeline failure (``test_failure``)
    from the child never producing a verdict (``infra_failure``), instead of
    the generic ``internal_error`` the uncaught error would get.

    The reported error stays short — the child job name only. The link to the
    child MLflow run, when one can be resolved, lives in the failure
    notification, not in the exit reason. The FournosJob-level details (task
    counts, shutdown message) stay in the task logs and FAILURE.txt through
    the exception chain; the child run itself holds the failure cause.
    """
    category = (
        ci_lib.ExitCategory.TEST_FAILURE
        if job_error.error_type == "failure"
        else ci_lib.ExitCategory.INFRA_FAILURE
    )

    logger.warning(
        "Child FournosJob %s failed (%s): %s",
        job_error.job_name,
        job_error.error_type,
        job_error.failure_message,
    )

    run_url = _child_run_url(verifier, job_error.job_name)

    if run_url:
        ci_lib.add_notification_file(
            "nightly-child-failed",
            f"The child job [`{job_error.job_name}`]({run_url}) failed.",
            markdown=True,
        )
    else:
        ci_lib.add_notification_file(
            "nightly-child-failed",
            f"The child job `{job_error.job_name}` failed.",
        )

    return ci_lib.CIError(f"The nightly child job `{job_error.job_name}` failed.", category)


def _child_run_url(verifier, job_name: str) -> str | None:
    """Resolve the MLflow run URL of a child job, best-effort.

    The URL enriches the failure notification; a resolution failure must not
    mask the job failure itself, but is logged to stay visible.
    """
    get_job_run_metadata = getattr(verifier, "get_job_run_metadata", None)
    if not callable(get_job_run_metadata):
        return None

    try:
        return (get_job_run_metadata(job_name) or {}).get("run_url")
    except Exception:
        logger.warning(
            "Could not resolve the MLflow run of the failed child job %s",
            job_name,
            exc_info=True,
        )
        return None


@requires(
    cluster="nightly.fjob.cluster",
    exclusive="nightly.fjob.exclusive",
    priority="nightly.fjob.priority",
    pipeline="nightly.fjob.pipeline",
    owner="nightly.fjob.owner",
    capture_pod_logs="nightly.fjob.capture_pod_logs",
)
def _create_fournos_job(
    project: str, image: ResolvedImage, verifier_cfg: dict, verifier, _cfg
) -> dict[str, str] | None:
    """Create a FournosJob for the full test run using the fournos_launcher toolbox."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import (
        FournosJobFailureError,
    )
    from projects.fournos_launcher.toolbox.submit_and_wait.main import (
        run as submit_and_wait,
    )

    namespace = os.environ.get("FOURNOS_WORKLOAD_NAMESPACE", "fournos-workloads")

    forge_args = config.project.get_config("nightly.forge.args")
    if forge_args is None:
        args_list = []
    elif isinstance(forge_args, list) and all(
        isinstance(arg, str) and arg.strip() for arg in forge_args
    ):
        args_list = forge_args
    else:
        raise ValueError("nightly.forge.args must be null or a list of non-empty strings")

    fjob_env = config.project.get_config("nightly.fjob.env")
    extra_fjob_env = config.project.get_config("nightly.fjob.extraEnv")

    # Fournos resolves PULL_NUMBER to its latest commit before this phase, so
    # a PR-launched parent carries a PULL_PULL_SHA consistent with its
    # PULL_NUMBER: forwarding both pins the child checkout on the same commit
    # while keeping the PR identity.
    job_env = _get_fjob_env(fjob_env, extra_fjob_env)

    version = image.version
    overrides = dict(config.project.get_config("nightly.forge.configOverrides") or {})
    if version_key := config.project.get_config("nightly.forge.version_key"):
        overrides[version_key] = version
    overrides.update(image.overrides)
    if mlflow_experiment := verifier_cfg.get("experiment"):
        overrides["caliper.export.backend.mlflow.config.experiment"] = mlflow_experiment
        logger.info("MLflow experiment override: %s", mlflow_experiment)

    logger.info(
        "Creating FournosJob: project=%s, version=%s, cluster=%s, pipeline=%s",
        project,
        version,
        _cfg.cluster,
        _cfg.pipeline,
    )

    exclusive = _cfg.exclusive
    if exclusive is None:
        exclusive = _cfg.cluster is not None
    priority = _cfg.priority or ""

    try:
        job_context = submit_and_wait(
            project,
            cluster_name=_cfg.cluster,
            clusterless=_cfg.cluster is None,
            args=args_list,
            variables_overrides=overrides,
            namespace=namespace,
            owner=_cfg.owner,
            display_name=f"nightly {project} {version}",
            pipeline_name=_cfg.pipeline,
            env=job_env,
            exclusive=exclusive,
            priority=priority,
            capture_pod_logs=_cfg.capture_pod_logs,
            wait=True,
        )
    except (TaskExecutionError, ExceptionGroup) as exc:
        # submit_and_wait raises a single TaskExecutionError, or an
        # ExceptionGroup of them when @always tasks also failed.
        errors = exc.exceptions if isinstance(exc, ExceptionGroup) else [exc]
        job_error = next(
            (
                error.__cause__
                for error in errors
                if isinstance(error, TaskExecutionError)
                and isinstance(error.__cause__, FournosJobFailureError)
            ),
            None,
        )
        if job_error is None:
            raise
        raise _child_job_failed(verifier, job_error) from exc

    job_name = getattr(job_context, "final_job_name", None)
    get_job_run_metadata = getattr(verifier, "get_job_run_metadata", None)
    if not job_name or not callable(get_job_run_metadata):
        logger.info("Child MLflow run metadata is unavailable for the selected verifier")
        return None

    try:
        run_metadata = get_job_run_metadata(job_name)
    except Exception as exc:
        logger.warning(
            "Could not resolve child MLflow run metadata (%s); omitting status parameters",
            type(exc).__name__,
        )
        return None

    if run_metadata:
        logger.info("Resolved child MLflow parent run URL for Fournos job %s", job_name)
        run_metadata["fjob_name"] = job_name
    return run_metadata


def _create_test_metadata(
    version: str | None,
    version_parameter: str | None,
    child_mlflow_run_metadata: dict[str, str] | None = None,
) -> None:
    """Write Caliper test metadata so the caliper export ``run_naming``
    templates can resolve the ``{outcome}`` placeholder and export nightly parameters.

    The metadata marker and ``parameters.json`` are stored in a dedicated
    ``NextArtifactDir`` so the nightly status forms its own test directory
    in the artifact tree."""
    outcome_file = env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE
    outcome = outcome_file.read_text().strip() if outcome_file.exists() else "error"
    completion_message = NIGHTLY_COMPLETION_MESSAGES.get(
        outcome, NIGHTLY_COMPLETION_MESSAGES["error"]
    )

    parameters = {"outcome": outcome}
    if version is not None and isinstance(version_parameter, str) and version_parameter.strip():
        parameters[version_parameter] = version
    if child_mlflow_run_metadata:
        if child_mlflow_run_url := child_mlflow_run_metadata.get("run_url"):
            parameters["child_mlflow_run_url"] = child_mlflow_run_url
        if test_experiment := child_mlflow_run_metadata.get("test_experiment"):
            parameters["test_experiment"] = test_experiment

    labels = {"outcome": outcome}
    with env.NextArtifactDir("nightly_metadata"):
        create_test_metadata(
            env.ARTIFACT_DIR,
            labels,
            dump_config=False,
            completion=CompletionData(
                success=outcome in ("no-op", "success"),
                message=completion_message,
            ),
        )
        logger.info("Wrote test labels: %s", labels)

        parameters_file = env.ARTIFACT_DIR / "parameters.json"
        parameters_file.write_text(json.dumps(parameters, indent=2, sort_keys=True) + "\n")
    logger.info("Wrote nightly MLflow parameters: %s", sorted(parameters))


def run() -> str:
    """Entrypoint for the nightly phase.

    Returns the run outcome, ``"no-op"`` (no new version) or ``"success"``
    (child job launched); error paths raise.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    project = config.project.get_config("project.name")
    source_name, source_cfg = _get_source_config()
    receiver_cfg = source_cfg["receiver"]
    verifier_cfg = source_cfg["verifier"]
    launcher_cfg = source_cfg.get("launcher")
    version_parameter = verifier_cfg.get("version_parameter")
    logger.info("Project: %s, nightly source bundle: %s", project, source_name)

    image_version: str | None = None
    child_mlflow_run_metadata: dict[str, str] | None = None
    try:
        try:
            image = _receive_image(source_name, receiver_cfg)
            image_version = image.version
        except Exception as exc:
            logger.exception("receive-image failed")
            (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("error")
            ci_lib.add_notification_file(
                "nightly-receive-image-failed",
                f"FATAL: image receiver failed ({type(exc).__name__}): {exc}",
            )
            raise

        try:
            child_mlflow_run_metadata = _confirm_nightly(
                project, image, source_name, verifier_cfg, launcher_cfg
            )
        except ci_lib.CIError:
            # Already reported with a dedicated notification file and exit
            # category (e.g. the child job failed).
            (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("error")
            raise
        except Exception as exc:
            logger.exception("confirm-nightly failed")
            (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("error")
            ci_lib.add_notification_file(
                "nightly-confirm-failed",
                f"FATAL: nightly verification or job submission failed "
                f"({type(exc).__name__}): {exc}",
            )
            raise
    finally:
        _create_test_metadata(image_version, version_parameter, child_mlflow_run_metadata)

    outcome_file = env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE
    return outcome_file.read_text().strip() if outcome_file.exists() else "error"
