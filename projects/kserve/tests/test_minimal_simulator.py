"""Exercise minimal's actual orchestration with the simulator and a simulated API."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from projects.core.dsl import script_manager
from projects.core.dsl.utils import k8s
from projects.core.library import env
from projects.kserve.toolbox.deploy_k8s_vllm_sim import main
from projects.minimal.orchestration import test_phase as minimal


def test_minimal_hands_the_simulator_endpoint_to_both_clients(monkeypatch, tmp_path):
    runtime = yaml.safe_load((Path(minimal.__file__).parent / "config.d/runtime.yaml").read_text())
    monkeypatch.setattr("os.environ", {"ARTIFACT_DIR": str(tmp_path)})
    manager = script_manager.ScriptManager()
    monkeypatch.setattr(script_manager, "_script_manager", manager)
    for function in vars(main).values():
        if getattr(function, "is_dsl_task", False):
            info = dict(function._task_info)
            manager.register_task(info, info["id"].rsplit(":", 1)[0])

    monkeypatch.setattr(minimal, "get_namespace", lambda: runtime["namespace"])
    monkeypatch.setattr(minimal, "get_sim_config", lambda: runtime["sim"])
    monkeypatch.setattr(minimal, "get_model_name", lambda: runtime["model_name"])
    for func in (
        "prepare",
        "create_custom_test_metadata",
        "update_test_labels_with_timing",
        "update_test_labels_with_status",
        "run_smoke_request_test",
        "run_guidellm_benchmark",
    ):
        monkeypatch.setattr(minimal, func, Mock())
    monkeypatch.setattr(minimal.capture_sim_state_command, "run", Mock())

    actions = []
    applied = []

    def fake_oc(*cmd, **kwargs):
        output = ""
        if cmd[0] == "apply":
            obj = yaml.safe_load(Path(cmd[2]).read_text())
            applied.append(obj)
            actions.append(("apply", obj["kind"]))
        elif cmd[0] == "delete":
            actions.append(cmd[:2])
        elif cmd[-1] == "jsonpath={.metadata.uid}":
            output = "sim-uid"
        elif cmd[-1] == "jsonpath={.status.availableReplicas}":
            actions.append(("wait", cmd[1]))
            output = "1"
        else:
            assert cmd[0] in ("get", "describe", "logs")
        return SimpleNamespace(returncode=0, stdout=output)

    for module in (minimal, main, k8s):
        monkeypatch.setattr(module, "oc", fake_oc)
    with env.TempArtifactDir(tmp_path):
        assert minimal.do_test() == 0
    deletes = [("delete", "deployment"), ("delete", "service")]
    assert (
        actions
        == deletes
        + [("apply", "Deployment"), ("apply", "Service"), ("wait", "deployment")]
        + deletes
    )
    deployment, service = applied
    assert service["metadata"]["ownerReferences"][0]["uid"] == "sim-uid"
    sim = runtime["sim"]
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == sim["image"]
    assert "--model=" + runtime["model_name"] in container["args"]
    for option in (
        "max_num_seqs",
        "max_model_len",
        "time_to_first_token",
        "inter_token_latency",
        "mode",
    ):
        assert f"--{option.replace('_', '-')}={sim[option]}" in container["args"]
    endpoint = f"http://{sim['name']}.{runtime['namespace']}.svc:8000"
    minimal.run_smoke_request_test.assert_called_once_with(endpoint_url=endpoint)
    minimal.run_guidellm_benchmark.assert_called_once_with(
        minimal.create_custom_test_metadata.return_value, endpoint_url=endpoint
    )
