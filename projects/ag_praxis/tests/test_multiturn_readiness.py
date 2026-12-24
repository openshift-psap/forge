"""Check the Phase 1 endpoint and mounted authentication contract without a cluster."""

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.templates import render_group
from projects.ag_praxis.toolbox.praxis_standalone.verify_praxis import main as readiness
from projects.cluster.toolbox.deploy_postgres import POSTGRES_PORT


@pytest.fixture(params=["postgres", "postgres-847bd9c-abcde"])
def deployment(monkeypatch, request):
    project = Path(__file__).parents[1]
    defaults = yaml.safe_load((project / "orchestration/config.d/multiturn.yaml").read_text())
    stack = defaults["stack"]
    stack["praxis"]["image"] = "example.org/praxis:test"
    stack["postgres"]["storage"]["class"] = "local-pg"
    stack["results"]["storage"]["class"] = "local-results"
    stack["simulator"] = {
        "name": "alt-sim",
        "image": "example.org/sim@sha256:" + "a" * 64,
        "inter_token_latency": "30ms",
    }
    namespace = "custom-praxis"
    defaults["connection"]["ca_configmap"] = "custom-service-ca"
    inputs = {
        "namespace": namespace,
        "connection": defaults["connection"],
        "stack": defaults["stack"],
    }
    objects, mounts = {}, {}
    for stage in ["postgres", "simulator", "file-auth", "praxis"]:
        for obj in render_group(stage, **inputs):
            name, kind = obj["metadata"]["name"], obj["kind"].lower()
            objects[kind, name] = obj
            mounts.update(obj.get("data", {}))
    for service, container in [("postgres", "postgres"), ("praxis", "praxis"), ("alt-sim", "sim")]:
        name = request.param if service == "postgres" else service + "-pod"
        pod = objects["deployment", service]["spec"]["template"]
        if service == "postgres" and name == "postgres":
            del objects["deployment", service]
        pod["kind"] = "Pod"
        pod["metadata"].update(name=name, uid="uid-" + name)
        node = {"postgres": "worker-a", "praxis": "worker-b", "alt-sim": "worker-c"}[service]
        pod["spec"]["nodeName"] = node
        spec = next(c for c in pod["spec"]["containers"] if c["name"] == container)
        pinned = spec["image"]
        # h35 sim and h33 Postgres in MNO requested :latest and ran the pinned digests.
        if container in ("sim", "postgres"):
            spec["image"] = pinned.split("@")[0] + ":latest"
        pod["status"] = {
            "containerStatuses": [{"name": container, "ready": True, "imageID": pinned}]
        }
        objects["pod", name] = pod
        port = objects["service", service]["spec"]["ports"][0]["port"]
        objects["endpointslices", service] = {
            "items": [
                {
                    "ports": [{"port": port}],
                    "endpoints": [
                        {
                            "conditions": {"ready": True},
                            "nodeName": node,
                            "targetRef": {"kind": "Pod", "name": name, "uid": "uid-" + name},
                        }
                    ],
                }
            ]
        }

    token = "synthetic-benchmark-unit-key"
    digest = hashlib.sha256(token.encode()).hexdigest()
    mounts["api-keys.yaml"] = yaml.safe_dump(
        {
            "keys": [
                {"hash": "sha256:" + digest, "username": "bench", "groups": ["praxis-benchmark"]}
            ]
        }
    )
    objects["secret", "praxis-file-client"] = {
        "data": {"token": base64.b64encode(token.encode()).decode()}
    }
    objects["configmap", "custom-service-ca"]["data"] = {"service-ca.crt": "unit-test CA"}
    objects["pvc", "postgres-data"] = {
        "metadata": {"name": "postgres-data"},
        "status": {"phase": "Bound"},
    }
    objects["pvc", "benchmark-results"] = {"status": {"phase": "Pending"}}

    def get(kind, *, name=None, namespace, selector=None, handled_secretly=False):
        assert namespace == inputs["namespace"]
        if kind == "secret":
            assert handled_secretly
        if kind == "endpointslices":
            assert selector.startswith("kubernetes.io/service-name=")
            name = selector.split("=")[1]
        return objects[kind, name]

    def exec_read(*args, handled_secretly, input_text=None):
        assert handled_secretly
        if "cat" in args:
            return SimpleNamespace(stdout=mounts[Path(args[-1]).name])
        assert "pod/" + request.param in args and args[-1] == f"postgres.{namespace}.svc"
        assert f"-p {POSTGRES_PORT} " in args[args.index("-ec") + 1]
        assert f"postgres.{namespace}.svc:{POSTGRES_PORT}/praxis" in mounts["praxis.yaml"]
        assert input_text.lstrip().startswith("SELECT")
        assert any(
            "default_transaction_read_only=on" in a and "PGSSLMODE=verify-full" in a for a in args
        )
        return SimpleNamespace(stdout="t\n")

    def execute(values):
        args, ctx = SimpleNamespace(**values), SimpleNamespace()
        for task in vars(readiness).values():
            if getattr(task, "is_dsl_task", False) is True:
                task.__wrapped__(args, ctx)
        return ctx

    monkeypatch.setattr(readiness, "execute_tasks", execute)
    monkeypatch.setattr(readiness, "oc", exec_read)
    monkeypatch.setattr(readiness, "oc_get_json", get)
    return SimpleNamespace(
        inputs=inputs,
        objects=objects,
        mounts=mounts,
        token=token,
        digest=digest,
        pg_name=request.param,
    )


def test_ready_endpoints_allow_verified_runtime_digests(deployment):
    readiness.run(**deployment.inputs)


@pytest.mark.parametrize(
    "drift", ["unready", "image", "slice", "policy", "malformed", "key", "ca_field", "token_field"]
)
def test_readiness_rejects_drift_without_exposing_secrets(deployment, drift, caplog):
    run = deployment
    if drift == "unready":
        run.objects["pod", "alt-sim-pod"]["status"]["containerStatuses"][0]["ready"] = False
    elif drift == "image":
        run.objects["pod", "alt-sim-pod"]["status"]["containerStatuses"][0]["imageID"] = "stale"
    elif drift == "slice":
        run.objects["endpointslices", "praxis"]["items"][0]["endpoints"][0]["targetRef"]["uid"] = (
            "stale"
        )
    elif drift == "ca_field":
        run.objects["configmap", "custom-service-ca"]["data"] = {"ca.crt": "unit-test CA"}
    elif drift == "token_field":
        data = run.objects["secret", "praxis-file-client"]["data"]
        data["other"] = data.pop("token")
    elif drift == "policy":
        run.mounts["api-key-policy.yaml"] = yaml.safe_dump({"incorrect_policy": run.token})
    elif drift == "malformed":
        run.mounts["api-key-policy.yaml"] = f"[broken: [\n{run.token}"
    else:
        run.mounts["api-keys.yaml"] = yaml.safe_dump({"keys": [{"hash": "sha256:wrong"}]})
    with pytest.raises(ValueError) as failure:
        readiness.run(**run.inputs)
    for private in (run.token, run.digest, base64.b64encode(run.token.encode()).decode()):
        assert private not in str(failure.value) + caplog.text


def test_fresh_postgres_volume_rejects_foreign_data_and_allows_own_restart(deployment, tmp_path):
    init = deployment.objects["pod", deployment.pg_name]["spec"]["initContainers"][0]
    assert init["env"][0]["valueFrom"]["secretKeyRef"] == {"name": "praxis-db", "key": "instance"}
    assert {"name": "data", "mountPath": "/data"} in init["volumeMounts"]
    data, signed, private = (tmp_path / p for p in ("data", "signed", "private"))
    for path in (data, signed, private):
        path.mkdir()
    (signed / "tls.key").write_text("fixture")
    (signed / "tls.crt").write_text("fixture")
    (data / "lost+found").mkdir()
    command = (
        init["args"][0]
        .replace("/data", "data")
        .replace("/signed", "signed")
        .replace("/private/", "private/")
    )

    def start(instance):
        return subprocess.run(
            ["sh", "-ec", command],
            cwd=tmp_path,
            env={"FORGE_DB_INSTANCE": instance},
            capture_output=True,
        )

    (data / "previous-data").write_text("keep")
    assert start("first").returncode != 0
    assert (data / "previous-data").read_text() == "keep"
    (data / "previous-data").unlink()
    assert start("first").returncode == 0
    (data / "userdata").mkdir()
    assert start("first").returncode == 0
    assert start("second").returncode != 0
    assert (data / ".forge-praxis-instance").read_text().strip() == "first"


def test_new_latency_is_rendered_and_reuse_reports_drift(deployment):
    inputs = deployment.inputs
    inputs["stack"]["simulator"]["inter_token_latency"] = "15ms"
    manifest, _ = render_group("simulator", **inputs)
    desired = manifest["spec"]["template"]["spec"]["containers"][0]["args"]
    assert "--inter-token-latency=15ms" in desired
    with pytest.raises(ValueError, match="15ms"):
        readiness.run(**inputs)
    deployment.objects["pod", "alt-sim-pod"]["spec"]["containers"][0]["args"] = desired
    readiness.run(**inputs)


@pytest.fixture
def fixture_oc(deployment, tmp_path):
    """Emulate reads. Any cluster mutation during reuse fails the subprocess."""
    run = deployment
    oc = tmp_path / "oc"
    oc.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "a = sys.argv[1:]\n"
        "objects, mounts = json.loads(Path(__file__).with_name('fixture').read_text())\n"
        "if a[0] == 'get':\n"
        "    kind = a[1]\n"
        "    name = a[a.index('-l')+1].split('=')[1] if '-l' in a else a[2]\n"
        "    print(json.dumps(objects[kind + '/' + name]))\n"
        "elif a[0] == 'exec' and 'cat' in a:\n"
        "    print(mounts[Path(a[-1]).name])\n"
        f"elif a[0] == 'exec' and 'pod/{run.pg_name}' in a and sys.stdin.read().startswith('SELECT'):\n"
        "    print('f' if Path(__file__).with_name('sql-fails').exists() else 't')\n"
        "else:\n"
        "    sys.exit(2)\n"
    )
    oc.chmod(0o700)
    (tmp_path / "fixture").write_text(
        json.dumps([{"/".join(k): v for k, v in run.objects.items()}, run.mounts])
    )
    return {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}:{os.defpath}",
        "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
        "ARTIFACT_DIR": str(tmp_path / "artifacts"),
    }


def test_cli_prepare_cleanup_prepare_retains_fixture_and_keeps_credentials_out_of_artifacts(
    deployment, tmp_path, fixture_oc
):
    run = deployment
    meta = tmp_path / "artifacts/000__ci_metadata"
    meta.mkdir(parents=True)
    (meta / "variable_overrides.yaml").write_text(
        yaml.safe_dump(
            {
                "multiturn.stack.praxis.image": run.inputs["stack"]["praxis"]["image"],
                "platform.sim.name": run.inputs["stack"]["simulator"]["name"],
                "platform.sim.image": run.inputs["stack"]["simulator"]["image"],
                "multiturn.namespace": run.inputs["namespace"],
                "multiturn.connection.ca_configmap": run.inputs["connection"]["ca_configmap"],
                "multiturn.lifecycle": "reuse",
            }
        )
    )
    root = Path(__file__).resolve().parents[3]
    # The oc fixture only implements reads. All three CLI phases use the same objects.
    before = (tmp_path / "fixture").read_bytes()
    output = b""
    for index, action in enumerate(("prepare", "cleanup", "prepare")):
        directory = tmp_path / f"phase-{index}"
        metadata = directory / "000__ci_metadata"
        metadata.mkdir(parents=True)
        (metadata / "variable_overrides.yaml").write_bytes(
            (meta / "variable_overrides.yaml").read_bytes()
        )
        result = subprocess.run(
            [sys.executable, "-m", "projects.ag_praxis.orchestration.standalone_cli", action],
            cwd=root,
            env={**fixture_oc, "ARTIFACT_DIR": str(directory)},
            capture_output=True,
            check=True,
        )
        assert (
            yaml.safe_load((metadata / "exit_status.yaml").read_text())["records"][0]["category"]
            == "success"
        )
        assert (tmp_path / "fixture").read_bytes() == before
        output += (
            result.stdout
            + result.stderr
            + b"".join(p.read_bytes() for p in directory.rglob("*") if p.is_file())
        )
    for value in (run.token.encode(), run.digest.encode(), base64.b64encode(run.token.encode())):
        assert value not in output


def test_reuse_rejects_claim_mounted_outside_data_path(deployment):
    pod = deployment.objects["pod", deployment.pg_name]
    server = next(c for c in pod["spec"]["containers"] if c["name"] == "postgres")
    next(m for m in server["volumeMounts"] if m["name"] == "data")["mountPath"] = "/unrelated"
    with pytest.raises(ValueError, match="must mount PVC/postgres-data"):
        readiness.run(**deployment.inputs)


@pytest.mark.parametrize("failure", ["latency", "sql"])
def test_verify_toolbox_identifies_failed_task(deployment, tmp_path, fixture_oc, failure):
    settings = deployment.inputs
    if failure == "latency":
        settings["stack"]["simulator"]["inter_token_latency"] = "15ms"
        task, reason = "verify_simulator_model_and_latency", "--inter-token-latency=15ms"
    else:
        (tmp_path / "sql-fails").touch()
        task, reason = "verify_postgres_login_over_tls", "PostgreSQL 18 application login"
    result = subprocess.run(
        [
            sys.executable,
            "bin/run_toolbox",
            "ag_praxis",
            "verify-praxis",
            "--namespace",
            settings["namespace"],
            "--connection",
            json.dumps(settings["connection"]),
            "--stack",
            json.dumps(settings["stack"]),
        ],
        cwd=Path(__file__).resolve().parents[3],
        env=fixture_oc,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    logs = result.stdout + result.stderr
    assert f"TASK EXCEPTION: {task}" in logs and reason in logs, logs
    if failure == "latency":
        assert "SKIPPING TASK: verify_postgres_login_over_tls" in logs
    for path in (tmp_path / "artifacts").rglob("*"):
        if path.is_file():
            logs += path.read_text()
    for private in (
        deployment.token,
        deployment.digest,
        base64.b64encode(deployment.token.encode()).decode(),
    ):
        assert private not in logs
