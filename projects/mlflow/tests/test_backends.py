from types import SimpleNamespace
from unittest.mock import Mock

from projects.mlflow.toolbox import backends


def test_upstream_backend_owns_source_specific_capabilities(tmp_path, monkeypatch):
    apply = Mock()
    monkeypatch.setattr(backends, "oc_apply", apply)
    backend = backends.backend_for_mode(
        "upstream",
        "bench",
        upstream_ref="master",
        upstream_image="python:3.12-slim",
    )

    assert backend.applications_namespace == "bench"
    assert backend.tracking_uri == "http://mlflow.bench.svc:5000"
    assert backend.trace_endpoint == "http://mlflow.bench.svc:5000/v1/traces"
    assert not backend.operator_managed and not backend.auth_enabled
    assert not backend.workspace_header and not backend.metrics_tls
    assert backend.grant_workspace_access("bench", tmp_path).startswith(
        "The backend does not require"
    )
    assert backend.prepare_platform(object()) == 0
    assert backend.cleanup_platform({}) == 0
    assert backend.smoke_server(
        SimpleNamespace(upstream_image="python:3.12-slim", upstream_ref="master")
    ) == ("python:3.12-slim", "master")
    apply.assert_not_called()


def test_operator_backend_owns_security_and_operator_image():
    deployment = {
        "spec": {
            "template": {"spec": {"containers": [{"name": "mlflow", "image": "mlflow:operator"}]}}
        }
    }
    backend = backends.backend_for_mode(
        "standalone", "bench", applications_namespace="opendatahub", deployment=deployment
    )

    assert backend.applications_namespace == "opendatahub"
    assert backend.tracking_uri == "https://mlflow.opendatahub.svc:8443/mlflow"
    assert backend.trace_endpoint == "https://mlflow.opendatahub.svc:8443/mlflow/v1/traces"
    assert backend.operator_managed and backend.auth_enabled
    assert backend.workspace_header and backend.metrics_tls
    assert backend.smoke_server(SimpleNamespace()) == ("mlflow:operator", "")
