"""Reusable MLflow nightly verifier.

Connects to the MLflow tracking server, queries the latest run in the
project's experiment, and reads the tested version from a configured MLflow
parameter. If the latest run does not contain that parameter, the verifier
treats history as empty.

Projects select it through the `nightly.sources.<name>.verifier.class` config;
the experiment and version parameter are read from the selected verifier's
nightly configuration.

All MLflow connection settings come from the caliper export config that
every FORGE project already has.
"""

from __future__ import annotations

import logging
import time

from projects.caliper.orchestration.mlflow_credentials import load_mlflow_connection
from projects.caliper.public.mlflow import mlflow_tracking_context
from projects.core.library.config import requires
from projects.core.nightly.base_verifier import NightlyVerifier

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 15


def _quote_mlflow_literal(value: str) -> str:
    """Quote a string value for MLflow's search_runs filter grammar without escaping."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    raise ValueError("MLflow required_params values cannot contain both single and double quotes")


class CaliperMLflowVerifier(NightlyVerifier):
    """Check MLflow experiment runs for the last tested version.

    Config requirements (via @requires on __init__):
        verifier_config.experiment                     (experiment to query for previous runs)
        caliper.export.backend.mlflow.config.workspace
        caliper.export.backend.mlflow.secrets.vault   (dict with 'name' and 'mlflow_secret')
        verifier_config.version_parameter              (MLflow parameter key for the version)
    """

    @requires(
        workspace="caliper.export.backend.mlflow.config.workspace",
        vault_cfg="caliper.export.backend.mlflow.secrets.vault",
    )
    def __init__(self, verifier_config: dict, _cfg):
        super().__init__(verifier_config)
        self.experiment = verifier_config["experiment"]
        self.workspace = _cfg.workspace
        self.secret_name = _cfg.vault_cfg["name"]
        self.secret_file = _cfg.vault_cfg["mlflow_secret"]
        self.version_parameter = verifier_config["version_parameter"]
        if not isinstance(self.version_parameter, str) or not self.version_parameter.strip():
            raise ValueError("The selected verifier's version_parameter must be a non-empty string")
        self.strip_prefix = verifier_config.get("strip_prefix", "")
        if not isinstance(self.strip_prefix, str):
            raise ValueError("The selected verifier's strip_prefix must be a string")
        self.missing_experiment_is_empty = verifier_config.get("missing_experiment_is_empty", False)
        if not isinstance(self.missing_experiment_is_empty, bool):
            raise ValueError("The selected verifier's missing_experiment_is_empty must be boolean")
        required_params = verifier_config.get("required_params") or {}
        if not isinstance(required_params, dict) or not all(
            isinstance(k, str) and k.strip() and "`" not in k and isinstance(v, str)
            for k, v in required_params.items()
        ):
            raise ValueError(
                "The selected verifier's required_params must be a mapping of string keys to string values"
            )
        for value in required_params.values():
            _quote_mlflow_literal(value)
        self.required_params = dict(required_params)

    def get_last_tested_version(self) -> str | None:
        connection = self._load_connection()
        last_exc: Exception | None = None

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                with mlflow_tracking_context(connection, workspace=self.workspace):
                    return self._query_latest_run()
            except Exception as exc:
                last_exc = exc
                if attempt < MAX_ATTEMPTS:
                    logger.warning(
                        "MLflow attempt %d/%d failed (%s). Retrying in %ds...",
                        attempt,
                        MAX_ATTEMPTS,
                        type(exc).__name__,
                        RETRY_DELAY_SECONDS,
                    )
                    time.sleep(RETRY_DELAY_SECONDS)
        # Suppress the raw MLflow exception (it may embed connection details from
        # the vault-provided tracking settings) — callers log this failure with
        # logger.exception, which would print the chained traceback. Only the
        # exception class travels to the final error.
        raise RuntimeError(
            f"MLflow verifier failed after {MAX_ATTEMPTS} attempts"
            f" (last error: {type(last_exc).__name__})"
        ) from None

    def _load_connection(self) -> dict:
        return load_mlflow_connection(self.secret_name, self.secret_file)

    def get_job_run_metadata(self, job_name: str) -> dict[str, str] | None:
        """Find the MLflow parent run and experiment for a completed Fournos job."""
        from urllib.parse import quote

        import mlflow

        from projects.caliper.public.mlflow import assert_tracking_uri_has_no_userinfo

        connection = self._load_connection()
        with mlflow_tracking_context(connection, workspace=self.workspace):
            client = mlflow.tracking.MlflowClient()
            experiment = client.get_experiment_by_name(self.experiment)
            if experiment is None:
                logger.warning(
                    "Cannot find MLflow run for Fournos job %s: experiment is missing",
                    job_name,
                )
                return None

            escaped_job_name = job_name.replace("\\", "\\\\").replace("'", "\\'")
            runs = client.search_runs(
                experiment_ids=[experiment.experiment_id],
                filter_string=f"tags.fjob.name = '{escaped_job_name}'",
                order_by=["start_time ASC"],
                max_results=1000,
            )

        parent_runs = [run for run in runs if not run.data.tags.get("mlflow.parentRunId")]
        run = next((run for run in parent_runs if run.info.run_name == job_name), None)
        if run is None and parent_runs:
            run = parent_runs[0]
        if run is None:
            logger.warning("No MLflow parent run found for Fournos job %s", job_name)
            return None

        tracking_uri = connection.get("tracking_uri", "").rstrip("/")
        if not tracking_uri.startswith(("http://", "https://")):
            logger.warning("Cannot build MLflow URL for Fournos job %s", job_name)
            return None
        assert_tracking_uri_has_no_userinfo(tracking_uri)

        workspace_query = f"?workspace={quote(self.workspace, safe='')}" if self.workspace else ""
        return {
            "run_url": (
                f"{tracking_uri}#/experiments/{run.info.experiment_id}/runs/"
                f"{run.info.run_id}/artifacts{workspace_query}"
            ),
            "test_experiment": experiment.name,
        }

    def _query_latest_run(self) -> str | None:
        import mlflow

        client = mlflow.tracking.MlflowClient()

        experiment = client.get_experiment_by_name(self.experiment)
        if experiment is None:
            if self.missing_experiment_is_empty:
                logger.info(
                    "MLflow experiment '%s' does not exist yet; treating history as empty.",
                    self.experiment,
                )
                return None
            raise ValueError(
                f"MLflow experiment '{self.experiment}' not found. "
                "Create the experiment first or check the configuration."
            )

        search_kwargs: dict = {
            "experiment_ids": [experiment.experiment_id],
            "order_by": ["start_time DESC"],
            "max_results": 1,
        }
        required_params = getattr(self, "required_params", None) or {}
        if required_params:
            clauses = [
                f"params.`{key}` = {_quote_mlflow_literal(value)}"
                for key, value in required_params.items()
            ]
            search_kwargs["filter_string"] = " and ".join(clauses)

        runs = client.search_runs(**search_kwargs)

        if not runs:
            logger.info("No runs found in MLflow experiment '%s'.", self.experiment)
            return None

        run = runs[0]
        run_name = run.info.run_name or ""
        version = run.data.params.get(self.version_parameter)
        if not version:
            logger.info(
                "Latest MLflow run '%s' does not contain version parameter '%s'; "
                "treating history as empty.",
                run_name,
                self.version_parameter,
            )
            return None

        if self.strip_prefix and version.startswith(self.strip_prefix):
            version = version[len(self.strip_prefix) :]

        logger.info(
            "Latest MLflow run: %s; version from parameter '%s': %s",
            run_name,
            self.version_parameter,
            version,
        )
        return version
