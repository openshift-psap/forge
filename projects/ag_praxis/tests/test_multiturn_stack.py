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
    stack = defaults["stack"]
    stack["praxis"]["image"] = "example.org/praxis:test"
    stack["postgres"]["storage"]["class"] = "local-pg"
    stack["results"]["storage"]["class"] = "local-results"
    stack["simulator"] = {
        "image": "example.org/sim@sha256:" + "a" * 64,
        "inter_token_latency": "30ms",
    }
    args = SimpleNamespace(
        namespace=defaults["namespace"], connection=defaults["connection"], stack=defaults["stack"]
    )
    objects, writes, classes = {}, [], []
    from_files = []

    def get(kind, *, name, namespace, ignore_not_found, handled_secretly):
        assert ignore_not_found and handled_secretly == (kind == "Secret")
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
    return SimpleNamespace(
        args=args, objects=objects, writes=writes, classes=classes, from_files=from_files
    )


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
    main._provision(**vars(phase.args))
    assert not phase.writes and not phase.classes and not phase.from_files


def test_collision_at_last_deployment_prevents_any_write(phase):
    phase.objects["Deployment", "praxis"] = {"metadata": {"name": "praxis"}}
    with pytest.raises(ValueError, match="not owned"):
        main._provision(**vars(phase.args))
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


@pytest.mark.parametrize("latency", [True, 15, "-1ms", "msms", "15"])
def test_invalid_latency_fails_before_writes(phase, latency):
    phase.args.lifecycle = "provision"
    phase.args.stack["simulator"]["inter_token_latency"] = latency
    with pytest.raises(ValueError, match="nonnegative duration"):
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


def test_provision_uses_selected_gateway_image(phase):
    image = "example.org/team/praxis:new-build"
    phase.args.stack["praxis"]["image"] = image
    main._provision(**vars(phase.args))
    gateway = phase.objects["Deployment", "praxis"]["spec"]["template"]["spec"]["containers"][0]
    assert gateway["image"] == image
