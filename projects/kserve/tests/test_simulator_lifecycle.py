"""Protect the original replacement contract and create-only conflict handling."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.kserve.toolbox.deploy_k8s_vllm_sim import main, retain


def test_default_still_replaces_and_preserves_simulator_options(monkeypatch, tmp_path):
    oc = Mock(return_value=SimpleNamespace(stdout="deployment-uid"))
    apply = Mock()
    monkeypatch.setattr(main, "oc", oc)
    monkeypatch.setattr(main, "oc_apply", apply)

    def execute(values):
        args = SimpleNamespace(**values, artifact_dir=tmp_path)
        ctx = SimpleNamespace()
        main.delete_existing.__wrapped__(args, ctx)
        main.create_deployment.__wrapped__(args, ctx)
        main.create_service.__wrapped__(args, ctx)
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
    deployment, service = [call.args[1] for call in apply.call_args_list]
    flags = deployment["spec"]["template"]["spec"]["containers"][0]["args"]
    assert flags[flags.index("--served-model-name") + 1 :][:2] == ["first", "second"]
    assert {"--max-num-seqs=10240", "--time-to-first-token=1000ms"}.issubset(flags)
    assert service["metadata"]["ownerReferences"][0]["uid"] == "deployment-uid"


@pytest.mark.parametrize("foreign", [True, False])
def test_concurrent_create_checks_winner_without_overwriting(monkeypatch, foreign):
    desired = {
        "kind": "Deployment",
        "metadata": {"name": "sim", "namespace": "lab", "labels": {}},
        "spec": {"replicas": 1},
    }
    winner = json.loads(json.dumps(desired))
    winner["metadata"].update(uid="winner", labels={"owner": "benchmark"})
    winner["spec"]["replicas"] = 2 if foreign else 1
    monkeypatch.setattr(retain, "oc_get_json", Mock(side_effect=[None, winner]))
    create = Mock(return_value=SimpleNamespace(returncode=1, stderr="Error (AlreadyExists)"))
    monkeypatch.setattr(retain, "oc", create)
    if foreign:
        with pytest.raises(ValueError, match="differs"):
            retain.create_or_verify(desired, {"owner": "benchmark"})
    else:
        assert retain.create_or_verify(desired, {"owner": "benchmark"}) == "winner"
    assert [call.args[0] for call in create.call_args_list] == ["create"]
