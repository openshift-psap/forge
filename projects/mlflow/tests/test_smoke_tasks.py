from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.smoke_test import main as smoke


def test_smoke_client_security_and_commands(monkeypatch):
    ctx = SimpleNamespace(
        image="mlflow:test",
        ref="",
        workspace="test",
        tracking_uri="https://mlflow.test",
        backend=backend_for_mode("standalone", "bench"),
    )
    oc = Mock(
        side_effect=[
            SimpleNamespace(stdout=s)
            for s in (
                "created",
                "1\n",
                '["tr-1", "span-1"]\n',
                "",
                "",
                "",
            )
        ]
    )
    monkeypatch.setattr(smoke, "oc", oc)
    smoke.create_client(None, ctx)
    pod = yaml.safe_load(oc.call_args.kwargs["input_text"])["spec"]
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    container = pod["containers"][0]
    assert container["image"] == ctx.image
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }
    smoke.create_experiment(None, ctx)
    smoke.upload_trace(None, ctx)
    smoke.read_trace(None, ctx)
    smoke.delete_trace(None, ctx)
    smoke.delete_experiment(None, ctx)

    steps = oc.call_args_list[1:]
    assert [c.args[8] for c in steps] == [
        "create_experiment",
        "upload_trace",
        "read_trace",
        "delete_trace",
        "delete_experiment",
    ]
    assert steps[2].args[-3:] == ("1", "tr-1", "span-1")
    assert steps[3].args[-2:] == ("1", "tr-1")
    for cmd in steps:
        assert cmd.args[:8] == ("exec", "-i", "-n", "smoke", "smoke", "--", "python", "-")
        assert "import mlflow" in cmd.kwargs["input_text"]
        assert not any("import mlflow" in arg for arg in cmd.args)


def test_cleanup_only_uses_created_ids(monkeypatch):
    client = Mock()
    monkeypatch.setattr(smoke, "_client", client)
    ctx = SimpleNamespace(experiment="1")
    smoke.delete_trace(None, ctx)
    smoke.delete_experiment(None, ctx)
    client.assert_called_once_with(ctx, "delete_experiment", "1")


def test_upstream_smoke_client_waits_for_mlflow_sdk(monkeypatch):
    ctx = SimpleNamespace(
        image="python:3.12-slim",
        ref="a" * 40,
        workspace="",
        backend=backend_for_mode("upstream", "bench"),
    )
    oc = Mock()
    monkeypatch.setattr(smoke, "oc", oc)

    smoke.create_client(None, ctx)

    pod = yaml.safe_load(oc.call_args.kwargs["input_text"])
    container = pod["spec"]["containers"][0]
    assert container["readinessProbe"] == {
        "exec": {"command": ["python", "-c", "import mlflow"]},
        "periodSeconds": 5,
        "timeoutSeconds": 3,
    }
