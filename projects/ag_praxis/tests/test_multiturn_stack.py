"""Exercise provisioning, retries and operator-provided storage without a cluster."""

import base64
import hashlib
import json
from pathlib import Path
from subprocess import CalledProcessError
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.ag_praxis.orchestration import standalone_cli as cli
from projects.ag_praxis.toolbox.praxis_standalone import verify_praxis
from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis import main, resources
from projects.ag_praxis.toolbox.praxis_standalone.prepare_praxis import main as gateway
from projects.cluster.toolbox.deploy_postgres import main as pg
from projects.core.library import env
from projects.kserve.toolbox.deploy_k8s_vllm_sim import main as sim
from projects.kserve.toolbox.deploy_k8s_vllm_sim import retain


@pytest.fixture
def phase(monkeypatch, tmp_path):
    config = Path(__file__).parents[1] / "orchestration/config.d/multiturn.yaml"
    defaults = yaml.safe_load(config.read_text())
    stack = defaults["stack"]
    stack["praxis"]["image"] = "example.org/praxis:test"
    stack["postgres"]["storage"]["class"] = "local-pg"
    stack["results"]["storage"]["class"] = "local-results"
    stack["simulator"] = {
        "name": "sim-llm",
        "image": "example.org/sim@sha256:" + "a" * 64,
        "inter_token_latency": "30ms",
    }
    args = SimpleNamespace(
        namespace=defaults["namespace"], connection=defaults["connection"], stack=defaults["stack"]
    )
    objects, writes, classes = {}, [], []
    deletes, from_files = [], []

    def get(
        kind, *, name=None, namespace, ignore_not_found=False, handled_secretly=False, selector=None
    ):
        if kind in ("pods", "replicasets"):
            k = "Pod" if kind == "pods" else "ReplicaSet"
            return {"items": [o for (obj_kind, _), o in objects.items() if obj_kind == k]}
        kind = {"secret": "Secret", "pvc": "PersistentVolumeClaim"}.get(kind, kind)
        assert handled_secretly == (kind == "Secret")
        return objects.get((kind, name))

    def oc(*cmd, **opts):
        if cmd[:2] == ("create", "configmap"):
            name = cmd[2]
            filename = cmd[5].removeprefix("--from-file=").removesuffix("=/dev/stdin")
            assert cmd[3:] == (
                "-n",
                args.namespace,
                f"--from-file={filename}=/dev/stdin",
                "--dry-run=client",
                "-o",
                "json",
            )
            from_files.append((name, filename))
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {"name": name, "namespace": args.namespace},
                        "data": {filename: opts["input_text"]},
                    }
                )
            )
        if cmd[0] == "create":
            obj = json.loads(opts["input_text"])
            key = (obj["kind"], obj["metadata"]["name"])
            assert opts.get("handled_secretly", False) == (key[0] == "Secret")
            assert key not in objects
            writes.append(key)
            objects[key] = obj
            if key == ("Service", "postgres"):
                obj["metadata"]["uid"] = "pg-service"
            if key == ("Deployment", "postgres"):
                obj["metadata"]["uid"] = "pg-deploy"
                objects["ReplicaSet", "pg-rs"] = {
                    "metadata": {
                        "name": "pg-rs",
                        "uid": "pg-rs",
                        "ownerReferences": [
                            {"controller": True, "kind": "Deployment", "uid": "pg-deploy"}
                        ],
                    }
                }
                objects["Pod", "pg-pod"] = {
                    "metadata": {
                        "name": "pg-pod",
                        "uid": "pg-pod",
                        "ownerReferences": [
                            {"controller": True, "kind": "ReplicaSet", "uid": "pg-rs"}
                        ],
                    },
                    "spec": obj["spec"]["template"]["spec"],
                    "status": {
                        "phase": "Running",
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": [
                            {
                                "name": "postgres",
                                "restartCount": 0,
                                "state": {"running": {}},
                                "ready": True,
                            }
                        ],
                    },
                }
            if key[1] == stack["simulator"]["name"]:
                obj["metadata"]["uid"] = "uid-" + key[0]
            return SimpleNamespace(returncode=0, stdout=json.dumps(obj))
        elif cmd[0] == "delete":
            key = (cmd[1], cmd[2])
            assert key in objects
            del objects[key]
            deletes.append(key)
            return SimpleNamespace(returncode=0, stdout="")
        elif cmd[:2] == ("get", "deployment"):
            return SimpleNamespace(stdout=objects["Deployment", cmd[2]]["metadata"]["uid"])
        elif cmd[:2] == ("get", "storageclass"):
            classes.append(cmd[2])
        else:
            assert cmd[0] in ("rollout", "wait")

    def execute_sim_tasks(values):
        sim_args = SimpleNamespace(**values, artifact_dir=tmp_path)
        assert sim_args.existing_policy == "retain"
        assert sim_args.wait_for_ready is False
        ctx = SimpleNamespace()
        for task in (
            sim.delete_existing,
            sim.wait_old_resources_gone,
            sim.create_deployment,
            sim.create_service,
        ):
            task.__wrapped__(sim_args, ctx)
        return ctx

    def execute_postgres_tasks(values):
        args_pg, ctx = SimpleNamespace(**values, artifact_dir=tmp_path), SimpleNamespace()
        for task in (
            pg.inspect_resources,
            pg.prepare_service,
            pg.prepare_deployment,
            pg.wait_postgres_running,
            pg.wait_postgres_ready,
        ):
            result = task.__wrapped__(args_pg, ctx)
            assert not isinstance(result, tuple), result
        return ctx

    monkeypatch.setattr(pg, "execute_tasks", execute_postgres_tasks)
    monkeypatch.setattr(sim, "execute_tasks", execute_sim_tasks)
    for module in (sim, retain, pg):
        monkeypatch.setattr(module, "oc", oc)
        monkeypatch.setattr(module, "oc_get_json", get)
    for module in (main, gateway):

        def execute(values, module=module):
            args, ctx = SimpleNamespace(**values, artifact_dir=tmp_path), SimpleNamespace()
            for task in vars(module).values():
                if getattr(task, "is_dsl_task", False) is True:
                    task.__wrapped__(args, ctx)
            return ctx

        monkeypatch.setattr(module, "execute_tasks", execute)
    monkeypatch.setattr(verify_praxis, "run", Mock())
    monkeypatch.setattr(resources, "oc", oc)
    monkeypatch.setattr(gateway, "deployment_pod_progress", Mock(return_value="Ready"))
    monkeypatch.setattr(gateway, "capture_workload", Mock())
    monkeypatch.setattr(main, "oc", oc)
    monkeypatch.setattr(resources, "oc_get_json", get)
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    with env.TempArtifactDir(tmp_path):
        yield SimpleNamespace(
            args=args,
            objects=objects,
            writes=writes,
            classes=classes,
            deletes=deletes,
            from_files=from_files,
        )


def provision(**settings):
    cli.prepare_stack(**settings, lifecycle="provision")


def test_reuse_only_invokes_readiness(phase, monkeypatch):
    args = phase.args
    args.lifecycle = "reuse"
    verify = Mock()
    monkeypatch.setattr(verify_praxis, "run", verify)
    args.namespace = "another-benchmark"
    cli.prepare_stack(**vars(args))
    verify.assert_called_once_with(
        namespace=args.namespace, connection=args.connection, stack=args.stack
    )
    assert not phase.writes and not phase.classes


def test_provision_retry_preserves_credentials_and_does_not_read_classes(phase):
    provision(**vars(phase.args))
    assert set(phase.classes) == {"local-pg", "local-results"}
    secret = phase.objects["Secret", "praxis-file-client"]
    token = base64.b64decode(secret["data"]["token"])
    hashed = phase.objects["Secret", "praxis-file-directory"]["data"]["api-keys.yaml"]
    directory = json.loads(base64.b64decode(hashed))
    assert directory["keys"][0]["hash"] == "sha256:" + hashlib.sha256(token).hexdigest()
    gateway_index = phase.writes.index(("Deployment", "praxis"))
    preview = main.render_stack(**vars(phase.args))
    for name in ("praxis-file-policy", "praxis-file-config"):
        key = ("ConfigMap", name)
        assert phase.writes.index(key) < gateway_index
        assert phase.objects[key] == next(obj for obj in preview if obj["metadata"]["name"] == name)
    assert phase.from_files == [
        ("praxis-file-policy", "api-key-policy.yaml"),
        ("praxis-file-config", "praxis.yaml"),
    ]
    phase.from_files.clear()
    phase.classes.clear()
    phase.writes.clear()
    provision(**vars(phase.args))
    # A retried provision only rewrites the gateway Deployment, never the credentials.
    assert phase.writes == [("Deployment", "praxis")]
    assert phase.deletes == [("Deployment", "praxis")]
    assert not phase.classes and not phase.from_files


def test_collision_at_last_deployment_prevents_any_write(phase):
    phase.objects["Deployment", "praxis"] = {"metadata": {"name": "praxis"}}
    with pytest.raises(ValueError, match="not owned"):
        provision(**vars(phase.args))
    assert not phase.writes


@pytest.mark.parametrize("storage_class", ["other-operator-class", None])
def test_external_postgres_and_class_backed_results(phase, storage_class):
    args = vars(phase.args)
    args["stack"]["postgres"]["storage"]["class"] = None
    public = main.render_stack(**args)
    assert ("PersistentVolumeClaim", "postgres-data") not in [
        (o["kind"], o["metadata"]["name"]) for o in public
    ]
    with pytest.raises(ValueError, match="Operator-provided PVC/postgres-data"):
        provision(**args)
    assert not phase.writes and not phase.classes
    claim = next(main._claims(**args))
    claim["spec"]["storageClassName"] = storage_class
    claim["spec"]["resources"]["requests"]["storage"] = "128Gi"
    phase.objects["PersistentVolumeClaim", "postgres-data"] = claim
    provision(**args)
    assert phase.classes == ["local-results"]
    assert ("PersistentVolumeClaim", "postgres-data") not in phase.writes
    assert ("PersistentVolumeClaim", "benchmark-results") in phase.writes


def test_incomplete_secret_stage_retries_with_same_token(phase, monkeypatch):
    create = main.create

    def interrupted(obj, *, artifact_dir):
        if obj["metadata"]["name"] == main.DIRECTORY:
            raise RuntimeError("interrupted")
        create(obj, artifact_dir=artifact_dir)

    with monkeypatch.context() as temporary:
        temporary.setattr(main, "create", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            provision(**vars(phase.args))
    client = phase.objects["Secret", "praxis-file-client"]
    provision(**vars(phase.args))
    assert phase.objects["Secret", "praxis-file-client"] is client
    assert phase.writes.count(("Secret", "praxis-file-client")) == 1


def test_running_application_never_rotates_a_lost_secret(phase):
    provision(**vars(phase.args))
    del phase.objects["Secret", "praxis-db"]
    phase.writes.clear()
    with pytest.raises(ValueError, match="Recover the missing PostgreSQL Secret"):
        provision(**vars(phase.args))
    assert not phase.writes


@pytest.mark.parametrize("latency", [True, 15, "-1ms", "msms", "15"])
def test_invalid_latency_fails_before_writes(phase, latency):
    phase.args.lifecycle = "provision"
    phase.args.stack["simulator"]["inter_token_latency"] = latency
    with pytest.raises(ValueError, match="nonnegative duration"):
        cli.prepare_stack(**vars(phase.args))
    assert not phase.writes


def test_standalone_cleanup_retains_stack_without_invoking_oc(tmp_path):
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    trap = tmp_path / "oc"
    trap.write_text('#!/bin/sh\ntouch "$OC_CALLED"\nexit 1\n')
    trap.chmod(0o700)
    sentinel = tmp_path / "oc-called"
    result = subprocess.run(
        [sys.executable, "-m", "projects.ag_praxis.orchestration.standalone_cli", "cleanup"],
        cwd=root,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tmp_path}:{os.defpath}",
            "OC_CALLED": str(sentinel),
            "ARTIFACT_DIR": str(tmp_path / "artifacts"),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "keep the standalone stack and PVCs" in result.stdout
    assert not sentinel.exists()


def test_provision_uses_selected_gateway_image(phase):
    image = "example.org/team/praxis:new-build"
    phase.args.stack["praxis"]["image"] = image
    provision(**vars(phase.args))
    gateway = phase.objects["Deployment", "praxis"]["spec"]["template"]["spec"]["containers"][0]
    assert gateway["image"] == image


def test_repeated_prepare_preserves_postgres_limits_and_recreates_the_gateway(phase):
    settings = vars(phase.args)
    provision(**settings)
    for name in ("postgres", "praxis"):
        pod = phase.objects["Deployment", name]["spec"]["template"]["spec"]
        resources = pod["containers"][0]["resources"]
        assert resources == {"requests": {"cpu": "1", "memory": "1Gi"}}
        resources["limits"] = {"cpu": "2", "memory": "2Gi"}

    phase.writes.clear()
    phase.deletes.clear()
    provision(**settings)
    assert phase.writes == [("Deployment", "praxis")]
    assert phase.deletes == [("Deployment", "praxis")]
    pod = phase.objects["Deployment", "postgres"]["spec"]["template"]["spec"]
    assert pod["containers"][0]["resources"]["limits"] == {"cpu": "2", "memory": "2Gi"}
    preview = main.render_stack(**settings)
    assert phase.objects["Deployment", "praxis"] == next(
        obj
        for obj in preview
        if obj["kind"] == "Deployment" and obj["metadata"]["name"] == "praxis"
    )


@pytest.mark.parametrize("name", ["praxis-file-config", "praxis-file-policy"])
def test_drifted_configmaps_are_rewritten_from_the_reviewed_manifest(phase, name):
    settings = vars(phase.args)
    provision(**settings)
    key = ("ConfigMap", name)
    filename = next(iter(phase.objects[key]["data"]))
    phase.objects[key]["data"][filename] = "stale: true\n"
    phase.writes.clear()
    phase.deletes.clear()
    provision(**settings)
    assert phase.deletes == [key, ("Deployment", "praxis")]
    assert phase.writes == [key, ("Deployment", "praxis")]
    preview = main.render_stack(**settings)
    assert phase.objects[key] == next(obj for obj in preview if obj["metadata"]["name"] == name)


def test_simulator_service_retry_and_legacy_retention(phase, tmp_path):
    settings = vars(phase.args)
    provision(**settings)
    key = ("Service", "sim-llm")
    original_deploy = phase.objects["Deployment", "sim-llm"]
    assert (
        phase.objects[key]["metadata"]["ownerReferences"][0]["uid"]
        == original_deploy["metadata"]["uid"]
    )
    for kind in ("Deployment", "Service"):
        source = tmp_path / "src" / f"{kind.lower()}.yaml"
        obj = yaml.safe_load(source.read_text())
        live = phase.objects[kind, "sim-llm"]
        assert obj["metadata"] == {k: v for k, v in live["metadata"].items() if k != "uid"}
        assert obj["spec"] == live["spec"]
        source.unlink()
    del phase.objects[key]
    phase.writes.clear()
    provision(**settings)
    assert phase.writes == [key, ("Deployment", "praxis")]
    assert phase.objects["Deployment", "sim-llm"] is original_deploy
    assert (tmp_path / "src/deployment.yaml").is_file()
    assert (tmp_path / "src/service.yaml").is_file()
    phase.objects[key]["metadata"].pop("ownerReferences")
    phase.writes.clear()
    provision(**settings)
    assert phase.writes == [("Deployment", "praxis")]
    assert "ownerReferences" not in phase.objects[key]["metadata"]


@pytest.mark.parametrize("conflict", ["orphan", "owner", "drift", "foreign"])
def test_provision_rejects_existing_simulator_conflicts_before_write(phase, conflict):
    settings = vars(phase.args)
    provision(**settings)
    if conflict == "orphan":
        del phase.objects["Deployment", "sim-llm"]
    elif conflict == "owner":
        phase.objects["Service", "sim-llm"]["metadata"]["ownerReferences"][0]["uid"] = "other"
    elif conflict == "drift":
        phase.objects["Deployment", "sim-llm"]["spec"]["replicas"] = 2
    else:
        phase.objects["Deployment", "sim-llm"]["metadata"]["labels"].clear()
    del phase.objects["PersistentVolumeClaim", "benchmark-results"]
    phase.writes.clear()
    with pytest.raises(ValueError):
        provision(**settings)
    assert not phase.writes


@pytest.mark.parametrize("name", ["praxis", "postgres", "../other", "a" * 64])
def test_invalid_simulator_name_precedes_writes(phase, name):
    phase.args.stack["simulator"]["name"] = name
    with pytest.raises(ValueError, match="platform.sim.name"):
        provision(**vars(phase.args))
    assert not phase.writes


def test_cli_provisions_via_shared_command_and_second_prepare_recreates_the_gateway(
    phase, monkeypatch
):
    args = vars(phase.args)
    args["stack"]["simulator"]["name"] = "alt-sim"
    monkeypatch.setattr(cli, "selected_inputs", lambda *_: args)
    monkeypatch.setattr(cli.config, "project", SimpleNamespace(get_config=lambda _: "provision"))
    cli.prepare.callback.__wrapped__(None, None)
    assert phase.writes.index(("Deployment", "postgres")) < phase.writes.index(
        ("Deployment", "alt-sim")
    )
    assert phase.writes.index(("Service", "alt-sim")) < phase.writes.index(("Deployment", "praxis"))
    phase.writes.clear()
    phase.deletes.clear()
    cli.prepare.callback.__wrapped__(None, None)
    assert phase.writes == [("Deployment", "praxis")]
    assert phase.deletes == [("Deployment", "praxis")]


@pytest.mark.parametrize("pod_name", ["postgres", "another-consumer"])
def test_existing_pvc_consumer_stops_provision_before_writes(phase, pod_name):
    ns = phase.args.namespace
    phase.objects["Namespace", ns] = {"metadata": {"name": ns}}
    phase.objects["Pod", pod_name] = {
        "metadata": {"name": pod_name, "deletionTimestamp": "today"},
        "spec": {
            "volumes": [{"name": "v", "persistentVolumeClaim": {"claimName": "postgres-data"}}]
        },
    }
    with pytest.raises(ValueError, match="use reuse"):
        provision(**vars(phase.args))
    assert not phase.writes


@pytest.mark.parametrize("owner_marker", ["ownerReferences", "annotations"])
def test_gateway_retry_keeps_service_and_certificate(phase, monkeypatch, owner_marker):
    settings = vars(phase.args)
    create = gateway.create

    def interrupted(obj, *, artifact_dir):
        if obj["kind"] == "Deployment":
            raise RuntimeError("interrupted")
        create(obj, artifact_dir=artifact_dir)

    with monkeypatch.context() as fault:
        fault.setattr(gateway, "create", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            gateway.run(**settings)
    assert phase.writes == [("Service", "praxis")]
    service = phase.objects["Service", "praxis"]
    service["metadata"]["uid"] = "service-uid"
    metadata = (
        {owner_marker: [{"kind": "Service", "uid": "service-uid"}]}
        if owner_marker == "ownerReferences"
        else {owner_marker: {"service.beta.openshift.io/originating-service-uid": "service-uid"}}
    )
    cert = phase.objects["Secret", "praxis-serving-cert"] = {"metadata": metadata}
    phase.writes.clear()
    phase.deletes.clear()
    gateway.run(**settings)
    assert phase.writes == [("Deployment", "praxis")]
    deployment = phase.objects["Deployment", "praxis"]
    phase.writes.clear()
    phase.deletes.clear()
    gateway.run(**settings)
    # The Service and its certificate are kept, the gateway Deployment is recreated.
    assert phase.writes == [("Deployment", "praxis")]
    assert phase.deletes == [("Deployment", "praxis")]
    assert phase.objects["Service", "praxis"] is service
    assert phase.objects["Secret", "praxis-serving-cert"] is cert
    assert phase.objects["Deployment", "praxis"] is not deployment


@pytest.mark.parametrize("conflict", ["foreign_deployment", "foreign_cert", "orphan_cert"])
@pytest.mark.parametrize("entrypoint", [gateway.run, main.run])
def test_gateway_conflict_precedes_writes(phase, conflict, entrypoint):
    settings = vars(phase.args)
    if conflict == "foreign_deployment":
        phase.objects["Deployment", "praxis"] = {"metadata": {"labels": {}}}
        error = "not owned"
    else:
        if conflict != "orphan_cert":
            service = next(
                obj
                for obj in main.render_stack(**settings)
                if obj["kind"] == "Service" and obj["metadata"]["name"] == "praxis"
            )
            phase.objects["Service", "praxis"] = service
            service["metadata"]["uid"] = "praxis-uid"
        phase.objects["Secret", "praxis-serving-cert"] = {
            "metadata": {"ownerReferences": [{"kind": "Service", "uid": "other-uid"}]}
        }
        error = "does not belong"
    with pytest.raises(ValueError, match=error):
        entrypoint(**settings)
    assert not phase.writes


@pytest.mark.parametrize("kind", ["Service", "Deployment"])
@pytest.mark.parametrize("entrypoint", [gateway.run, provision])
def test_gateway_drift_is_rewritten_from_the_reviewed_manifest(phase, entrypoint, kind):
    settings = vars(phase.args)
    provision(**settings)
    key = (kind, "praxis")
    live = phase.objects[key]
    if kind == "Service":
        live["spec"]["ports"][0]["port"] = 8443
    else:
        live["spec"]["template"]["spec"]["containers"][0]["image"] = "example.org/other:tag"
    phase.writes.clear()
    phase.deletes.clear()
    entrypoint(**settings)
    # A drifted object is rewritten; the gateway Deployment is recreated regardless.
    expected = [key] if kind == "Deployment" else [("Service", "praxis"), ("Deployment", "praxis")]
    assert phase.deletes == expected
    assert phase.writes == expected
    preview = main.render_stack(**settings)
    assert phase.objects[key] == next(
        obj for obj in preview if (obj["kind"], obj["metadata"]["name"]) == key
    )


@pytest.mark.parametrize("kind", ["Service", "Deployment"])
@pytest.mark.parametrize("outcome", ["match", "not owned", "differs", "terminating", "disappeared"])
def test_gateway_concurrent_creation(phase, monkeypatch, kind, outcome):
    oc = resources.oc
    key = (kind, "praxis")
    attempts = []

    def race(*cmd, **opts):
        if "input_text" not in opts:
            return oc(*cmd, **opts)
        obj = json.loads(opts["input_text"])
        if obj["kind"] != kind:
            return oc(*cmd, **opts)
        attempts.append(cmd[0])
        if attempts.count("create") > 1:
            # The rewrite after the lost race goes through.
            return oc(*cmd, **opts)
        obj["metadata"]["uid"] = "winner"
        if outcome == "not owned":
            obj["metadata"]["labels"] = {}
        elif outcome == "differs":
            obj["spec"] = {}
        elif outcome == "terminating":
            obj["metadata"]["deletionTimestamp"] = "today"
        if outcome != "disappeared":
            phase.objects[key] = obj
        raise CalledProcessError(
            1, cmd, stderr="Warning: test\nError from server (AlreadyExists): ..."
        )

    monkeypatch.setattr(resources, "oc", race)
    if outcome == "match":
        gateway.run(**vars(phase.args))
        if kind == "Service":
            # The concurrent creator's Service carries the reviewed manifest and is kept.
            assert phase.objects[key]["metadata"]["uid"] == "winner"
            assert phase.writes == [("Deployment", "praxis")]
            assert attempts == ["create"]
        else:
            # The gateway Deployment is recreated even when the winner matches.
            preview = main.render_stack(**vars(phase.args))
            assert phase.objects[key] == next(
                obj for obj in preview if (obj["kind"], obj["metadata"]["name"]) == key
            )
            assert phase.deletes == [key]
            assert phase.writes == [("Service", "praxis"), key]
            assert attempts == ["create", "create"]
    elif outcome == "differs":
        gateway.run(**vars(phase.args))
        preview = main.render_stack(**vars(phase.args))
        assert phase.objects[key] == next(
            obj for obj in preview if (obj["kind"], obj["metadata"]["name"]) == key
        )
        assert phase.deletes == [key]
        assert attempts == ["create", "create"]
    else:
        error = RuntimeError if outcome == "disappeared" else ValueError
        with pytest.raises(error, match=outcome):
            gateway.run(**vars(phase.args))
        assert phase.writes == ([] if kind == "Service" else [("Service", "praxis")])
        assert attempts == ["create"]


def test_concurrent_service_rechecks_serving_certificate(phase, monkeypatch):
    def race(*cmd, **opts):
        service = json.loads(opts["input_text"])
        service["metadata"]["uid"] = "winner"
        phase.objects["Service", "praxis"] = service
        phase.objects["Secret", "praxis-serving-cert"] = {
            "metadata": {"ownerReferences": [{"kind": "Service", "uid": "other"}]}
        }
        raise CalledProcessError(1, cmd, stderr="Error from server (AlreadyExists): ...")

    monkeypatch.setattr(resources, "oc", race)
    with pytest.raises(ValueError, match="does not belong"):
        gateway.run(**vars(phase.args))
    assert not phase.writes


def test_gateway_does_not_mask_other_create_errors(phase, monkeypatch):
    denied = CalledProcessError(1, "oc", stderr="Error from server (Forbidden): (AlreadyExists)")
    monkeypatch.setattr(resources, "oc", Mock(side_effect=denied))
    with pytest.raises(CalledProcessError) as failure:
        gateway.run(**vars(phase.args))
    assert failure.value is denied


def test_public_manifests_use_the_task_artifact_dir(phase, tmp_path):
    other = tmp_path / "other-run"
    with env.TempArtifactDir(other):
        provision(**vars(phase.args))

    src = tmp_path / "src"
    assert (src / "namespace-praxis-multi-turn.yaml").is_file()
    assert (src / "persistentvolumeclaim-postgres-data.yaml").is_file()
    assert (src / "configmap-praxis-file-policy.yaml").is_file()
    assert (src / "service-praxis.yaml").is_file()
    assert (src / "deployment-praxis.yaml").is_file()
    assert not (other / "src").exists()


def test_gateway_records_both_manifest_kinds_before_create_failure(phase, monkeypatch, tmp_path):
    oc = resources.oc

    def reject_deployment(*cmd, **opts):
        obj = json.loads(opts["input_text"])
        if obj["kind"] == "Deployment":
            assert yaml.safe_load((tmp_path / "src/deployment-praxis.yaml").read_text()) == obj
            raise RuntimeError("admission denied")
        return oc(*cmd, **opts)

    monkeypatch.setattr(resources, "oc", reject_deployment)
    with pytest.raises(RuntimeError, match="admission denied"):
        gateway.run(**vars(phase.args))
    service = yaml.safe_load((tmp_path / "src/service-praxis.yaml").read_text())
    assert service == phase.objects["Service", "praxis"]


@pytest.mark.usefixtures("praxis_tasks")
def test_dependency_tasks_create_once_and_keep_credentials_out_of_artifacts(
    phase, monkeypatch, tmp_path
):
    from projects.core.dsl import execute_tasks

    monkeypatch.setattr(main, "execute_tasks", execute_tasks)
    # Forge records the environment. Isolate this run from the developer's session.
    monkeypatch.setattr("os.environ", {"ARTIFACT_DIR": str(tmp_path)})
    first = main.run(**vars(phase.args))
    assert ("Secret", "praxis-file-client") in phase.writes
    assert ("Service", "praxis") not in phase.writes
    assert ("Deployment", "praxis") not in phase.writes
    phase.writes.clear()
    retry = main.run(**vars(phase.args))
    assert not phase.writes
    assert not list((retry.artifact_dir / "src").glob("*.yaml"))
    saved = {
        p.stem: yaml.safe_load(p.read_text()) for p in (first.artifact_dir / "src").glob("*.yaml")
    }
    assert saved == {
        f"{kind.lower()}-{name}": obj
        for (kind, name), obj in phase.objects.items()
        if kind != "Secret"
    }
    artifacts = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    for (kind, _), obj in phase.objects.items():
        if kind == "Secret":
            for encoded in obj["data"].values():
                assert encoded.encode() not in artifacts
                assert base64.b64decode(encoded) not in artifacts


def test_retained_policy_accepts_old_layout_but_rewrites_policy_drift(phase):
    settings = vars(phase.args)
    key = ("ConfigMap", "praxis-file-policy")
    entry = "api-key-policy.yaml"
    provision(**settings)
    data = phase.objects[key]["data"]
    original = yaml.safe_load(data[entry])
    legacy = yaml.safe_dump(original, sort_keys=False, default_flow_style=None)
    assert legacy != data[entry]
    data[entry] = legacy
    phase.writes.clear()
    phase.deletes.clear()
    provision(**settings)
    assert (
        phase.writes == [("Deployment", "praxis")] and phase.objects[key]["data"][entry] == legacy
    )
    assert phase.deletes == [("Deployment", "praxis")]

    phase.objects[key]["data"][entry] = "broken: ["
    phase.writes.clear()
    with pytest.raises(ValueError, match="policy"):
        provision(**settings)
    assert not phase.writes

    for drifted_policy in (
        legacy.replace("Authorization", "X-Other"),
        legacy + "global: {}\n",
    ):
        phase.objects[key]["data"][entry] = drifted_policy
        phase.writes.clear()
        phase.deletes.clear()
        provision(**settings)
        assert phase.deletes == [key, ("Deployment", "praxis")]
        assert phase.writes == [key, ("Deployment", "praxis")]
        preview = main.render_stack(**settings)
        assert phase.objects[key] == next(
            obj for obj in preview if obj["metadata"]["name"] == key[1]
        )
