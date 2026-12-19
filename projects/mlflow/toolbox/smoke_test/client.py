"""Execute one SDK operation inside the smoke client pod."""

import json
import sys
from pathlib import Path
from uuid import uuid4

import mlflow
from mlflow.environment_variables import (
    MLFLOW_ENABLE_ASYNC_TRACE_LOGGING,
    MLFLOW_TRACKING_SERVER_CERT_PATH,
    MLFLOW_TRACKING_TOKEN,
)


def run(action, uri, auth_enabled, workspace, experiment=None, trace_id=None, span_id=None):
    if auth_enabled == "true":
        account = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        MLFLOW_TRACKING_SERVER_CERT_PATH.set(str(account / "service-ca.crt"))
        MLFLOW_TRACKING_TOKEN.set((account / "token").read_text().strip())
    MLFLOW_ENABLE_ASYNC_TRACE_LOGGING.set(False)
    mlflow.set_tracking_uri(uri)
    if workspace:
        mlflow.set_workspace(workspace)
    client = mlflow.MlflowClient()

    if action == "create_experiment":
        print(client.create_experiment(f"smoke-{uuid4().hex}"))
    elif action == "upload_trace":
        mlflow.set_experiment(experiment_id=experiment)
        with mlflow.start_span(name="smoke") as span:
            pass
        print(json.dumps([span.trace_id, span.span_id]))
    elif action == "read_trace":
        trace = client.get_trace(trace_id, display=False)
        if trace.info.trace_id != trace_id or trace.info.experiment_id != experiment:
            raise RuntimeError("Trace or experiment ID mismatch")
        if [s.span_id for s in trace.data.spans] != [span_id]:
            raise RuntimeError("Expected exactly the uploaded smoke span")
    elif action == "delete_trace":
        client.delete_traces(experiment, trace_ids=[trace_id])
    elif action == "delete_experiment":
        client.delete_experiment(experiment)
    else:
        raise ValueError(f"Unknown smoke action: {action}")


if __name__ == "__main__":
    run(*sys.argv[1:])
