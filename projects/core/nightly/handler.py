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
from projects.core.library import ci as ci_lib
from projects.core.library import config, env
from projects.core.library.config import requires
from projects.core.library.postprocess import create_test_metadata
from projects.core.nightly.base_receiver import ResolvedImage

logger = logging.getLogger(__name__)
NIGHTLY_OUTCOME_FILE = "nightly_outcome.txt"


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

    return source_name, source_cfg


def _resolve_class(dotted_path: str):
    """Import a class from a dotted path like 'projects.foo.bar.MyClass'."""
    module_path, class_name = dotted_path.rsplit(".", 1)
    mod = importlib.import_module(module_path)
    return getattr(mod, class_name)


def _get_forge_job_env(
    forge_pull_sha: str | None, forge_pull_number: int | str | None
) -> dict[str, str]:
    """Choose the Forge ref passed to the child FournosJob.

    An explicit SHA takes precedence over an explicit PR number. If neither
    is configured, inherit the resolved parent ref, then its PR number.
    """
    if forge_pull_sha:
        return {"PULL_PULL_SHA": str(forge_pull_sha)}
    if forge_pull_number:
        return {"PULL_NUMBER": str(forge_pull_number)}
    if inherited_pull_sha := os.environ.get("PULL_PULL_SHA"):
        return {"PULL_PULL_SHA": inherited_pull_sha}
    if inherited_pull_number := os.environ.get("PULL_NUMBER"):
        return {"PULL_NUMBER": inherited_pull_number}
    return {}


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
    project: str, image: ResolvedImage, source_name: str, verifier_cfg: dict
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
    if image_version == last_version:
        logger.info("Version %s already tested. No new run needed.", image_version)
        ci_lib.add_notification_file(
            "nightly-noop", f"Version {image_version} already tested — no-op."
        )
        (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("no-op")
        return None

    logger.info("New version detected: %s (previous: %s)", image_version, last_version or "<none>")
    child_mlflow_run_metadata = _create_fournos_job(project, image, verifier_cfg, verifier)

    result_msg = f"FournosJob completed for {project} version {image_version}"
    ci_lib.add_notification_file("nightly-triggered", result_msg)
    (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("success")
    return child_mlflow_run_metadata


@requires(
    cluster="nightly.cluster",
    pipeline="nightly.pipeline",
    preset="nightly.preset",
    owner="nightly.owner",
)
def _create_fournos_job(
    project: str, image: ResolvedImage, verifier_cfg: dict, verifier, _cfg
) -> dict[str, str] | None:
    """Create a FournosJob for the full test run using the fournos_launcher toolbox."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import run as submit_and_wait

    namespace = os.environ.get("FOURNOS_WORKLOAD_NAMESPACE", "fournos-workloads")

    args_list = [_cfg.preset] if _cfg.preset else []

    forge_pull_sha = config.project.get_config(
        "nightly.forge_pull_sha", None, print=False, warn=False
    )
    forge_pull_number = config.project.get_config(
        "nightly.forge_pull_number", None, print=False, warn=False
    )

    # Fournos resolves PULL_NUMBER to its latest commit before this phase.
    job_env = _get_forge_job_env(forge_pull_sha, forge_pull_number)

    version = image.version
    overrides = dict(config.project.get_config("nightly.child_overrides", {}, warn=False))
    if version_key := config.project.get_config("nightly.version_key", None, warn=False):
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
        exclusive=_cfg.cluster is not None,
        wait=True,
    )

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
    completion_messages = {
        "no-op": "No new image version was detected, so no child job was launched.",
        "success": "The nightly child job completed successfully.",
        "error": "The nightly run failed. See task logs for failure details.",
    }
    completion_message = completion_messages.get(
        outcome, "The nightly run failed. See task logs for failure details."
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


def run():
    """Entrypoint for the nightly phase."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    project = config.project.get_config("project.name")
    source_name, source_cfg = _get_source_config()
    receiver_cfg = source_cfg["receiver"]
    verifier_cfg = source_cfg["verifier"]
    version_parameter = verifier_cfg.get("version_parameter")
    logger.info("Project: %s, nightly source bundle: %s", project, source_name)

    image_version: str | None = None
    child_mlflow_run_metadata: dict[str, str] | None = None
    try:
        try:
            image = _receive_image(source_name, receiver_cfg)
            image_version = image.version
        except Exception as exc:
            logger.error("receive-image failed (%s); error details redacted", type(exc).__name__)
            (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("error")
            ci_lib.add_notification_file(
                "nightly-receive-image-failed",
                "FATAL: image receiver failed; error details were redacted to protect credentials.",
            )
            raise RuntimeError(
                "Nightly image receiver failed; error details were redacted"
            ) from None

        try:
            child_mlflow_run_metadata = _confirm_nightly(project, image, source_name, verifier_cfg)
        except Exception as exc:
            logger.error("confirm-nightly failed (%s); error details redacted", type(exc).__name__)
            (env.ARTIFACT_DIR / NIGHTLY_OUTCOME_FILE).write_text("error")
            ci_lib.add_notification_file(
                "nightly-confirm-failed",
                "FATAL: nightly verification or job submission failed; "
                "error details were redacted to protect credentials.",
            )
            raise RuntimeError(
                "Nightly verification or job submission failed; error details were redacted"
            ) from None
    finally:
        _create_test_metadata(image_version, version_parameter, child_mlflow_run_metadata)
