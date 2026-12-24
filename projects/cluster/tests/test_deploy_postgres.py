"""PostgreSQL startup observations and create-only provisioning on a local API fixture."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.cluster.toolbox.deploy_postgres import main as pg
from projects.cluster.toolbox.deploy_postgres import workloads
from projects.core.dsl import script_manager
from projects.core.dsl.runtime import TaskExecutionError
from projects.core.dsl.utils import write_yaml
from projects.core.library import env


@pytest.fixture
def server(monkeypatch, tmp_path):
    args = SimpleNamespace(namespace="lab", pvc="history")
    deployment = {
        "kind": "Deployment",
        "metadata": {"name": "postgres", "namespace": "lab", "uid": "db"},
    }
    deployment_path = tmp_path / "deployment-postgres.yaml"
    write_yaml(deployment_path, deployment)
    rs = {
        "metadata": {
            "uid": "rs1",
            "ownerReferences": [{"controller": True, "uid": "db", "kind": "Deployment"}],
        }
    }
    container = {
        "name": "postgres",
        "restartCount": 0,
        "ready": False,
        "state": {"waiting": {"reason": "ContainerCreating"}},
    }
    pod = {
        "metadata": {
            "name": "postgres-rs1-x",
            "uid": "pod1",
            "ownerReferences": [{"controller": True, "uid": "rs1", "kind": "ReplicaSet"}],
        },
        "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "history"}}]},
        "status": {
            "phase": "Pending",
            "conditions": [
                {
                    "type": "PodScheduled",
                    "status": "False",
                    "reason": "Unschedulable",
                    "message": "volume node affinity conflict",
                }
            ],
            "containerStatuses": [container],
        },
    }
    objects = {"Deployment": deployment, "replicasets": {"items": [rs]}, "pods": {"items": [pod]}}
    monkeypatch.setattr(pg, "oc_get_json", lambda kind, **_: objects[kind])
    return (
        args,
        SimpleNamespace(deployment_uid="db", deployment_path=deployment_path, running_uid="pod1"),
        pod,
        container,
        objects,
    )


def test_two_startup_stages_report_reason_then_pass(server):
    args, ctx, pod, c, _ = server
    running = pg.wait_postgres_running.__wrapped__
    ready = pg.wait_postgres_ready.__wrapped__
    ok, detail = running(args, ctx)
    assert ok is False and "volume node affinity conflict" in detail
    c["state"] = {"waiting": {"reason": "ImagePullBackOff"}}
    assert "ImagePullBackOff" in running(args, ctx)[1]
    c["state"] = {"running": {}}
    pod["status"].update(phase="Running", conditions=[])
    assert isinstance(running(args, ctx), str)
    assert ready(args, ctx)[0] is False
    c["ready"] = True
    pod["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
    assert "1/1 Ready" in ready(args, ctx)


@pytest.mark.parametrize("stage", ["wait_postgres_running", "wait_postgres_ready"])
@pytest.mark.parametrize("group", ["initContainerStatuses", "containerStatuses"])
def test_restart_is_terminal_even_when_ready(server, stage, group):
    args, ctx, pod, c, _ = server
    c.update(ready=True, state={"running": {}})
    pod["status"].update(phase="Running", conditions=[{"type": "Ready", "status": "True"}])
    pod["status"].setdefault(group, [{"name": "prepare-server-key"}])[0]["restartCount"] = 1
    with pytest.raises(RuntimeError, match="restarted"):
        getattr(pg, stage).__wrapped__(args, ctx)


def test_foreign_replica_set_is_never_accepted(server):
    args, ctx, _, _, objects = server
    objects["replicasets"]["items"][0]["metadata"]["ownerReferences"][0]["uid"] = (
        "another-deployment"
    )
    with pytest.raises(ValueError, match="use reuse"):
        pg.check_consumers(args.namespace, args.pvc, objects["Deployment"])
    assert pg.wait_postgres_running.__wrapped__(args, ctx)[0] is False


def test_refuses_pod_replaced_between_stages(server):
    args, ctx, pod, c, _ = server
    c.update(ready=True, state={"running": {}})
    pod["status"].update(phase="Running", conditions=[{"type": "Ready", "status": "True"}])
    pg.wait_postgres_running.__wrapped__(args, ctx)
    pod["metadata"]["uid"] = "replacement"
    with pytest.raises(RuntimeError, match="replaced"):
        pg.wait_postgres_ready.__wrapped__(args, ctx)


@pytest.mark.parametrize(
    "task,attempts", [(pg.wait_postgres_running, 13), (pg.wait_postgres_ready, 61)]
)
def test_wait_exhaustion_exposes_last_reason(server, monkeypatch, task, attempts):
    import time

    from projects.core.dsl.task import RetryFailure, _execute_with_retry

    monkeypatch.setattr(time, "sleep", lambda _: None)
    args, ctx, *_ = server
    assert task._retry_config["attempts"] == attempts
    with pytest.raises(RetryFailure, match="volume node affinity conflict"):
        _execute_with_retry(task.__wrapped__, attempts, 5, 1, False, args, ctx)


def test_rechecks_consumers_before_deployment_creation(server, monkeypatch):
    args, ctx, pod, _, _ = server
    pod["metadata"]["ownerReferences"] = []
    create = Mock()
    monkeypatch.setattr(pg, "oc", create)
    with pytest.raises(ValueError, match="use reuse"):
        pg.prepare_deployment.__wrapped__(args, ctx)
    create.assert_not_called()


def test_render_for_another_application():
    svc, ca, deployment = pg.render(
        namespace="other",
        image="example.com/pg:18",
        pvc="history",
        credential_secret_name="db-credential",
        ca_configmap="ca",
        username="loadtest",
        database="runs",
    )
    spec = deployment["spec"]["template"]["spec"]
    assert [svc["kind"], ca["kind"], deployment["kind"]] == ["Service", "ConfigMap", "Deployment"]
    assert (
        deployment["spec"]["strategy"] == {"type": "Recreate"}
        and deployment["spec"]["replicas"] == 1
    )
    assert "nodeSelector" not in spec
    assert spec["volumes"][0]["persistentVolumeClaim"]["claimName"] == "history"
    env = {v["name"]: v for v in spec["containers"][0]["env"]}
    assert (
        env["POSTGRESQL_DATABASE"]["value"] == "runs"
        and env["POSTGRESQL_USER"]["value"] == "loadtest"
    )
    assert env["POSTGRESQL_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "db-credential",
        "key": "password",
    }
    init_env = {v["name"]: v for v in spec["initContainers"][0]["env"]}
    assert init_env["FORGE_DB_INSTANCE"]["valueFrom"]["secretKeyRef"] == {
        "name": "db-credential",
        "key": "instance",
    }
    server = spec["containers"][0]
    assert server["resources"] == {"requests": {"cpu": "1", "memory": "1Gi"}}
    port = svc["spec"]["ports"][0]
    assert port["port"] == port["targetPort"] == pg.POSTGRES_PORT == 5432
    assert server["ports"][0]["containerPort"] == pg.POSTGRES_PORT
    probe = server["readinessProbe"]["exec"]["command"]
    assert probe[probe.index("-p") + 1] == str(pg.POSTGRES_PORT)


def test_reject_secret_before_saving_sources(monkeypatch, tmp_path):
    args = SimpleNamespace(
        artifact_dir=tmp_path,
        namespace="lab",
        image="pg",
        pvc="data",
        credential_secret_name="db",
        ca_configmap="ca",
        username="user",
        database="db",
        resource_labels=None,
    )
    monkeypatch.setattr(pg, "render", lambda **_: [{"kind": "Secret"}])
    with pytest.raises(ValueError, match="Unexpected PostgreSQL source"):
        pg.inspect_resources.__wrapped__(args, SimpleNamespace())
    assert not (tmp_path / "src").exists()


@pytest.mark.parametrize("outcome", ["ready", "init-restart", "replacement", "invalid-secret"])
def test_postgres_artifacts_with_real_dsl(server, tmp_path, monkeypatch, outcome):
    # Other test suites may reset the registry after importing deploy_postgres.
    manager = script_manager.ScriptManager()
    monkeypatch.setattr(script_manager, "_script_manager", manager)
    for task in vars(pg).values():
        if getattr(task, "is_dsl_task", False):
            info = dict(task._task_info)
            manager.register_task(info, info["id"].rsplit(":", 1)[0])
    monkeypatch.setattr("os.environ", {"ARTIFACT_DIR": str(tmp_path)})
    _, _, pod, container, objects = server
    settings = dict(
        namespace="lab",
        image="pg:18",
        pvc="history",
        credential_secret_name="db",
        ca_configmap="ca",
        username="user",
        database="runs",
        resource_labels={"owner": "lab"},
    )
    service, ca, deployment = pg.render(**settings)
    for obj in (service, ca, deployment):
        objects[obj["kind"]] = obj | {"metadata": obj["metadata"] | {"uid": obj["kind"]}}
    objects["Deployment"]["metadata"]["uid"] = "db"
    objects["ConfigMap"]["data"] = {"service-ca.crt": "never-publish"}
    objects["replicasets"]["items"][0]["metadata"]["name"] = "pg-rs"
    objects["pods"]["items"].append({"metadata": {"name": "foreign"}, "spec": {}})
    objects["pvc"] = {
        "metadata": {"annotations": {"note": "never-publish"}},
        "spec": {"volumeName": "local-pv"},
        "status": {"phase": "Bound"},
    }
    objects["secret"] = {
        "metadata": {},
        "data": {"password": "never-publish", "instance": "never-publish"},
    }
    if outcome == "invalid-secret":
        del objects["secret"]["data"]["instance"]

    def lookup(kind, **kwargs):
        if kind == "secret":
            assert kwargs["handled_secretly"]
            if kwargs["name"] == "postgres-serving-cert":
                return None
        return objects[kind]

    monkeypatch.setattr(pg, "oc_get_json", lookup)
    writes = Mock()
    monkeypatch.setattr(pg, "oc", writes)
    pod["spec"]["nodeName"] = "worker-a"
    pod["status"].update(phase="Running", conditions=[{"type": "Ready", "status": "True"}])
    container.update(ready=True, state={"running": {}}, imageID="pg@sha256:" + "a" * 64)
    if outcome in ("init-restart", "replacement"):
        pod["status"]["initContainerStatuses"] = [{"name": "prepare-server-key", "restartCount": 1}]

    def capture(*cmd, **opts):
        assert not opts["log_stdout"] and not opts["log_stderr"] and not opts["check"]
        assert cmd[-2:] == ("-n", "lab") and "foreign" not in cmd
        if cmd[0] == "get":
            assert cmd[1] in ("service", "deployment", "replicasets", "pods", "pvc")
            obj = objects[{"service": "Service", "deployment": "Deployment"}.get(cmd[1], cmd[1])]
            if cmd[1] == "deployment" and outcome == "replacement":
                obj = obj | {"metadata": obj["metadata"] | {"uid": "unrelated"}}
            text = json.dumps(obj)
        elif cmd[0] == "describe":
            if cmd[1] == "replicaset":
                return SimpleNamespace(returncode=1, stderr="never-publish")
            text = "Events: scheduled\nAuthorization: never-publish"
        else:
            assert cmd[0] == "logs" and cmd[1] == pod["metadata"]["name"]
            text = (
                cmd[3] + (" previous" if "--previous" in cmd else "") + "\npassword=never-publish"
            )
        return SimpleNamespace(returncode=0, stdout=text)

    monkeypatch.setattr(workloads, "oc", capture)
    with env.TempArtifactDir(tmp_path):
        if outcome == "ready":
            ctx = pg.run(**settings)
            directory = ctx.artifact_dir
            saved = yaml.safe_load(next(directory.rglob("context.yaml")).read_text())[
                "final_context"
            ]
            assert all(isinstance(value, str) for value in saved.values())
            assert saved["deployment_uid"] == "db" and saved["running_uid"] == "pod1"
            for field in ("service_path", "ca_path", "deployment_path"):
                assert Path(saved[field]).is_file()
        else:
            invalid = outcome == "invalid-secret"
            with pytest.raises(
                TaskExecutionError, match="instance keys" if invalid else "restarted"
            ) as failure:
                pg.run(**settings)
            assert failure.value.task_name == (
                "inspect_resources" if invalid else "wait_postgres_running"
            )
            directory = Path(failure.value.artifact_dir)
            assert (directory / "task-always.log").is_file()
    writes.assert_not_called()
    src = directory / "src"
    assert {p.name: yaml.safe_load(p.read_text()) for p in src.glob("*.yaml")} == {
        "service-postgres.yaml": service,
        "configmap-ca.yaml": ca,
        "deployment-postgres.yaml": deployment,
    }
    artifacts = directory / "artifacts" / "postgres"
    assert yaml.safe_load((artifacts / "pvc.yaml").read_text())["volumeName"] == "local-pv"
    assert (artifacts / "service-postgres.txt").is_file() == (outcome != "invalid-secret")
    if outcome in ("replacement", "invalid-secret"):
        assert not (artifacts / "deployment-postgres.yaml").exists()
        assert not list(artifacts.glob("*.log"))
    else:
        assert (artifacts / "deployment-postgres.yaml").is_file()
        assert (artifacts / "replicaset-pg-rs.yaml").is_file()
        state = (artifacts / "pod-postgres-rs1-x.yaml").read_text()
        assert "worker-a" in state and container["imageID"] in state
        assert (
            artifacts / "service-postgres.txt"
        ).read_text() == "Events: scheduled\nAuthorization: never-publish"
        assert (artifacts / "postgres-rs1-x.log").read_text() == "postgres\npassword=never-publish"
        if outcome == "init-restart":
            assert (
                (artifacts / "postgres-rs1-x-prepare-server-key-previous.log")
                .read_text()
                .startswith("prepare-server-key previous")
            )
    # Raw diagnostics (.txt/.log) carry the workload's own output verbatim; no other
    # file may persist the Secret or PVC metadata served by the fake oc.
    for path in directory.rglob("*"):
        if path.is_file() and path.suffix not in (".log", ".txt"):
            assert b"never-publish" not in path.read_bytes()
