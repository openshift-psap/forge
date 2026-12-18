from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.mlflow.toolbox.capture_test_logs import main as capture
from projects.mlflow.toolbox.infra import APPLICATIONS, OWNER


@pytest.mark.parametrize("mode", ["rhoai", "standalone"])
@pytest.mark.parametrize("auto", [True, False])
def test_collect_logs(mode, auto, tmp_path, monkeypatch):
    ns = APPLICATIONS[mode]

    def get(kind, **kwargs):
        if kind == "namespace":
            return {"metadata": {"labels": {OWNER: mode}}}
        if "collector" in kwargs["selector"]:
            return {
                "items": [
                    {
                        "metadata": {"name": "collector-1"},
                        "spec": {"containers": [{"name": "collector"}]},
                    }
                ]
            }
        if kwargs["selector"] != "app=mlflow":
            return {"items": []}
        assert kwargs["namespace"] == ns
        return {
            "items": [
                {
                    "metadata": {"name": "mlflow-1"},
                    "spec": {"containers": [{"name": "mlflow"}, {"name": "oauth-proxy"}]},
                    "status": {"containerStatuses": [{"name": "mlflow", "restartCount": 1}]},
                }
            ]
        }

    oc = Mock(
        return_value=SimpleNamespace(
            returncode=0, stdout="mlflow ready\nother app\nmlflow password=test-value\n"
        )
    )
    monkeypatch.setattr(capture, "oc", oc)
    monkeypatch.setattr(capture, "oc_get_json", get)
    args = SimpleNamespace(
        namespace="bench",
        mode="auto" if auto else mode,
        since_time="2026-12-16T10:00:00+02:00",
        artifact_dir=tmp_path,
    )
    ctx = SimpleNamespace()
    capture.prepare_capture(args, ctx)
    capture.capture_workloads(args, ctx)
    capture.capture_diagnostics(args, ctx)
    capture.capture_gateway_logs(args, ctx)
    logs = tmp_path / "pod_logs" / ns
    assert {f.name for f in logs.iterdir()} == {
        "mlflow-1_mlflow.log",
        "mlflow-1_oauth-proxy.log",
        "mlflow-1_mlflow_previous.log",
    }
    assert (tmp_path / "kubernetes_diagnostics" / "bench" / "seaweedfs-pvc.txt").exists()
    assert (tmp_path / "pod_logs" / "bench" / "collector-1_collector.log").exists()
    assert (tmp_path / "kubernetes_diagnostics" / "bench" / "collector-deployment.txt").exists()
    for cmd in oc.call_args_list:
        assert cmd.args[0] in ("logs", "get", "describe")
        if cmd.args[0] == "logs":
            assert "--since-time=2026-12-16T08:00:00Z" in cmd.args
    gateway = list((tmp_path / "gateway_logs").glob("*.log"))
    assert len(gateway) == (2 if mode == "rhoai" else 0)
    assert all("other app" not in f.read_text() for f in gateway)
    assert all("test-value" not in f.read_text() for f in tmp_path.rglob("*") if f.is_file())


def test_missing_log_keeps_diagnostic_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(capture, "oc", Mock(return_value=SimpleNamespace(returncode=1)))
    path = tmp_path / "missing.log"
    capture._save(path, "logs", "missing")
    assert "Unavailable" in path.read_text()
