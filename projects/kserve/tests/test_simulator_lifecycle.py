"""Protect the original replacement contract and create-only conflict handling."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.kserve.toolbox.deploy_k8s_vllm_sim import main, retain


def test_default_still_replaces_and_preserves_simulator_options(monkeypatch, tmp_path):
    oc = Mock(return_value=SimpleNamespace(stdout="1"))
    monkeypatch.setattr(main, "oc", oc)

    def execute(values):
        args = SimpleNamespace(**values, artifact_dir=tmp_path)
        ctx = SimpleNamespace()
        main.delete_existing.__wrapped__(args, ctx)
        main.create_deployment.__wrapped__(args, ctx)
        main.create_service.__wrapped__(args, ctx)
        assert (
            main.wait_deployment_ready.original_func(args, ctx)
            == "Deployment sim-llm ready with 1 replicas"
        )
        return ctx

    monkeypatch.setattr(main, "execute_tasks", execute)
    endpoint = main.run(
        namespace="one-turn",
        served_model_names=["first", "second"],
        time_to_first_token="1000ms",
        max_num_seqs=10240,
    )
    assert endpoint == "http://sim-llm.one-turn.svc:8000"
    assert [call.args[:3] for call in oc.call_args_list[:2]] == [
        ("delete", "deployment", "sim-llm"),
        ("delete", "service", "sim-llm"),
    ]
    assert oc.call_args.args[-1] == "jsonpath={.status.availableReplicas}"
    paths = [Path(call.args[2]) for call in oc.call_args_list if call.args[:2] == ("apply", "-f")]
    assert paths == [tmp_path / "src/deployment.yaml", tmp_path / "src/service.yaml"]
    deployment, service = [yaml.safe_load(path.read_text()) for path in paths]
    flags = deployment["spec"]["template"]["spec"]["containers"][0]["args"]
    assert flags[flags.index("--served-model-name") + 1 :][:2] == ["first", "second"]
    assert {"--max-num-seqs=10240", "--time-to-first-token=1000ms"}.issubset(flags)
    assert service["metadata"]["ownerReferences"][0]["uid"] == "1"


@pytest.mark.parametrize("foreign", [True, False])
def test_concurrent_create_checks_winner_without_overwriting(monkeypatch, tmp_path, foreign):
    desired = {
        "kind": "Deployment",
        "metadata": {"name": "sim", "namespace": "lab", "labels": {}},
        "spec": {"replicas": 1},
    }
    desired["metadata"]["labels"]["owner"] = "benchmark"
    path = tmp_path / "deployment.yaml"
    path.write_text(yaml.safe_dump(desired))
    winner = json.loads(json.dumps(desired))
    winner["metadata"]["uid"] = "winner"
    winner["spec"]["replicas"] = 2 if foreign else 1
    monkeypatch.setattr(retain, "oc_get_json", Mock(side_effect=[None, winner]))
    create = Mock(return_value=SimpleNamespace(returncode=1, stderr="Error (AlreadyExists)"))
    monkeypatch.setattr(retain, "oc", create)
    if foreign:
        with pytest.raises(ValueError, match="differs"):
            retain.create_or_verify(path)
    else:
        assert retain.create_or_verify(path) == "winner"
    assert [call.args[0] for call in create.call_args_list] == ["create"]


def test_caller_can_delegate_readiness_without_polling(monkeypatch):
    oc = Mock()
    monkeypatch.setattr(main, "oc", oc)
    assert main.wait_deployment_ready.original_func(SimpleNamespace(wait_for_ready=False), None)
    oc.assert_not_called()


@pytest.mark.parametrize(
    "field, value", [("name", "bad/name"), ("namespace", "bad\\nkey: x"), ("name", 42)]
)
def test_reject_invalid_names_before_replacement(monkeypatch, field, value):
    execute = Mock()
    monkeypatch.setattr(main, "execute_tasks", execute)
    with pytest.raises(ValueError, match=field):
        main.run(**{"namespace": "lab", field: value})
    execute.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("image", 'bad"image'),
        ("mode", "random\\nother"),
        ("time_to_first_token", "1s\nother"),
        ("inter_token_latency", '30ms"'),
    ],
)
def test_simple_values_are_checked_before_replacement(monkeypatch, field, value):
    execute = Mock()
    monkeypatch.setattr(main, "execute_tasks", execute)
    settings = dict(
        namespace="lab",
        name="sim",
        image="test/sim:v1",
        model_name="demo",
        inter_token_latency="30ms",
    )
    settings[field] = value
    with pytest.raises(ValueError, match=field):
        main.preview(**settings)
    with pytest.raises(ValueError, match=field):
        main.run(**settings)
    execute.assert_not_called()


def test_preview_preserves_string_names_and_quoted_flags():
    deploy, svc = main.preview(
        namespace="123",
        name="on",
        image="test/image:tag",
        model_name='a: "quoted" # model',
        served_model_names=['alias: "two" # model'],
        inter_token_latency="25ms",
    )
    for obj in (deploy, svc):
        assert obj["metadata"]["name"] == "on"
        assert obj["metadata"]["namespace"] == "123"
    assert svc["spec"]["selector"]["app"] == "on"
    assert "ownerReferences" not in svc["metadata"]
    container = deploy["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "test/image:tag"
    assert 'alias: "two" # model' in container["args"]
    assert '--model=a: "quoted" # model' in container["args"]


def test_custom_preview_and_retain_sources_match(tmp_path, monkeypatch):
    settings = dict(
        name="alt-sim",
        namespace="lab",
        model_name="my-model",
        image="example.org/sim:v1",
        inter_token_latency="20ms",
        port=8089,
        replicas=2,
        served_model_names=["first", "second"],
        max_num_seqs=64,
        max_model_len=4096,
        time_to_first_token="450ms",
        mode="echo",
    )
    preview = main.preview(**settings)

    def execute(values):
        args = SimpleNamespace(**values, artifact_dir=tmp_path)
        ctx = SimpleNamespace()
        main.create_deployment.__wrapped__(args, ctx)
        main.create_service.__wrapped__(args, ctx)
        assert ctx.deployment_path == tmp_path / "src/deployment.yaml"
        assert ctx.service_path == tmp_path / "src/service.yaml"
        return ctx

    submitted = []

    def create(*cmd, **kwargs):
        assert cmd[0] == "create"
        obj = json.loads(kwargs["input_text"])
        submitted.append(obj)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"metadata": {"uid": "live-uid"}}))

    monkeypatch.setattr(main, "execute_tasks", execute)
    monkeypatch.setattr(main, "oc", Mock(return_value=SimpleNamespace(stdout="live-uid")))
    monkeypatch.setattr(retain, "oc_get_json", Mock(return_value=None))
    monkeypatch.setattr(retain, "oc", create)
    assert (
        main.run(**settings, existing_policy="retain", resource_labels={"owner": "lab"})
        == "http://alt-sim.lab.svc:8089"
    )
    for obj, expected in zip(submitted, preview, strict=True):
        path = tmp_path / "src" / (obj["kind"].lower() + ".yaml")
        assert yaml.safe_load(path.read_text()) == obj
        assert obj["metadata"]["labels"].pop("owner") == "lab"
        if obj["kind"] == "Service":
            assert obj["metadata"].pop("ownerReferences")[0]["uid"] == "live-uid"
        assert obj == expected
