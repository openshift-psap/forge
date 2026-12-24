"""Check standalone readiness against Kubernetes ownership and status snapshots."""

import copy
import json
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.settings import OWNER
from projects.ag_praxis.toolbox.praxis_standalone.prepare_praxis import main as gateway
from projects.ag_praxis.toolbox.praxis_standalone.prepare_praxis import pod_readiness as readiness
from projects.cluster.toolbox.deploy_postgres import workloads as diagnostics
from projects.core.dsl.runtime import TaskExecutionError
from projects.core.library import env


def rollout_fixture(name, container):
    template = {
        "metadata": {"labels": {"app": name}},
        "spec": {"containers": [{"name": container, "image": "example.org/test:v2"}]},
    }
    deployment = {
        "metadata": {"name": name, "uid": name, "generation": 2, "labels": OWNER},
        "spec": {"replicas": 1, "template": template},
        "status": {
            "observedGeneration": 2,
            "updatedReplicas": 1,
            "availableReplicas": 1,
            "replicas": 1,
        },
    }
    revision = {
        "metadata": {
            "name": name + "-rs",
            "uid": name + "-rs",
            "ownerReferences": [{"kind": "Deployment", "uid": name, "controller": True}],
        },
        "spec": {"template": copy.deepcopy(template)},
    }
    revision["spec"]["template"]["metadata"]["labels"]["pod-template-hash"] = "current"
    pod = {
        "metadata": {
            "name": name + "-pod",
            "uid": name + "-uid",
            "ownerReferences": [{"kind": "ReplicaSet", "uid": name + "-rs", "controller": True}],
        },
        "spec": {"nodeName": "worker-1"},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
            "containerStatuses": [
                {"name": container, "state": {"running": {}}, "ready": True, "restartCount": 0}
            ],
        },
    }
    pod["status"]["containerStatuses"][0]["imageID"] = "example.org/test@sha256:" + "a" * 64
    return {
        "deployment": deployment,
        "replicasets": {"items": [revision]},
        "pods": {"items": [pod]},
    }


@pytest.fixture
def inputs():
    config = Path(__file__).parents[1] / "orchestration/config.d/multiturn.yaml"
    settings = yaml.safe_load(config.read_text())
    stack = settings["stack"]
    stack["simulator"] = {
        "name": "custom-sim",
        "image": "example.org/sim:v2",
        "inter_token_latency": "30ms",
    }
    stack["praxis"]["image"] = "example.org/praxis:v2"
    return dict(namespace="lab", connection=settings["connection"], stack=stack)


@pytest.fixture
def cluster(monkeypatch):
    snapshots = {
        name: rollout_fixture(name, container)
        for name, container in [("custom-sim", "sim"), ("praxis", "praxis")]
    }

    def read(kind, *, name=None, namespace, selector=None):
        assert namespace == "lab"
        return snapshots[name if name else selector.removeprefix("app=")][kind]

    monkeypatch.setattr(readiness, "oc_get_json", read)
    return snapshots


def progress(ctx, ready=False):
    return readiness.deployment_pod_progress("lab", "custom-sim", "sim", ctx, ready=ready)


def test_old_revision_and_unrelated_ready_pods_cannot_satisfy_startup(cluster):
    sim = cluster["custom-sim"]
    current = sim["replicasets"]["items"][0]
    old = copy.deepcopy(current)
    old["metadata"]["uid"] = "old"
    old["spec"]["template"]["spec"]["containers"][0]["image"] = "example.org/test:v1"
    foreign = copy.deepcopy(current)
    foreign["metadata"]["uid"] = "foreign"
    foreign["metadata"]["ownerReferences"][0]["uid"] = "other-deployment"
    sim["replicasets"]["items"].extend([old, foreign])
    pod = sim["pods"]["items"][0]
    for owner in ("old", "foreign"):
        unrelated = copy.deepcopy(pod)
        unrelated["metadata"].update(uid=owner, name=owner)
        unrelated["metadata"]["ownerReferences"][0]["uid"] = owner
        sim["pods"]["items"].append(unrelated)
    target = pod["status"]["containerStatuses"][0]
    target["state"] = {"waiting": {"reason": "ImagePullBackOff"}}
    ctx = SimpleNamespace()
    retry, message = progress(ctx)
    assert retry is False and "custom-sim-pod" in message and "ImagePullBackOff" in message
    target["state"] = {"running": {}}
    assert "Running" in progress(ctx)
    sim["deployment"]["status"]["replicas"] = 2
    assert progress(ctx, ready=True)[0] is False
    sim["deployment"]["status"]["replicas"] = 1
    assert "rollout complete" in progress(ctx, ready=True)


@pytest.mark.parametrize(
    "fault", ["replacement", "restart", "terminal", "new_generation", "init_restart"]
)
def test_ready_tracks_same_pod_and_rollout(cluster, fault):
    ctx = SimpleNamespace()
    assert "Running" in progress(ctx)
    sim = cluster["custom-sim"]
    pod = sim["pods"]["items"][0]
    if fault == "replacement":
        pod["metadata"]["uid"] = "different"
        message = "replaced"
    elif fault == "restart":
        pod["status"]["containerStatuses"][0]["restartCount"] = 1
        message = "sim restarted"
    elif fault == "terminal":
        pod["status"]["phase"] = "Failed"
        message = "terminal"
    elif fault == "new_generation":
        sim["deployment"]["metadata"]["generation"] += 1
        message = "changed"
    else:
        pod["status"]["initContainerStatuses"] = [{"name": "init", "restartCount": 1}]
        message = "init restarted"
    with pytest.raises(RuntimeError, match=message):
        progress(ctx, ready=True)


@pytest.mark.usefixtures("praxis_tasks")
@pytest.mark.parametrize(
    "fault", ["unschedulable", "old-ready-current-pulling", "restarted-praxis"]
)
def test_forge_reports_failing_task_and_pod(cluster, inputs, fault, monkeypatch, tmp_path):
    # Execute the real Forge retry loop with fixture API reads and without the wall-clock delay.
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr("os.environ", {"ARTIFACT_DIR": str(tmp_path)})
    monkeypatch.setattr(gateway, "lookup", lambda _: None)
    monkeypatch.setattr(gateway, "check_serving_certificate", lambda *args: None)
    create = Mock()
    monkeypatch.setattr(gateway, "create", create)

    def capture(*cmd, **opts):
        assert not opts["log_stdout"] and not opts["log_stderr"] and not opts["check"]
        assert cmd[-2:] == ("-n", "lab")
        if cmd[:2] == ("get", "service"):
            raise TimeoutExpired(cmd, opts["timeout_seconds"])
        if cmd[0] == "get":
            name = cmd[3].removeprefix("app=") if cmd[2] == "-l" else cmd[2]
            if name == "praxis" and sim_failure:
                return SimpleNamespace(returncode=1, stderr="NotFound")
            return SimpleNamespace(returncode=0, stdout=json.dumps(cluster[name][cmd[1]]))
        if cmd[0] == "describe":
            return SimpleNamespace(returncode=1, stderr="sensitive diagnostic error")
        assert cmd[0] == "logs"
        return SimpleNamespace(
            returncode=0, stdout="previous" if "--previous" in cmd else "current"
        )

    monkeypatch.setattr(diagnostics, "oc", capture)
    sim_failure = fault != "restarted-praxis"
    if fault == "unschedulable":
        pod = cluster["custom-sim"]["pods"]["items"][0]
        pod["status"] = {
            "phase": "Pending",
            "conditions": [
                {
                    "type": "PodScheduled",
                    "status": "False",
                    "reason": "Unschedulable",
                    "message": "Insufficient cpu",
                }
            ],
        }
        failed, reason = "wait_simulator_running", "Insufficient cpu"
    elif fault == "old-ready-current-pulling":
        sim = cluster["custom-sim"]
        old = rollout_fixture("custom-sim", "sim")
        rs = old["replicasets"]["items"][0]
        rs["metadata"]["uid"] = "old-rs"
        rs["spec"]["template"]["spec"]["containers"][0]["image"] = "example.org/old"
        pod = old["pods"]["items"][0]
        pod["metadata"].update(name="old-ready-pod", uid="old-pod")
        pod["metadata"]["ownerReferences"][0]["uid"] = "old-rs"
        sim["replicasets"]["items"].append(rs)
        sim["pods"]["items"].append(pod)
        sim["pods"]["items"][0]["status"]["containerStatuses"][0].update(
            ready=False, state={"waiting": {"reason": "ImagePullBackOff"}}
        )
        failed, reason = "wait_simulator_running", "ImagePullBackOff"
    else:

        def restart_after_running(namespace, name, container, ctx, *, ready):
            if name == "praxis" and ready:
                cluster[name]["pods"]["items"][0]["status"]["containerStatuses"][0][
                    "restartCount"
                ] = 1
            return readiness.deployment_pod_progress(namespace, name, container, ctx, ready=ready)

        monkeypatch.setattr(gateway, "deployment_pod_progress", restart_after_running)
        failed, reason = "wait_praxis_ready", "praxis restarted 1 time"

    with env.TempArtifactDir(tmp_path), pytest.raises(TaskExecutionError, match=reason) as failure:
        gateway.run(**inputs)
    assert failure.value.task_name == failed
    directory = Path(failure.value.artifact_dir)
    diagnostics_log = (directory / "task-always.log").read_text()
    assert "TimeoutExpired" in diagnostics_log and "Cannot capture" in diagnostics_log
    name = "custom-sim" if sim_failure else "praxis"
    captured = directory / "artifacts" / name
    assert (captured / f"pod-{name}-pod.yaml").is_file()
    if not sim_failure:
        assert (captured / "praxis-pod-previous.log").read_text() == "previous"
    logs = "\n".join(p.read_text() for p in tmp_path.rglob("*.log"))
    assert "sensitive diagnostic error" not in logs
    assert (
        failed in logs
        and reason in logs
        and ("custom-sim-pod" if sim_failure else "praxis-pod") in logs
    )
    assert [call.args[0]["kind"] for call in create.call_args_list] == (
        [] if sim_failure else ["Service", "Deployment"]
    )


def test_capture_skips_unowned_resources_and_ignores_invalid_json(tmp_path, monkeypatch):
    args = SimpleNamespace(artifact_dir=tmp_path, namespace="lab")
    read = Mock(
        side_effect=[
            SimpleNamespace(returncode=0, stdout="invalid JSON"),
            SimpleNamespace(
                returncode=0, stdout=json.dumps({"metadata": {"name": "praxis", "uid": "foreign"}})
            ),
        ]
    )
    monkeypatch.setattr(diagnostics, "oc", read)
    diagnostics.capture_workload(args, "praxis", "praxis", owner=OWNER)
    assert [call.args[:3] for call in read.call_args_list] == [
        ("get", "service", "praxis"),
        ("get", "deployment", "praxis"),
    ]
    assert not list(tmp_path.rglob("*"))


def test_prepare_toolbox_recreates_the_gateway_each_run_and_waits_in_order(inputs, tmp_path):
    import os
    import subprocess
    import sys

    for name, container in [("custom-sim", "sim"), ("praxis", "praxis")]:
        objects = rollout_fixture(name, container)
        objects["deployment"]["metadata"]["annotations"] = {"private": "do-not-publish"}
        objects["pods"]["items"][0]["spec"]["containers"] = [
            {"env": [{"name": "LITERAL", "value": "do-not-publish"}]}
        ]
        foreign = rollout_fixture("foreign", container)
        for kind in ("replicasets", "pods"):
            objects[kind]["items"].extend(foreign[kind]["items"])
        objects["service"] = {"metadata": {"name": name, "uid": name + "-svc", "labels": OWNER}}
        for kind, obj in objects.items():
            (tmp_path / f"status-{kind}-{name}").write_text(json.dumps(obj))

    script = tmp_path / "oc"
    script.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import json, sys\n"
        "root = Path(__file__).parent\n"
        "args = sys.argv[1:]\n"
        "def record(action):\n"
        "    with (root / 'calls').open('a') as f: print(action, file=f)\n"
        "if args[0] == 'get':\n"
        "    kind = args[1]\n"
        "    name = args[args.index('-l') + 1].split('=')[1] if '-l' in args else args[2]\n"
        "    if kind == 'deployment': record('probe ' + name)\n"
        "    prefix = 'status-' if kind in ('service', 'deployment', 'replicasets', 'pods') else ''\n"
        "    obj = root / (prefix + kind + '-' + name)\n"
        "    if not obj.exists():\n"
        "        print('Error from server (NotFound): resource not found', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    print(obj.read_text())\n"
        "elif args[0] == 'describe':\n"
        "    print('Events: Started\\nEnvironment:\\n  CUSTOM: do-not-publish')\n"
        "elif args[0] == 'logs':\n"
        "    assert args[args.index('-c') + 1] == ('praxis' if args[1]=='praxis-pod' else 'sim')\n"
        "    assert '--tail=200' in args and '--previous' not in args\n"
        "    print('started\\nAuthorization: Bearer do-not-publish\\nhttps://host/path?sig=do-not-publish')\n"
        "elif args[:3] == ['create', '-f', '-']:\n"
        "    obj = json.load(sys.stdin)\n"
        "    kind = obj['kind']\n"
        "    with (root / (kind + '-' + obj['metadata']['name'])).open('x') as f: json.dump(obj, f)\n"
        "    record('create ' + kind)\n"
        "elif args[0] == 'delete':\n"
        "    (root / (args[1] + '-' + args[2])).unlink()\n"
        "    record('delete ' + args[1])\n"
        "else: sys.exit(2)\n"
    )
    script.chmod(0o700)
    for _ in range(2):
        result = subprocess.run(
            [
                sys.executable,
                "bin/run_toolbox",
                "ag_praxis",
                "prepare-praxis",
                "--namespace",
                inputs["namespace"],
                "--connection",
                json.dumps(inputs["connection"]),
                "--stack",
                json.dumps(inputs["stack"]),
            ],
            cwd=Path(__file__).resolve().parents[3],
            env={
                "HOME": str(tmp_path),
                "PATH": f"{tmp_path}:{os.defpath}",
                "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
                "ARTIFACT_DIR": str(tmp_path / "artifacts"),
            },
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "do-not-publish" not in result.stdout + result.stderr
    for name in ("praxis", "custom-sim"):
        captures = list((tmp_path / "artifacts").glob(f"*/artifacts/{name}"))
        assert len(captures) == 2
        for directory in captures:
            for stem in (
                f"service-{name}",
                f"deployment-{name}",
                f"replicaset-{name}-rs",
                f"pod-{name}-pod",
            ):
                assert (directory / f"{stem}.yaml").is_file()
                # Descriptions and logs are stored verbatim.
                description = (directory / f"{stem}.txt").read_text()
                assert "Started" in description and "CUSTOM: do-not-publish" in description
            deployment = yaml.safe_load((directory / f"deployment-{name}.yaml").read_text())
            assert deployment["metadata"]["annotations"] == {"private": "do-not-publish"}
            pod = yaml.safe_load((directory / f"pod-{name}-pod.yaml").read_text())
            assert pod["spec"]["nodeName"] == "worker-1"
            assert pod["spec"]["containers"][0]["env"] == [
                {"name": "LITERAL", "value": "do-not-publish"}
            ]
            assert pod["status"]["containerStatuses"][0]["imageID"].endswith("a" * 64)
            log = (directory / f"{name}-pod.log").read_text()
            assert "Authorization: Bearer do-not-publish" in log
            assert "https://host/path?sig=do-not-publish" in log
            assert not list(directory.glob("*foreign*"))
    assert (tmp_path / "calls").read_text().splitlines() == [
        # First run: nothing exists yet, both gateway resources are created.
        "probe custom-sim",
        "probe custom-sim",
        "create Service",
        "create Deployment",
        "probe praxis",
        "probe praxis",
        "probe praxis",
        "probe custom-sim",
        # Second run: the Service is kept, the gateway Deployment is recreated.
        "probe custom-sim",
        "probe custom-sim",
        "delete Deployment",
        "create Deployment",
        "probe praxis",
        "probe praxis",
        "probe praxis",
        "probe custom-sim",
    ]
