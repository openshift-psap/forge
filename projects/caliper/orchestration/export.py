"""
Config-driven Caliper artifact export for FORGE orchestration projects (e.g. skeleton).

Validates :class:`~projects.caliper.orchestration.export_config.CaliperOrchestrationExportConfig`
and calls :func:`projects.caliper.engine.file_export.run_artifacts_export` /
:func:`projects.caliper.engine.file_export.run_multi_run_artifacts_export`.
"""

from __future__ import annotations

import copy
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from projects.caliper.engine.constants import (
    LEGACY_METADATA_FILE,
    METADATA_FILE,
    MLFLOW_DESTINATION_FILE,
)
from projects.caliper.engine.file_export.artifacts_export_run import (
    discover_run_dirs,
    run_artifacts_export,
)
from projects.caliper.engine.file_export.mlflow_config import (
    load_mlflow_config_yaml,
    project_metadata_fields,
)
from projects.caliper.engine.kpi.dataclasses import MlflowDestination
from projects.caliper.orchestration.censoring import (
    orchestration_apply_censoring,
)
from projects.caliper.orchestration.export_config import (
    CaliperOrchestrationExportConfig,
)
from projects.caliper.orchestration.mlflow_credentials import load_mlflow_connection
from projects.caliper.orchestration.postprocess import POSTPROCESS_STATUS_FILENAME
from projects.core.library import config, env
from projects.core.library.config import requires
from projects.core.library.export_notifications import ExportStatus

logger = logging.getLogger(__name__)

# Native trace export receipts, under the export step's own directory.
TRACE_EXPORT_RECEIPTS_DIRNAME = "trace_export_receipts"


class CaliperExportError(Exception):
    """Base exception for Caliper export errors."""

    pass


class ExportFailedException(CaliperExportError):
    """Exception raised when export fails."""

    pass


# ---------------------------------------------------------------------------
# Run naming helpers
# ---------------------------------------------------------------------------

_TIMESTAMP_RE = re.compile(r"(\d{8}-\d{6})")
_DIR_INDEX_RE = re.compile(r"^(\d+__)")
_FIELD_SOURCES = ("env", "config", "label", "literal")


@dataclass(frozen=True)
class RunNamingContext:
    """Resolved values available to run-name templates.

    Precedence is shared fields, then project labels, then user fields, with
    the reserved ``prefix`` and ``timestamp`` values applied last.
    """

    prefix: str
    timestamp: str
    shared_fields: dict[str, str]
    labels: dict[str, str]
    user_fields: dict[str, str]

    def as_template_fields(self) -> dict[str, str]:
        return {
            **self.shared_fields,
            **self.labels,
            **self.user_fields,
            "prefix": self.prefix,
            "timestamp": self.timestamp,
        }


def _extract_timestamp_from_fjob() -> str:
    """Extract YYYYMMDD-HHMMSS timestamp from FJOB_NAME env var."""
    fjob = os.environ.get("FJOB_NAME", "")
    m = _TIMESTAMP_RE.search(fjob)
    return m.group(1) if m else ""


def _current_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _run_naming_timestamp() -> str:
    """Use the fjob timestamp when present, otherwise the current UTC time."""
    return _extract_timestamp_from_fjob() or _current_timestamp()


def _stringify(value: Any) -> str:
    return "" if value is None else str(value)


def _config_value(path: str, default: str = "") -> str:
    if config.project is None:
        return default
    value = config.project.get_config(path, default, print=False, warn=False)
    return default if value is None else _stringify(value)


def _shared_run_naming_fields() -> dict[str, str]:
    """Resolve Caliper-provided fields shared by every run in an export."""
    return {
        "fjob_name": os.environ.get("FJOB_NAME", "") or _config_value("ci_job.fjob_name"),
        "fjob_display_name": _config_value("ci_job.display_name"),
        "fjob_owner": _config_value("ci_job.owner"),
        "fjob_project": _config_value("project.name"),
        "fjob_cluster": _config_value("ci_job.cluster"),
        "fjob_pipeline": _config_value("ci_job.pipeline"),
        "pull_number": os.environ.get("PULL_NUMBER", "") or _config_value("ci_job.gh.pr.num"),
        "pull_sha": os.environ.get("PULL_PULL_SHA", ""),
        "pull_base_ref": os.environ.get("PULL_BASE_REF", ""),
    }


def _resolve_user_fields(field_specs: Any, labels: dict[str, str]) -> dict[str, str]:
    """Resolve ``run_naming.fields`` from env, config, labels, or literals."""
    if field_specs is None:
        return {}
    if not isinstance(field_specs, dict):
        raise ValueError("run_naming.fields must be a mapping")

    resolved: dict[str, str] = {}
    for name, spec in field_specs.items():
        if not isinstance(name, str) or not name:
            raise ValueError("run_naming.fields names must be non-empty strings")
        if isinstance(spec, dict):
            sources = [source for source in _FIELD_SOURCES if source in spec]
            if len(sources) != 1:
                raise ValueError(
                    f"run_naming.fields.{name} must define exactly one of: "
                    + ", ".join(_FIELD_SOURCES)
                )
            source = sources[0]
            default = _stringify(spec.get("default", ""))
            if source == "literal":
                value = spec["literal"]
            elif source == "env":
                value = os.environ.get(str(spec["env"]), default)
            elif source == "config":
                value = _config_value(str(spec["config"]), default)
            else:
                value = labels.get(str(spec["label"]), default)
        else:
            value = spec
        resolved[name] = _stringify(value)
    return resolved


def _read_test_labels(run_dir: Path) -> dict[str, str]:
    """Read labels from test metadata file in a run directory."""
    # Try new format first, fall back to legacy
    marker = run_dir / METADATA_FILE
    if not marker.exists():
        marker = run_dir / LEGACY_METADATA_FILE
    if not marker.is_file():
        return {}
    try:
        data = yaml.safe_load(marker.read_text(encoding="utf-8"))
        labels = data.get("labels", {}) if isinstance(data, dict) else {}
        return labels if isinstance(labels, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def _format_run_name(
    template: str,
    labels: dict[str, str],
    *,
    prefix: str,
    timestamp: str,
    shared_fields: dict[str, str] | None = None,
    user_fields: dict[str, str] | None = None,
) -> str:
    """Format a run name using shared, project, and user-defined fields."""
    context = RunNamingContext(
        prefix=prefix,
        timestamp=timestamp,
        shared_fields=shared_fields or {},
        labels=labels,
        user_fields=user_fields or {},
    )
    try:
        return template.format_map(context.as_template_fields())
    except (KeyError, ValueError) as e:
        logger.warning("Run naming template error (%s), falling back to raw template", e)
        return template


def _format_run_name_for_labels(
    template: str,
    labels: dict[str, str],
    *,
    naming_cfg: dict[str, Any],
    prefix: str,
    timestamp: str,
    shared_fields: dict[str, str],
) -> str:
    user_fields = _resolve_user_fields(naming_cfg.get("fields"), labels)
    return _format_run_name(
        template,
        labels,
        prefix=prefix,
        timestamp=timestamp,
        shared_fields=shared_fields,
        user_fields=user_fields,
    )


def format_child_run_name(
    run_dir: Path,
    *,
    template: str,
    prefix: str,
    timestamp: str,
    shared_fields: dict[str, str] | None = None,
    naming_cfg: dict[str, Any] | None = None,
) -> str:
    """Build a child run name: preserve the NNN__ index prefix, apply the template for the rest."""
    dir_name = run_dir.name
    m = _DIR_INDEX_RE.match(dir_name)
    num_prefix = m.group(1) if m else ""
    labels = _read_test_labels(run_dir)
    formatted = _format_run_name_for_labels(
        template,
        labels,
        naming_cfg=naming_cfg or {},
        prefix=prefix,
        timestamp=timestamp,
        shared_fields=shared_fields or {},
    )
    return f"{num_prefix}{formatted}"


def resolve_run_names(
    run_dirs: list[Path],
    mlflow_config_data: dict[str, Any] | None,
    *,
    fallback_run_name: str | None = None,
) -> dict[str, str | None | dict[Path, str]]:
    """Resolve parent and child run names from ``run_naming`` config + test labels.

    Returns a dict with keys:
        parent_run_name: str | None
        single_run_name: str | None
        child_run_names: dict[Path, str] (mapping run_dir -> formatted name)
    """
    naming_cfg = (mlflow_config_data or {}).get("run_naming")
    if not naming_cfg or not isinstance(naming_cfg, dict):
        return {
            "parent_run_name": fallback_run_name,
            "single_run_name": None,
            "child_run_names": {},
        }

    prefix = naming_cfg.get("prefix", "")
    timestamp = _run_naming_timestamp()
    shared_fields = _shared_run_naming_fields()
    single_tpl = naming_cfg.get("single_run")
    parent_tpl = naming_cfg.get("parent_run")
    child_tpl = naming_cfg.get("child_run")

    result: dict[str, Any] = {
        "parent_run_name": fallback_run_name,
        "single_run_name": None,
        "child_run_names": {},
    }

    if len(run_dirs) == 1 and single_tpl:
        labels = _read_test_labels(run_dirs[0])
        result["single_run_name"] = _format_run_name_for_labels(
            single_tpl,
            labels,
            naming_cfg=naming_cfg,
            prefix=prefix,
            timestamp=timestamp,
            shared_fields=shared_fields,
        )

    if len(run_dirs) > 1 and parent_tpl:
        labels = _read_test_labels(run_dirs[0])
        result["parent_run_name"] = _format_run_name_for_labels(
            parent_tpl,
            labels,
            naming_cfg=naming_cfg,
            prefix=prefix,
            timestamp=timestamp,
            shared_fields=shared_fields,
        )

    if child_tpl:
        child_names: dict[Path, str] = {}
        for rd in run_dirs:
            child_names[rd] = format_child_run_name(
                rd,
                template=child_tpl,
                prefix=prefix,
                timestamp=timestamp,
                shared_fields=shared_fields,
                naming_cfg=naming_cfg,
            )
        result["child_run_names"] = child_names

    return result


def _collect_postprocess_mlflow_parameters(artifact_root: Path) -> dict[str, Any]:
    """Read parameters supplied by completed steps in their Caliper status files."""
    parameters = {}
    for status_file in sorted(artifact_root.rglob(f"status_files/{POSTPROCESS_STATUS_FILENAME}")):
        status = yaml.safe_load(status_file.read_text(encoding="utf-8"))
        if not isinstance(status, dict):
            continue
        for key, value in (status.get("extra_mlflow_parameters") or {}).items():
            if key in parameters and parameters[key] != value:
                raise ValueError(f"Conflicting extra MLflow parameter {key!r} in {status_file}")
            parameters[key] = value
    return parameters


def run_from_orchestration_config(
    caliper_cfg: dict[str, Any] | None,
    disable_censoring: bool = False,
    disable_file_export: bool = False,
) -> ExportStatus:
    """
    Run Caliper file export from orchestration config.

    Pass:

    * ``caliper.export`` from :func:`get_config` (inner mapping only), or
    * The full ``caliper`` object with an ``export`` key.

    Backends are selected only via flags such as ``backend.mlflow.enabled`` (not a
    free-form backend name list).

    If ``backend.mlflow.secrets`` uses the ``vault: { name, key }`` form, the process must
    have called :func:`projects.core.library.vault.init` with that vault name (as in the
    top-level ``vaults:`` list in project config) so :func:`vault.get_vault_content_path`
    can return the secrets file path.
    """

    try:
        export_cfg = CaliperOrchestrationExportConfig.model_validate(caliper_cfg["export"])
    except (ValidationError, ValueError) as e:
        logger.error("Invalid caliper export config: %s", e)
        raise

    raw_from = export_cfg.from_path
    if raw_from is None or (isinstance(raw_from, str) and not raw_from.strip()):
        raise ValueError("caliper.export.from is not set")
    from_path = Path(raw_from)
    if not from_path.exists():
        raise FileNotFoundError(f"caliper.export.from does not exist: {from_path}")

    backends = export_cfg.backend_list
    mlflow_backend_cfg = export_cfg.backend.mlflow

    status_yaml = env.ARTIFACT_DIR / "status.yaml"

    if "mlflow" not in backends:
        raise ValueError(
            f"only 'mlflow' backend export is supported at the moment (got '{' '.join(backends)}')."
        )

    vault_name = export_cfg.backend.mlflow.secrets.vault.name
    vault_mlflow_secret = export_cfg.backend.mlflow.secrets.vault.mlflow_secret
    connection = load_mlflow_connection(vault_name, vault_mlflow_secret)

    raw_cfg = mlflow_backend_cfg.config
    mlflow_config_data: dict[str, Any] | None = None
    if raw_cfg is None:
        pass
    elif isinstance(raw_cfg, dict):
        mlflow_config_data = copy.deepcopy(raw_cfg)
    else:
        mlflow_config_data = load_mlflow_config_yaml(Path(raw_cfg).expanduser().resolve())

    extra_parameters = _collect_postprocess_mlflow_parameters(from_path)
    if extra_parameters:
        mlflow_config_data = mlflow_config_data or {}
        parameters = mlflow_config_data.get("parameters") or {}
        mlflow_config_data["parameters"] = {**parameters, **extra_parameters}

    trace_export = _build_trace_export_context(export_cfg)

    run_dirs = discover_run_dirs(from_path)

    # Resume the single pre-created MLflow run persisted at the artifact root.
    job_destination = read_mlflow_destination_marker()
    discovered_run_id = job_destination.run_id if job_destination else None
    if discovered_run_id:
        logger.info("Found pre-created MLflow run_id: %s", discovered_run_id)
    if (
        export_cfg.mlflow_run_id
        and discovered_run_id
        and export_cfg.mlflow_run_id != discovered_run_id
    ):
        logger.error(
            "Conflicting MLflow run_ids: export config has %s, destination marker has %s. Using export config.",
            export_cfg.mlflow_run_id,
            discovered_run_id,
        )
    mlflow_run_id = export_cfg.mlflow_run_id or discovered_run_id

    # Resolve descriptive run names from labels + run_naming config
    naming = resolve_run_names(
        run_dirs, mlflow_config_data, fallback_run_name=export_cfg.mlflow_run_name
    )

    if len(run_dirs) > 1:
        if export_cfg.dry_run:
            logger.info(
                "dry-run: would export %d run dirs from %s (skipping)", len(run_dirs), from_path
            )
            return {
                "success": True,
                "final_status": "dry-run",
                "dry_run": True,
                "run_dirs": len(run_dirs),
            }
        else:
            _run_multi_run_export(
                export_cfg=export_cfg,
                from_path=from_path,
                status_yaml=status_yaml,
                connection=connection,
                mlflow_config_data=mlflow_config_data,
                run_dirs=run_dirs,
                mlflow_run_id=mlflow_run_id,
                resolved_parent_name=naming.get("parent_run_name"),
                child_run_names=naming.get("child_run_names") or {},
                disable_censoring=disable_censoring,
                disable_file_export=disable_file_export,
                trace_export=trace_export,
            )
    else:
        effective_name = (
            naming.get("single_run_name") if len(run_dirs) == 1 else None
        ) or export_cfg.mlflow_run_name

        mlflow_kwargs: dict[str, Any] = {
            "mlflow_experiment": export_cfg.mlflow_experiment,
            "mlflow_run_id": mlflow_run_id,
            "mlflow_run_name": effective_name,
            "mlflow_secrets_data": connection,
            "trace_export": trace_export,
        }
        if mlflow_config_data is not None:
            mlflow_kwargs["mlflow_config_data"] = mlflow_config_data

        # Apply censoring if enabled (in-place modification)
        censoring_occurred = orchestration_apply_censoring(from_path, export_cfg, disable_censoring)

        if disable_file_export:
            # Create mock status for notifications
            mock_status = {
                "success": True,
                "final_status": "success",
                "caliper_artifacts_export": {
                    "backends": {"mlflow": {"success": True, "run_id": "mock-disabled-export-id"}},
                },
                "duration": "0 seconds (export disabled)",
                "censoring_occurred": censoring_occurred,
            }
            # Write mock status to status file
            with open(status_yaml, "w") as f:
                yaml.dump(mock_status, f, indent=4)
        else:
            ret = run_artifacts_export(
                from_path=from_path,
                status_yaml_path=status_yaml,
                dry_run=export_cfg.dry_run,
                verbose=export_cfg.verbose,
                upload_workers=export_cfg.upload_workers,
                backend=backends,
                **mlflow_kwargs,
            )
            if ret != 0:
                raise ExportFailedException(f"Artifacts export failed (ret code = {ret})")

    with open(status_yaml) as f:
        status_dict = yaml.safe_load(f.read())

    # Create ExportStatus from loaded data
    status = ExportStatus.from_dict(status_dict)

    # Add censoring information to status
    if len(run_dirs) == 1:
        status.censoring_occurred = censoring_occurred

    return status


def _build_trace_export_context(export_cfg: CaliperOrchestrationExportConfig) -> Any:
    """Build the native trace ingestion context, or None when disabled.

    Returns None unless ``caliper.export.traces.enabled`` is true. Imported
    lazily so a tracing-disabled export never imports the tracing modules. The
    tracking URI, workspace, and credentials are resolved by the export code
    that already knows them and passed to ingestion explicitly. The export
    receipts go to this export step's directory, not into the test directories.
    """
    if not export_cfg.traces.enabled:
        return None

    from projects.caliper.engine.tracing.ingest import TraceExportContext

    return TraceExportContext(receipt_dir=Path(env.ARTIFACT_DIR) / TRACE_EXPORT_RECEIPTS_DIRNAME)


@requires(
    vault_name="caliper.export.backend.mlflow.secrets.vault.name",
    vault_key="caliper.export.backend.mlflow.secrets.vault.mlflow_secret",
    experiment="caliper.export.backend.mlflow.config.experiment",
    workspace="caliper.export.backend.mlflow.config.workspace",
)
def precreate_mlflow_run_if_configured(_cfg, force=False) -> MlflowDestination | None:
    """Pre-create an MLflow run and return its destination.

    Uses ``@requires`` to read vault and MLflow config from the project config.
    Returns ``None`` if MLflow is not configured. Errors from a configured
    MLflow setup are propagated to the caller.
    The returned destination contains ``run_id``, ``experiment_id``, and ``workspace``.

    Args:
      force: if not forced, precreate only on FournosCI
    """

    if not (force or env.running_inside_fournos()):
        logging.info("Not running inside FOURNOS CI, skipping the MLFLow run_id precreation.")
        return

    vault_name = _cfg.vault_name
    vault_key = _cfg.vault_key
    if not vault_name or not vault_key:
        logger.info("MLflow vault not configured, skipping run pre-creation")
        return None

    return precreate_mlflow_run(
        connection=load_mlflow_connection(vault_name, vault_key),
        experiment=_cfg.experiment or None,
        workspace=_cfg.workspace or None,
    )


def _mlflow_destination_path() -> Path:
    """Return the single job-level MLflow destination marker path."""
    configured_root = os.environ.get("ARTIFACT_BASE_DIR")
    if configured_root:
        artifact_root = Path(configured_root)
    elif env.BASE_ARTIFACT_DIR is not None:
        # In Fournos, ARTIFACT_DIR points to the current step directory
        # (for example /workspace/artifacts/03__test). The job marker must
        # live one level above it, alongside all step directories.
        artifact_root = env.BASE_ARTIFACT_DIR.parent
    else:
        raise RuntimeError(
            "Cannot write MLflow destination marker: base artifact directory is not set"
        )
    return artifact_root / MLFLOW_DESTINATION_FILE


def write_mlflow_destination_marker(
    destination: MlflowDestination,
) -> Path | None:
    """Persist the pre-created MLflow destination at the job artifact root.

    The marker is written only for Fournos CI jobs. It is created exclusively so a
    later phase cannot replace the destination selected for the job.
    """
    if not env.running_inside_fournos():
        logger.info("Not running inside FOURNOS CI, skipping MLflow destination marker")
        return None

    marker_path = _mlflow_destination_path()
    marker_path.parent.mkdir(parents=True, exist_ok=True)

    with marker_path.open("x", encoding="utf-8") as marker_file:
        yaml.safe_dump(destination.to_dict(), marker_file, sort_keys=False)
    logger.info("Created MLflow destination marker: %s", marker_path)

    return marker_path


def read_mlflow_destination_marker() -> MlflowDestination | None:
    """Read and validate the job-level MLflow destination marker."""
    marker_path = _mlflow_destination_path()
    if not marker_path.exists():
        return None
    if not marker_path.is_file():
        raise ValueError(f"Invalid MLflow destination marker: {marker_path}")

    marker_data = yaml.safe_load(marker_path.read_text(encoding="utf-8"))
    if not isinstance(marker_data, dict):
        raise ValueError(f"Invalid MLflow destination marker: {marker_path}")
    try:
        destination = MlflowDestination.from_dict(marker_data)
    except KeyError as error:
        raise ValueError(f"Incomplete MLflow destination in marker: {marker_path}") from error
    if not destination.run_id or not destination.experiment_id:
        raise ValueError(f"Incomplete MLflow destination in marker: {marker_path}")
    return destination


def ensure_mlflow_destination_marker() -> Path | None:
    """Create the job-level MLflow marker once, before a CI phase starts."""
    if not env.running_inside_fournos():
        logger.info("Not running inside FOURNOS CI, skipping MLflow destination marker")
        return None

    marker_path = _mlflow_destination_path()
    if marker_path.exists():
        read_mlflow_destination_marker()
        logger.info("Using existing MLflow destination marker: %s", marker_path)
        return marker_path

    destination = precreate_mlflow_run_if_configured()
    if destination is None:
        return None
    return write_mlflow_destination_marker(destination)


def precreate_mlflow_run(
    *,
    connection: dict[str, Any],
    experiment: str | None = None,
    workspace: str | None = None,
) -> MlflowDestination:
    """Pre-create an MLflow run so the export step can resume it.

    The run is created and immediately ended (status FINISHED).  The export step
    will resume it via ``mlflow.start_run(run_id=...)`` to upload artifacts.

    The caller is responsible for persisting the returned destination using
    :func:`write_mlflow_destination_marker`.

    Returns an :class:`MlflowDestination` with ``run_id`` and ``experiment_id``.
    """
    import mlflow

    from projects.caliper.public.mlflow import mlflow_tracking_context

    with mlflow_tracking_context(connection, workspace=workspace):
        if experiment:
            mlflow.set_experiment(experiment)

        run_name = os.environ.get("FJOB_NAME")
        with mlflow.start_run(run_name=run_name):
            active = mlflow.active_run()
            run_id = active.info.run_id
            experiment_id = str(active.info.experiment_id)

    meta = MlflowDestination(
        run_id=run_id,
        experiment_id=experiment_id,
        workspace=workspace or "",
    )

    logger.info("Pre-created MLflow run %s (experiment=%s)", run_id, experiment_id)

    return meta


@requires(
    vault_name="caliper.export.backend.mlflow.secrets.vault.name",
    vault_key="caliper.export.backend.mlflow.secrets.vault.mlflow_secret",
    workspace="caliper.export.backend.mlflow.config.workspace",
)
def build_mlflow_run_url_from_config(_cfg) -> str:
    """Config-aware wrapper around :func:`build_mlflow_run_url`.

    Resolves vault secrets and workspace from project config via ``@requires``.
    Returns an empty string if MLflow is not configured or URL cannot be built.
    """
    vault_name = _cfg.vault_name
    vault_key = _cfg.vault_key
    if not vault_name or not vault_key:
        logger.warning("Cannot build MLflow URL: vault not configured")
        return ""

    try:
        connection = load_mlflow_connection(vault_name, vault_key)
    except FileNotFoundError:
        logger.warning("Cannot build MLflow URL: secrets file not found")
        return ""

    return build_mlflow_run_url(connection=connection, workspace=_cfg.workspace or None)


def build_mlflow_run_url(
    *,
    connection: dict[str, Any],
    workspace: str | None = None,
) -> str:
    """Construct the MLflow run URL from the selected connection and marker."""
    from urllib.parse import quote

    from projects.caliper.public.mlflow import assert_tracking_uri_has_no_userinfo

    try:
        destination = read_mlflow_destination_marker()
    except RuntimeError as error:
        logger.warning("Cannot read MLflow destination: %s", error)
        return ""

    if not destination:
        logger.warning("Cannot build MLflow URL: MLflow destination marker not found")
        return ""

    run_id = destination.run_id
    experiment_id = destination.experiment_id
    if not experiment_id:
        logger.warning(
            "Cannot build MLflow URL: experiment_id missing from MLflow destination marker"
        )
        return ""

    tracking_uri = connection.get("tracking_uri", "").rstrip("/")
    if not tracking_uri.startswith(("http://", "https://")):
        logger.warning("Cannot build MLflow URL: tracking_uri has unsupported scheme")
        return ""
    assert_tracking_uri_has_no_userinfo(tracking_uri)

    qs = f"?workspace={quote(workspace, safe='')}" if workspace else ""
    return f"{tracking_uri}#/experiments/{experiment_id}/runs/{run_id}/artifacts{qs}"


METRICS_FILE = "metrics.json"
PARAMETERS_FILE = "parameters.json"
TEST_LABELS_MARKER = "__test_labels__.yaml"


def _discover_run_dirs(from_path: Path) -> list[Path]:
    """Auto-detect test run directories via ``__test_labels__.yaml`` markers."""
    run_dirs: list[Path] = []
    for marker in sorted(from_path.rglob(TEST_LABELS_MARKER)):
        if marker.is_file():
            run_dirs.append(marker.parent)

    if run_dirs:
        logger.info(
            "Auto-detected %d test run director%s via %s",
            len(run_dirs),
            "y" if len(run_dirs) == 1 else "ies",
            TEST_LABELS_MARKER,
        )
    return run_dirs


def _run_multi_run_export(
    *,
    export_cfg: CaliperOrchestrationExportConfig,
    from_path: Path,
    status_yaml: Path,
    connection: dict[str, Any],
    mlflow_config_data: dict[str, Any] | None,
    run_dirs: list[Path],
    mlflow_run_id: str | None = None,
    resolved_parent_name: str | None = None,
    child_run_names: dict[Path, str] | None = None,
    disable_censoring: bool = False,
    disable_file_export: bool = False,
    trace_export: Any = None,
) -> None:
    """Export as parent + nested child MLflow runs.

    Raises:
        ExportFailedException: If the export fails
    """
    import sys
    import traceback

    import click

    from projects.caliper.engine.file_export import mlflow_backend
    from projects.caliper.engine.file_export.artifacts_export_run import (
        merge_mlflow_files_with_cli,
        write_artifacts_status_yaml,
    )
    from projects.caliper.engine.model import FileExportBackendResult
    from projects.caliper.public.mlflow import project_secrets_fields

    logger.info("Multi-run export: %d test run(s) detected", len(run_dirs))

    # Apply censoring for multi-run export if enabled
    censoring_occurred = orchestration_apply_censoring(from_path, export_cfg, disable_censoring)

    # Collect artifact paths after censoring (files may have been modified in-place)
    all_artifact_paths = [p for p in from_path.rglob("*") if p.is_file()]

    merged_ml = merge_mlflow_files_with_cli(
        None,
        secrets_data=connection,
        config_data=mlflow_config_data,
        cli_tracking_uri=None,
        cli_experiment=export_cfg.mlflow_experiment,
        cli_run_id=None,
        cli_run_name=export_cfg.mlflow_run_name,
    )

    secret_part = project_secrets_fields(merged_ml)
    mlflow_connection = secret_part if secret_part else None

    tracking_uri = merged_ml.get("tracking_uri")
    experiment = merged_ml.get("experiment")
    run_name = resolved_parent_name or merged_ml.get("run_name")
    workspace = merged_ml.get("workspace")
    if not workspace:
        raise ValueError("The export workspace must be specified")

    meta = project_metadata_fields(merged_ml)
    run_metadata = meta if meta else None

    insecure_tls = bool(mlflow_connection and mlflow_connection.get("insecure_tls"))

    if export_cfg.verbose:
        click.echo("caliper multi-run export (verbose)", err=True)
        click.echo(f"  Source: {from_path}", err=True)
        click.echo(f"  Total artifact files: {len(all_artifact_paths)}", err=True)
        click.echo(f"  Run directories: {len(run_dirs)}", err=True)
        click.echo(f"  Workspace: {workspace}", err=True)
        for rd in run_dirs:
            click.echo(f"    - {rd.name}", err=True)
        click.echo("", err=True)

    try:
        if disable_file_export:
            # Create mock results for notifications
            detail = ""
            ml_meta = {
                "run_id": "mock-multi-run-disabled-export",
                "experiment_url": "http://DRY_RUN_MLFLOW_FAKE_URL/#/experiments/disabled",
                "run_url": "http://DRY_RUN_MLFLOW_FAKE_URL/#/experiments/disabled/runs/mock-multi-run-disabled-export",
                "tracking_uri": "http://DRY_RUN_MLFLOW_FAKE_URL",
            }
            trace_failures = []
            if isinstance(ml_meta, dict) and isinstance(ml_meta.get("trace_export"), dict):
                trace_failures = ml_meta["trace_export"].get("failures", []) or []
            # Native trace ingestion is a separate outcome; a failure makes the
            # backend fail even though ordinary artifacts uploaded.
            status = "failure" if trace_failures else "success"
            detail_out = detail
            if trace_failures:
                detail_out = (
                    f"{detail} (native trace export failed for {len(trace_failures)} bundle(s))"
                )
            results = [
                FileExportBackendResult(
                    backend="mlflow",
                    status=status,
                    detail=detail_out,
                    metadata=ml_meta,
                )
            ]
        else:
            detail, ml_meta = mlflow_backend.log_multi_run_artifacts(
                all_artifact_paths=all_artifact_paths,
                artifact_root=from_path,
                run_dirs=run_dirs,
                metrics_file=METRICS_FILE,
                parameters_file=PARAMETERS_FILE,
                tracking_uri=tracking_uri,
                experiment=experiment,
                run_id=mlflow_run_id,
                parent_run_name=run_name,
                insecure_tls=insecure_tls,
                connection=mlflow_connection,
                verbose=export_cfg.verbose,
                upload_workers=export_cfg.upload_workers,
                run_metadata=run_metadata,
                workspace=workspace,
                child_run_names=child_run_names or None,
                trace_export=trace_export,
            )
            trace_failures = []
            if isinstance(ml_meta, dict) and isinstance(ml_meta.get("trace_export"), dict):
                trace_failures = ml_meta["trace_export"].get("failures", []) or []
            # Native trace ingestion is a separate outcome; a failure makes the
            # backend fail even though ordinary artifacts uploaded.
            status = "failure" if trace_failures else "success"
            detail_out = detail
            if trace_failures:
                detail_out = (
                    f"{detail} (native trace export failed for {len(trace_failures)} bundle(s))"
                )
            results = [
                FileExportBackendResult(
                    backend="mlflow",
                    status=status,
                    detail=detail_out,
                    metadata=ml_meta,
                )
            ]
    except Exception as e:
        traceback.print_exception(e, file=sys.stderr)
        click.echo(f"multi-run export failed: {e}", err=True)
        results = [FileExportBackendResult(backend="mlflow", status="failure", detail=str(e))]

    if not disable_file_export:
        for r in results:
            click.echo(f"{r.backend}: {r.status} {r.detail}")

    if status_yaml is not None:
        try:
            write_artifacts_status_yaml(status_yaml, results)

            # Add censoring information to the status file
            with open(status_yaml) as f:
                status_data = yaml.safe_load(f)
            status_data["censoring_occurred"] = censoring_occurred
            with open(status_yaml, "w") as f:
                yaml.dump(status_data, f, indent=4)

            if not disable_file_export:
                click.echo(f"Wrote status YAML to {status_yaml}")
        except OSError as e:
            click.echo(f"Failed to write status YAML ({status_yaml}): {e}", err=True)
            raise ExportFailedException(f"Failed to write status YAML: {e}") from None

    if any(r.status == "failure" for r in results):
        raise ExportFailedException("MLflow backend export failed")
