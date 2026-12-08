"""Exercise provisioning, retries and operator-provided storage without a cluster."""

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.ag_praxis.toolbox.multiturn_stack import main


@pytest.fixture
def phase(monkeypatch):
    config = Path(__file__).parents[1] / "orchestration/config.d/multiturn.yaml"
    defaults = yaml.safe_load(config.read_text())
    defaults["stack"].update(
        praxis_node="worker-a",
        simulator_node="worker-b",
        praxis_image="example.org/praxis:test",
        postgres_storage_class="local-pg",
        results_storage_class="local-results",
    )
    args = SimpleNamespace(
        namespace=defaults["namespace"], connection=defaults["connection"], stack=defaults["stack"]
    )
    args.stack["pull_secret"] = None
    objects, writes, classes = {}, [], []

    def get(kind, *, name, namespace, ignore_not_found, handled_secretly):
        assert ignore_not_found and handled_secretly == (kind == "Secret")
        return objects.get((kind, name))

    def oc(*cmd, **opts):
        if cmd[0] == "create":
            obj = json.loads(opts["input_text"])
            key = (obj["kind"], obj["metadata"]["name"])
            assert opts["handled_secretly"] == (key[0] == "Secret")
            assert key not in objects
            writes.append(key)
            objects[key] = obj
        elif cmd[:2] == ("get", "storageclass"):
            classes.append(cmd[2])
        else:
            assert cmd[0] in ("rollout", "wait")

    monkeypatch.setattr(main, "oc", oc)
    monkeypatch.setattr(main, "oc_get_json", get)
    return SimpleNamespace(args=args, objects=objects, writes=writes, classes=classes)


def test_reuse_only_invokes_readiness(phase, monkeypatch):
    args = phase.args
    args.lifecycle = "reuse"
    verify = Mock()
    monkeypatch.setattr(main, "verify_stack", verify)
    args.namespace = "another-benchmark"
    message = main.prepare_application.__wrapped__(args, {})
    assert message == "Verified standalone Praxis at https://praxis.another-benchmark.svc:8080"
    verify.assert_called_once_with(args.namespace, args.connection, args.stack)
    assert not phase.writes and not phase.classes


def test_provision_retry_preserves_credentials_and_does_not_read_classes(phase):
    main._provision(**vars(phase.args))
    assert set(phase.classes) == {"local-pg", "local-results"}
    secret = phase.objects["Secret", "praxis-file-client"]
    token = base64.b64decode(secret["data"]["token"])
    hashed = phase.objects["Secret", "praxis-file-directory"]["data"]["api-keys.yaml"]
    directory = json.loads(base64.b64decode(hashed))
    assert directory["keys"][0]["hash"] == "sha256:" + hashlib.sha256(token).hexdigest()
    assert phase.writes.index(("ConfigMap", "praxis-file-policy")) < phase.writes.index(
        ("Deployment", "praxis")
    )
    phase.classes.clear()
    phase.writes.clear()
    main._provision(**vars(phase.args))
    assert not phase.writes and not phase.classes


def test_collision_at_last_deployment_prevents_any_write(phase):
    phase.objects["Deployment", "praxis"] = {"metadata": {"name": "praxis"}}
    with pytest.raises(ValueError, match="not owned"):
        main._provision(**vars(phase.args))
    assert not phase.writes


@pytest.mark.parametrize("storage_class", ["other-operator-class", None])
def test_external_postgres_and_class_backed_results(phase, storage_class):
    args = vars(phase.args)
    args["stack"]["postgres_storage_class"] = None
    public = main.render_stack(**args)
    assert ("PersistentVolumeClaim", "postgres-data") not in [
        (o["kind"], o["metadata"]["name"]) for o in public
    ]
    with pytest.raises(ValueError, match="Operator-provided PVC/postgres-data"):
        main._provision(**args)
    assert not phase.writes and not phase.classes
    claim = next(main._claims(**args))
    claim["spec"]["storageClassName"] = storage_class
    claim["spec"]["resources"]["requests"]["storage"] = "128Gi"
    phase.objects["PersistentVolumeClaim", "postgres-data"] = claim
    main._provision(**args)
    assert phase.classes == ["local-results"]
    assert ("PersistentVolumeClaim", "postgres-data") not in phase.writes
    assert ("PersistentVolumeClaim", "benchmark-results") in phase.writes


def test_incomplete_secret_stage_retries_with_same_token(phase, monkeypatch):
    create = main._create

    def interrupted(obj):
        if obj["metadata"]["name"] == main.DIRECTORY:
            raise RuntimeError("interrupted")
        create(obj)

    with monkeypatch.context() as temporary:
        temporary.setattr(main, "_create", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            main._provision(**vars(phase.args))
    client = phase.objects["Secret", "praxis-file-client"]
    main._provision(**vars(phase.args))
    assert phase.objects["Secret", "praxis-file-client"] is client
    assert phase.writes.count(("Secret", "praxis-file-client")) == 1


def test_running_application_never_rotates_a_lost_secret(phase):
    main._provision(**vars(phase.args))
    del phase.objects["Secret", "praxis-db"]
    phase.writes.clear()
    with pytest.raises(ValueError, match="Recover the missing PostgreSQL Secret"):
        main._provision(**vars(phase.args))
    assert not phase.writes


@pytest.mark.parametrize("latency", [True, -1, "30ms"])
def test_invalid_latency_fails_before_writes(phase, latency):
    phase.args.lifecycle = "provision"
    phase.args.stack["simulator_itl_ms"] = latency
    with pytest.raises(ValueError, match="nonnegative integer"):
        main.prepare_application.__wrapped__(phase.args, {})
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


def test_provision_creates_custom_gateway_and_rejects_image_conflict_before_writes(phase, tmp_path):
    import shutil

    stack = phase.args.stack
    directory = tmp_path / "templates"
    shutil.copytree(Path(main.__file__).with_name("templates"), directory)
    stack.update(templates_dir=str(directory), praxis_image="example.org/team/praxis:new-build")
    path = directory / "praxis.yaml.j2"
    custom = path.read_text().replace("memory: 2Gi", "memory: 3Gi")
    path.write_text(custom.replace("{{ stack.praxis_image | tojson }}", "example.org/ignored:old"))
    with pytest.raises(ValueError, match="configured image"):
        main._provision(**vars(phase.args))
    assert not phase.writes
    path.write_text(custom.replace("port: {{ praxis_port }}", "port: 9443"))
    with pytest.raises(ValueError, match="Service/praxis must expose port 8080"):
        main._provision(**vars(phase.args))
    assert not phase.writes
    path.write_text(custom)
    main._provision(**vars(phase.args))
    gateway = phase.objects["Deployment", "praxis"]["spec"]["template"]["spec"]["containers"][0]
    assert gateway["image"] == stack["praxis_image"]
    assert gateway["resources"]["limits"]["memory"] == "3Gi"
