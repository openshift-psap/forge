"""Reusable MLflow nightly verifier.

Connects to the MLflow tracking server, queries runs in the project's
experiment, and extracts the version from the latest run name. If that name
does not match the configured pattern, the verifier treats history as empty.

Projects reuse this by subclassing in their nightly_resolvers/ package
and setting NAME = "mlflow".  The version extraction pattern is read from
``nightly.mlflow_verifier.version_pattern`` (regex with one capture group).

All MLflow connection settings come from the caliper export config that
every FORGE project already has.
"""

from __future__ import annotations

import logging
import re
import time

from projects.caliper.orchestration.mlflow_credentials import load_mlflow_connection
from projects.caliper.public.mlflow import mlflow_tracking_context
from projects.core.library.config import requires
from projects.core.nightly.base_verifier import NightlyVerifier

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 15


class CaliperMLflowVerifier(NightlyVerifier):
    """Check MLflow experiment runs for the last tested version.

    Config requirements (via @requires on __init__):
        nightly.mlflow_verifier.experiment             (experiment to query for previous runs)
        caliper.export.backend.mlflow.config.workspace
        caliper.export.backend.mlflow.secrets.vault   (dict with 'name' and 'mlflow_secret')
        nightly.mlflow_verifier.version_pattern        (regex with one capture group)
    """

    @requires(
        experiment="nightly.mlflow_verifier.experiment",
        workspace="caliper.export.backend.mlflow.config.workspace",
        vault_cfg="caliper.export.backend.mlflow.secrets.vault",
        version_pattern="nightly.mlflow_verifier.version_pattern",
    )
    def __init__(self, _cfg):
        self.experiment = _cfg.experiment
        self.workspace = _cfg.workspace
        self.secret_name = _cfg.vault_cfg["name"]
        self.secret_file = _cfg.vault_cfg["mlflow_secret"]
        self._version_re = re.compile(_cfg.version_pattern)

    def get_last_tested_version(self) -> str | None:
        connection = self._load_connection()

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                with mlflow_tracking_context(connection, workspace=self.workspace):
                    return self._query_latest_run()
            except Exception as exc:
                if attempt < MAX_ATTEMPTS:
                    logger.warning(
                        "MLflow attempt %d/%d failed (%s). Retrying in %ds...",
                        attempt,
                        MAX_ATTEMPTS,
                        type(exc).__name__,
                        RETRY_DELAY_SECONDS,
                    )
                    time.sleep(RETRY_DELAY_SECONDS)
        raise RuntimeError(
            f"MLflow verifier failed after {MAX_ATTEMPTS} attempts; error details were redacted"
        ) from None

    def _load_connection(self) -> dict:
        return load_mlflow_connection(self.secret_name, self.secret_file)

    def _query_latest_run(self) -> str | None:
        import mlflow

        client = mlflow.tracking.MlflowClient()

        experiment = client.get_experiment_by_name(self.experiment)
        if experiment is None:
            raise ValueError(
                f"MLflow experiment '{self.experiment}' not found. "
                "Create the experiment first or check the configuration."
            )

        runs = client.search_runs(
            experiment_ids=[experiment.experiment_id],
            order_by=["start_time DESC"],
            max_results=1,
        )

        if not runs:
            logger.info("No runs found in MLflow experiment '%s'.", self.experiment)
            return None

        run_name = runs[0].info.run_name or ""
        version = self._extract_version(run_name)
        if version is None:
            logger.info(
                "Latest MLflow run '%s' does not match the configured version pattern; "
                "treating history as empty.",
                run_name,
            )
            return None

        logger.info("Latest MLflow run: %s", run_name)
        return version

    def _extract_version(self, run_name: str) -> str | None:
        match = self._version_re.search(run_name)
        return match.group(1) if match else None
