"""Shared helpers for the MLflow stack toolboxes."""

import base64
import json
from pathlib import Path
from secrets import token_hex

import yaml

from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.mlflow.toolbox.infra import OWNER, owned

IMAGES = yaml.safe_load(Path(__file__).with_name("images.yaml").read_text())


def manifest_dir(artifact_dir) -> Path:
    """Create and return the directory for rendered manifests."""
    path = Path(artifact_dir) / "src"
    path.mkdir(parents=True, exist_ok=True)
    return path


def credentials(namespace, name, owner, data, claim=None):
    existing = owned("secret", name, owner, namespace)
    if existing:
        return {key: base64.b64decode(existing["data"][key]).decode() for key in data}
    if claim and oc_get_json("pvc", name=claim, namespace=namespace, ignore_not_found=True):
        raise RuntimeError(f"Missing credentials for existing volume {claim}")
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace, "labels": {OWNER: owner}},
        "stringData": data,
    }
    oc("create", "-f", "-", input_text=json.dumps(secret), handled_secretly=True)
    return data


def ensure_credentials(namespace, applications):
    """Reuse credentials on retries and keep secret payloads out of artifacts."""
    pg = credentials(
        namespace,
        "postgresql",
        namespace,
        {
            "POSTGRESQL_USER": "mlflow",
            "POSTGRESQL_DATABASE": "mlflow",
            "POSTGRESQL_PASSWORD": token_hex(32),
        },
        claim="postgresql",
    )
    s3 = credentials(
        namespace,
        "forge-mlflow-s3",
        namespace,
        {
            "AWS_ACCESS_KEY_ID": token_hex(16),
            "AWS_SECRET_ACCESS_KEY": token_hex(32),
            "MLFLOW_S3_ENDPOINT_URL": f"http://seaweedfs.{namespace}.svc:9000",
        },
        claim="seaweedfs",
    )
    uri = (
        f"postgresql://mlflow:{pg['POSTGRESQL_PASSWORD']}@"
        f"postgresql.{namespace}.svc:5432/mlflow?sslmode=disable"
    )
    for name, data in (("forge-mlflow-db", {"backend-store-uri": uri}), ("forge-mlflow-s3", s3)):
        if credentials(applications, name, namespace, data) != data:
            raise RuntimeError(f"Existing {name} does not match storage credentials")
    return "Database and artifact credentials are ready"
