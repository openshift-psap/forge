import base64
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.mlflow.toolbox import backends, infra, stack
from projects.mlflow.toolbox.cleanup_test_resources import main as cleanup
from projects.mlflow.toolbox.deploy_collector import main as collector_toolbox
from projects.mlflow.toolbox.deploy_mlflow import main as mlflow
from projects.mlflow.toolbox.deploy_pg import main as pg
from projects.mlflow.toolbox.deploy_seaweedfs import main as seaweedfs
from projects.mlflow.toolbox.install_platform import main as install
from projects.mlflow.toolbox.prepare_stack import main as prepare
from projects.rhoai.toolbox.apply_datasciencecluster import utils as dsc_utils


@pytest.fixture
def operator_repo(tmp_path):
    repo = tmp_path / "upstream"
    overlay = repo / install.OPERATOR["overlay"]
    overlay.mkdir(parents=True)
    (overlay / "kustomization.yaml").write_text("resources: []")
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "config"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "overlay",
        ],
        check=True,
    )
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    return repo.as_uri(), sha


def fake_oc(*command, **kwargs):
    if command[0] == "kustomize":
        config = yaml.safe_load((Path(command[1]) / "kustomization.yaml").read_text())
        assert config["resources"] == ["operator/config/overlays/openshift"]
        return SimpleNamespace(stdout=config["patches"][0]["patch"])


@pytest.mark.parametrize("mode", ["rhoai", "standalone"])
@pytest.mark.parametrize("replicas", [1, 2, 5])
def test_deploy(mode, replicas, tmp_path, monkeypatch, operator_repo):
    image = "quay.io/example/mlflow:test" if mode == "standalone" else ""
    args = SimpleNamespace(
        namespace="bench",
        mode=mode,
        replicas=replicas,
        workers=4,
        collector_replicas=3,
        collector_batch_size=64,
        collector_batch_timeout="250ms",
        collector_queue_size=2500,
        collector_image="example/collector:test",
        dsc="default-dsc",
        operator_repo_url=operator_repo[0],
        operator_repo_ref=install.OPERATOR["repo_ref"],
        operator_overlay=install.OPERATOR["overlay"],
        mlflow_image=image,
        operator_image="example/operator:test" if mode == "standalone" else "",
        postgresql_image="example/pg:test",
        postgres_exporter_image="example/exporter:test",
        storage_class="fast-ssd",
        postgresql_shared_buffers="256MB",
        postgresql_max_wal_size="2GB",
        postgresql_max_connections=200,
        postgresql_memory_request="4Gi",
        seaweedfs_image="example/s3:test",
        aws_cli_image="example/aws:test",
        artifact_dir=tmp_path,
    )
    ctx = SimpleNamespace()
    oc = Mock(side_effect=fake_oc)
    manifests = []
    for module in (prepare, pg, seaweedfs, collector_toolbox, mlflow, stack):
        if hasattr(module, "oc"):
            monkeypatch.setattr(module, "oc", oc)
        if hasattr(module, "oc_get_json"):
            monkeypatch.setattr(module, "oc_get_json", lambda *a, **kw: None)
        if hasattr(module, "oc_apply"):
            monkeypatch.setattr(
                module, "oc_apply", lambda path, manifest: manifests.append(manifest)
            )
    monkeypatch.setattr(infra, "oc_get_json", lambda *a, **kw: None)
    monkeypatch.setattr(backends, "oc_apply", lambda path, manifest: manifests.append(manifest))
    monkeypatch.setattr(backends, "owned", lambda *args, **kwargs: None)
    monkeypatch.setattr(install, "oc", oc)
    monkeypatch.setattr(infra, "oc", oc)
    monkeypatch.setattr(install, "oc_get_json", lambda *a, **kw: None)
    install.validate_parameters(args, ctx)
    if mode == "rhoai":
        monkeypatch.setattr(install.wait_dsc, "run", Mock())

        def existing(kind, **kw):
            if kind == "datasciencecluster":
                return {
                    "items": [
                        {
                            "metadata": {"name": args.dsc},
                            "spec": {"components": {"kserve": {"managementState": "Managed"}}},
                        }
                    ]
                }
            return (
                {"kind": "CustomResourceDefinition"} if kw.get("name") == install.DSC_CRD else None
            )

        monkeypatch.setattr(install, "oc_get_json", existing)
        monkeypatch.setattr(infra, "oc_get_json", existing)
    install.prepare_operator(args, ctx)
    install.wait_for_rhoai_release(args, ctx)
    install.apply_standalone(args, ctx)
    if mode == "rhoai":
        install.wait_dsc.run.assert_called_once_with(
            datasciencecluster_name=args.dsc, namespace=ctx.applications
        )
        assert yaml.safe_load(oc.call_args.args[-1]) == {
            "spec": {"components": {"mlflowoperator": {"managementState": "Managed"}}}
        }
        assert oc.call_args.args[:3] == ("patch", "datasciencecluster", "default-dsc")
    else:
        source = ctx.src_dir / "operator.yaml"
        oc.assert_called_with("apply", "--server-side", "-f", str(source))
        assert (ctx.src_dir / "operator-commit.txt").read_text().strip() == operator_repo[1]
        patch = yaml.safe_load(source.read_text())
        assert patch["metadata"]["name"] == install.CONTROLLER
        assert patch["spec"]["template"]["spec"]["containers"][0]["image"] == args.operator_image
    assert install.wait_for_operator(args, ctx)[0] is False
    assert not manifests
    assert not any(
        c.args[:2] == ("create", "namespace") and c.args[2] == "bench" for c in oc.call_args_list
    )

    ctx = SimpleNamespace()
    monkeypatch.setattr(
        prepare,
        "get_mlflow_deployment",
        lambda name: {"metadata": {"namespace": infra.APPLICATIONS[mode]}},
    )
    monkeypatch.setattr(backends, "oc_get_json", lambda kind, **kwargs: {"items": []})
    monkeypatch.setattr(backends, "deployment_ready", lambda *args, **kwargs: True)
    access = Mock()
    monkeypatch.setattr(prepare, "check_operator_access", access)
    prepare.validate_parameters(args, ctx)
    assert access.call_count == int(mode == "standalone")
    nodes = [
        {
            "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name}},
            "spec": {},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        for name in ["cordoned", "tainted", "worker-c", "worker-a", "worker-b"]
    ]
    nodes[0]["spec"]["unschedulable"] = True
    nodes[1]["spec"]["taints"] = [{"effect": "NoSchedule"}]
    monkeypatch.setattr(
        prepare, "oc_get_json", lambda kind, **kw: {"items": nodes} if kind == "nodes" else None
    )
    prepare.select_workers(args, ctx)
    prepare.ensure_namespace(args, ctx)
    prepare.grant_mlflow_access(args, ctx)
    prefix = "forge-" if mode == "standalone" else ""
    assert manifests.pop()["roleRef"]["name"] == prefix + "mlflow-operator-mlflow-integration"
    prepare.ensure_credentials(args, ctx)
    secrets = [c for c in oc.call_args_list if c.kwargs.get("handled_secretly")]
    assert len(secrets) == 4
    assert all(c.args == ("create", "-f", "-") for c in secrets)
    pg_args = SimpleNamespace(
        namespace=args.namespace,
        image=args.postgresql_image,
        exporter_image=args.postgres_exporter_image,
        storage_host=ctx.storage_host,
        storage_class=args.storage_class,
        shared_buffers=args.postgresql_shared_buffers,
        max_wal_size=args.postgresql_max_wal_size,
        max_connections=args.postgresql_max_connections,
        memory_request=args.postgresql_memory_request,
        artifact_dir=tmp_path,
    )
    seaweedfs_args = SimpleNamespace(
        namespace=args.namespace,
        applications=ctx.applications,
        image=args.seaweedfs_image,
        aws_cli_image=args.aws_cli_image,
        load_host=ctx.load_host,
        storage_class=args.storage_class,
        artifact_dir=tmp_path,
    )
    collector_args = SimpleNamespace(
        namespace=args.namespace,
        applications=ctx.applications,
        load_host=ctx.load_host,
        trace_endpoint=ctx.backend.trace_endpoint,
        image=args.collector_image,
        replicas=args.collector_replicas,
        batch_size=args.collector_batch_size,
        batch_timeout=args.collector_batch_timeout,
        queue_size=args.collector_queue_size,
        auth_enabled=ctx.backend.auth_enabled,
        tls_enabled=ctx.backend.metrics_tls,
        artifact_dir=tmp_path,
    )
    pg.apply_postgresql(pg_args, ctx)
    postgresql = next(
        manifest
        for manifest in manifests
        if manifest["kind"] == "Deployment" and manifest["metadata"]["name"] == "postgresql"
    )
    pg_container = postgresql["spec"]["template"]["spec"]["containers"][0]
    assert pg_container["resources"]["requests"]["memory"] == "4Gi"
    pg_env = {env["name"]: env["value"] for env in pg_container["env"]}
    assert pg_env["POSTGRESQL_LIBRARIES"] == "pg_stat_statements"
    assert pg_env["POSTGRESQL_SHARED_BUFFERS"] == "256MB"
    assert pg_env["POSTGRESQL_MAX_CONNECTIONS"] == "200"
    assert "POSTGRESQL_EXTRA_ARGS" not in pg_env
    pg_tuning = next(
        manifest
        for manifest in manifests
        if manifest["kind"] == "ConfigMap" and manifest["metadata"]["name"] == "postgresql-tuning"
    )
    assert "max_wal_size = '2GB'" in pg_tuning["data"]["tuning.conf"]
    assert {
        "name": "tuning",
        "mountPath": "/opt/app-root/src/postgresql-cfg",
        "readOnly": True,
    } in pg_container["volumeMounts"]
    seaweedfs.apply_seaweedfs(seaweedfs_args, ctx)
    claims = [manifest for manifest in manifests if manifest["kind"] == "PersistentVolumeClaim"]
    assert len(claims) == 2
    assert all(claim["spec"]["storageClassName"] == "fast-ssd" for claim in claims)
    collector_toolbox.apply_collector(collector_args, ctx)
    collector_config = yaml.safe_load(
        next(
            manifest
            for manifest in manifests
            if manifest["kind"] == "ConfigMap" and manifest["metadata"]["name"] == "collector"
        )["data"]["config.yaml"]
    )
    forwarded_headers = {
        header["key"] for header in collector_config["extensions"]["headers_setter"]["headers"]
    }
    assert collector_config["processors"]["batch"]["send_batch_size"] == 64
    assert collector_config["processors"]["batch"]["send_batch_max_size"] == 64
    assert collector_config["processors"]["batch"]["timeout"] == "250ms"
    assert collector_config["exporters"]["otlphttp"]["sending_queue"] == {
        "num_consumers": 24,
        "queue_size": 2500,
    }
    assert forwarded_headers == {
        "authorization",
        "x-mlflow-workspace",
        "x-mlflow-experiment-id",
    }
    assert collector_config["exporters"]["otlphttp"]["auth"] == {"authenticator": "headers_setter"}
    assert collector_config["service"]["extensions"] == ["headers_setter"]
    seaweedfs.create_bucket(seaweedfs_args, ctx)
    mlflow.apply_mlflow(args, ctx)
    assert ctx.src_dir == tmp_path / "src"
    assert [
        m["spec"]["template"]["spec"]["containers"][0]["image"]
        for m in manifests
        if m["kind"] in ("Job", "Deployment")
    ] == [args.postgresql_image, args.seaweedfs_image, args.collector_image, args.aws_cli_image]
    assert all(
        m["kind"] != "Secret" and m["metadata"]["namespace"] == "bench" for m in manifests[:-1]
    )
    assert {m["metadata"]["name"] for m in manifests if m["kind"] == "Deployment"} == {
        "postgresql",
        "seaweedfs",
        "collector",
    }
    collector = next(
        m for m in manifests if m["kind"] == "Deployment" and m["metadata"]["name"] == "collector"
    )
    assert collector["spec"]["replicas"] == args.collector_replicas
    assert collector["spec"]["template"]["spec"]["containers"][0]["readinessProbe"] == {
        "httpGet": {"path": "/metrics", "port": "metrics"}
    }
    assert manifests[-2]["kind"] == "Job"
    assert manifests[-2]["spec"]["template"]["spec"]["nodeSelector"] == {
        "kubernetes.io/hostname": "worker-b"
    }
    cr = manifests[-1]
    assert cr["kind"] == "MLflow" and "namespace" not in cr["metadata"]
    postgresql = next(
        m for m in manifests if m["kind"] == "Deployment" and m["metadata"]["name"] == "postgresql"
    )
    assert postgresql["spec"]["template"]["spec"]["containers"][0]["resources"] == {
        "requests": {"cpu": "4", "memory": args.postgresql_memory_request},
    }
    expected_hosts = {"postgresql": "worker-a", "seaweedfs": "worker-b"}
    for manifest in manifests:
        if manifest["kind"] == "Deployment":
            pod_spec = manifest["spec"]["template"]["spec"]
            if manifest["metadata"]["name"] == "collector":
                assert pod_spec["affinity"]["nodeAffinity"] == {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {
                                        "key": "kubernetes.io/hostname",
                                        "operator": "In",
                                        "values": ["worker-b"],
                                    }
                                ]
                            }
                        ]
                    }
                }
                assert pod_spec["topologySpreadConstraints"][0]["maxSkew"] == 1
            else:
                assert pod_spec["nodeSelector"] == {
                    "kubernetes.io/hostname": expected_hosts[manifest["metadata"]["name"]]
                }
    assert cr["spec"]["workers"] == 4
    config = yaml.safe_load(
        next(
            m
            for m in manifests
            if m["kind"] == "ConfigMap" and m["metadata"]["name"] == "collector"
        )["data"]["config.yaml"]
    )
    assert (
        config["exporters"]["otlphttp"]["traces_endpoint"]
        == f"https://mlflow.{ctx.applications}.svc:8443/mlflow/v1/traces"
    )
    assert cr["spec"]["replicas"] == replicas
    affinity = cr["spec"]["affinity"]
    terms = affinity["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][
        "nodeSelectorTerms"
    ]
    assert terms[0]["matchExpressions"][0]["values"] == ["worker-c"]
    # Only one worker is reserved for MLflow, so replica anti-affinity does not apply.
    assert "podAntiAffinity" not in affinity
    assert cr["spec"]["artifactsDestination"] == "s3://mlflow-benchmark/artifacts"
    assert cr["spec"].get("image", {}).get("image", "") == image
    assert ("image" in cr["spec"]) == bool(image)
    assert cr["metadata"]["labels"][infra.OWNER] == args.namespace


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"postgresql_shared_buffers": "128"}, "shared_buffers"),
        ({"postgresql_max_wal_size": "1 GB"}, "max_wal_size"),
        ({"postgresql_max_connections": 0}, "max_connections"),
        ({"postgresql_memory_request": "2GiB"}, "memory_request"),
    ],
)
def test_postgresql_tuning_validation(monkeypatch, overrides, message):
    pg_args = SimpleNamespace(
        namespace="bench",
        image="pg",
        storage_host="node-a",
        shared_buffers=overrides.get("postgresql_shared_buffers", "128MB"),
        max_wal_size=overrides.get("postgresql_max_wal_size", "1GB"),
        max_connections=overrides.get("postgresql_max_connections", 100),
        memory_request=overrides.get("postgresql_memory_request", "2Gi"),
    )
    with pytest.raises(ValueError, match=message):
        pg.validate_parameters(pg_args, SimpleNamespace())


def test_postgresql_tuning_verification(monkeypatch):
    args = SimpleNamespace(shared_buffers="16GB", max_wal_size="1GB", max_connections=300)
    ctx = SimpleNamespace(psql=["exec", "postgresql"])
    monkeypatch.setattr(
        pg,
        "oc",
        lambda *args, **kwargs: SimpleNamespace(stdout="17179869184|1073741824|300\n"),
    )
    assert pg.verify_tuning(args, ctx) == (
        "PostgreSQL shared buffers, WAL size and connection limit are active"
    )

    monkeypatch.setattr(
        pg,
        "oc",
        lambda *args, **kwargs: SimpleNamespace(stdout="17179869184|1073741824|100\n"),
    )
    assert pg.verify_tuning(args, ctx)[0] is False


def test_upstream_direct_deployment(tmp_path, monkeypatch):
    commit = "a" * 40
    args = SimpleNamespace(
        namespace="bench",
        mode="upstream",
        upstream_ref=commit,
        upstream_image="python:3.12-slim",
        mlflow_image="",
        postgresql_image="postgresql:test",
        seaweedfs_image="seaweedfs:test",
        aws_cli_image="aws-cli:test",
        collector_image="collector:test",
        artifact_dir=tmp_path,
        replicas=1,
        workers=4,
        collector_replicas=2,
        collector_batch_size=5,
        collector_batch_timeout="1s",
        collector_queue_size=1000,
    )
    monkeypatch.setattr(prepare, "oc_get_json", lambda *a, **kw: None)
    ctx = SimpleNamespace()
    prepare.validate_parameters(args, ctx)
    assert ctx.mode == "upstream" and ctx.applications == "bench"

    ctx.mlflow_workers = {"worker-a": "node-a"}
    ctx.storage_host = "node-a"
    ctx.load_host = "node-b"
    applied = []
    monkeypatch.setattr(backends, "oc_apply", lambda path, manifest: applied.append(manifest))
    mlflow.apply_mlflow(args, ctx)
    deployment, service = applied
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert deployment["kind"] == "Deployment"
    assert service["kind"] == "Service"
    assert container["image"] == args.upstream_image
    assert "${MLFLOW_GIT_REF}" in container["args"][0]
    assert (
        f'--allowed-hosts "mlflow.{args.namespace}.svc:5000,$POD_IP:5000"' in container["args"][0]
    )
    assert "--expose-prometheus /tmp/mlflow-prometheus" in container["args"][0]
    assert commit in deployment["metadata"]["labels"]["forge.openshift.io/mlflow-ref"]
    assert service["spec"]["ports"][0]["port"] == 5000
    env_values = {item["name"]: item.get("value") for item in container["env"]}
    assert env_values["MLFLOW_WORKERS"] == "4"
    pod_ip_env = next(item for item in container["env"] if item["name"] == "POD_IP")
    assert pod_ip_env["valueFrom"]["fieldRef"]["fieldPath"] == "status.podIP"
    assert container["startupProbe"] == {
        "httpGet": {"path": "/health", "port": "http"},
        "periodSeconds": 5,
        "timeoutSeconds": 3,
        "failureThreshold": 120,
    }
    collector_args = SimpleNamespace(
        namespace=args.namespace,
        applications=ctx.applications,
        load_host=ctx.load_host,
        trace_endpoint=ctx.backend.trace_endpoint,
        image=args.collector_image,
        replicas=args.collector_replicas,
        batch_size=args.collector_batch_size,
        batch_timeout=args.collector_batch_timeout,
        queue_size=args.collector_queue_size,
        auth_enabled=ctx.backend.auth_enabled,
        tls_enabled=ctx.backend.metrics_tls,
        artifact_dir=tmp_path,
    )
    monkeypatch.setattr(
        collector_toolbox, "oc_apply", lambda path, manifest: applied.append(manifest)
    )
    collector_toolbox.apply_collector(collector_args, ctx)
    collector_config = yaml.safe_load(
        next(
            manifest
            for manifest in applied
            if manifest["kind"] == "ConfigMap" and manifest["metadata"]["name"] == "collector"
        )["data"]["config.yaml"]
    )
    assert (
        collector_config["exporters"]["otlphttp"]["traces_endpoint"]
        == "http://mlflow.bench.svc:5000/v1/traces"
    )
    assert collector_config["processors"]["batch"] == {
        "metadata_keys": [
            "authorization",
            "x-mlflow-workspace",
            "x-mlflow-experiment-id",
        ],
        "send_batch_size": 5,
        "send_batch_max_size": 5,
        "timeout": "1s",
    }
    assert collector_config["extensions"]["headers_setter"]["headers"] == [
        {
            "action": "upsert",
            "key": "x-mlflow-experiment-id",
            "from_context": "x-mlflow-experiment-id",
        }
    ]
    assert collector_config["exporters"]["otlphttp"]["auth"] == {"authenticator": "headers_setter"}
    assert collector_config["service"]["extensions"] == ["headers_setter"]

    monkeypatch.setattr(backends, "deployment_ready", lambda *a, **kw: True)
    monkeypatch.setattr(
        backends,
        "oc_get_json",
        lambda *a, **kw: {
            "items": [
                {
                    "metadata": {"name": "mlflow-0"},
                    "spec": {"nodeName": "node-a"},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
            ]
        },
    )
    assert mlflow.wait_for_mlflow(args, ctx).startswith("http://mlflow.bench.svc:5000")


def test_retries_reuse_password_and_refuse_orphaned_volume(monkeypatch):
    oc = Mock()
    monkeypatch.setattr(stack, "oc", oc)
    secret = {
        "metadata": {"labels": {infra.OWNER: "bench"}},
        "data": {"key": base64.b64encode(b"existing")},
    }
    monkeypatch.setattr(infra, "oc_get_json", lambda *a, **kw: secret)
    assert stack.credentials("bench", "db", "bench", {"key": "new"}) == {"key": "existing"}
    monkeypatch.setattr(infra, "oc_get_json", lambda *a, **kw: None)
    monkeypatch.setattr(stack, "oc_get_json", lambda *a, **kw: {"kind": "PersistentVolumeClaim"})
    with pytest.raises(RuntimeError, match="existing volume"):
        stack.credentials("bench", "db", "bench", {}, claim="postgresql")
    oc.assert_not_called()


def test_cleanup_checks_ownership_and_deletes_in_order(monkeypatch):
    args = SimpleNamespace(namespace="bench")
    oc = Mock()
    monkeypatch.setattr(cleanup, "oc", oc)
    ctx = SimpleNamespace()
    project = {"metadata": {"labels": {}}}
    monkeypatch.setattr(cleanup, "oc_get_json", lambda *a, **kw: project)
    with pytest.raises(RuntimeError, match="unrelated namespace"):
        cleanup.check_ownership(args, ctx)
    project["metadata"]["labels"][infra.OWNER] = "rhoai"
    resource = {"metadata": {"labels": {}}}
    monkeypatch.setattr(infra, "oc_get_json", lambda *a, **kw: resource)
    with pytest.raises(RuntimeError, match="unrelated"):
        cleanup.check_ownership(args, ctx)
    oc.assert_not_called()
    resource["metadata"]["labels"][infra.OWNER] = "bench"
    cleanup.check_ownership(args, ctx)
    cleanup.delete_mlflow(args, ctx)
    assert cleanup.wait_for_mlflow_deletion(args, ctx)[0] is False
    monkeypatch.setattr(infra, "oc_get_json", lambda *a, **kw: None)
    assert isinstance(cleanup.wait_for_mlflow_deletion(args, ctx), str)
    cleanup.delete_storage(args, ctx)
    assert [c.args[1] for c in oc.call_args_list] == [
        f"{infra.CRD}/mlflow",
        "secret/forge-mlflow-db",
        "secret/forge-mlflow-s3",
        "namespace",
    ]


def test_wait_for_rollout_checks_generation_replicas_and_image(monkeypatch):
    deployment = {
        "metadata": {"generation": 2},
        "spec": {
            "replicas": 1,
            "template": {"spec": {"containers": [{"name": "mlflow", "image": "new"}]}},
        },
        "status": {
            "observedGeneration": 1,
            "updatedReplicas": 1,
            "replicas": 1,
            "availableReplicas": 1,
        },
    }
    monkeypatch.setattr(infra, "oc_get_json", lambda *a, **kw: deployment)
    assert not infra.deployment_ready("mlflow", "bench")
    deployment["status"]["observedGeneration"] = 2
    assert not infra.deployment_ready("mlflow", "bench", "mlflow", "old")
    assert infra.deployment_ready("mlflow", "bench", "mlflow", "new")
    deployment["status"]["updatedReplicas"] = 0
    assert not infra.deployment_ready("mlflow", "bench")


def test_failed_bucket_job_stops_deployment(monkeypatch):
    job = {"status": {"conditions": [{"type": "Failed", "status": "True"}]}}
    monkeypatch.setattr(seaweedfs, "oc_get_json", lambda *a, **kw: job)
    with pytest.raises(RuntimeError, match="seaweedfs-init failed"):
        seaweedfs.wait_for_bucket(SimpleNamespace(namespace="bench"), None)


def test_each_standalone_phase_requires_its_own_image(monkeypatch):
    with pytest.raises(ValueError, match="--operator-image"):
        install.validate_parameters(
            SimpleNamespace(mode="standalone", operator_image=""), SimpleNamespace()
        )
    monkeypatch.setattr(
        prepare, "get_mlflow_deployment", lambda name: {"metadata": {"namespace": "opendatahub"}}
    )
    args = SimpleNamespace(
        namespace="bench",
        mlflow_image="",
        postgresql_image="pg",
        seaweedfs_image="s3",
        aws_cli_image="cli",
        collector_image="collector",
    )
    with pytest.raises(ValueError, match="--mlflow-image"):
        prepare.validate_parameters(args, SimpleNamespace())


def test_existing_controller_reapplies_pinned_manifests(monkeypatch, tmp_path, operator_repo):
    oc = Mock(side_effect=fake_oc)
    monkeypatch.setattr(install, "oc", oc)
    monkeypatch.setattr(infra, "oc", oc)
    monkeypatch.setattr(install, "oc_get_json", lambda *a, **kw: {"metadata": {}})
    args = SimpleNamespace(
        mode="standalone",
        operator_image="example/operator:2",
        operator_repo_url=operator_repo[0],
        operator_repo_ref=operator_repo[1],
        operator_overlay=install.OPERATOR["overlay"],
    )
    ctx = SimpleNamespace(applications="opendatahub", src_dir=tmp_path, dsc=None)
    install.prepare_operator(args, ctx)
    install.apply_standalone(args, ctx)
    oc.assert_called_with("apply", "--server-side", "-f", str(tmp_path / "operator.yaml"))
    assert (tmp_path / "operator-commit.txt").read_text().strip() == operator_repo[1]
    args.operator_repo_ref = "missing-ref"
    oc.reset_mock()
    with pytest.raises(subprocess.CalledProcessError):
        install.prepare_operator(args, ctx)
    oc.assert_not_called()


def test_fresh_rhoai_bootstrap(monkeypatch):
    calls = Mock()
    monkeypatch.setattr(install.deploy_operator, "run", calls.install)
    monkeypatch.setattr(install.wait_for_crds, "run", calls.wait_crds)
    monkeypatch.setattr(install, "ensure_dsci", calls.init)
    monkeypatch.setattr(install.apply_dsc, "run", calls.create)
    monkeypatch.setattr(install.wait_dsc, "run", calls.wait_dsc)
    monkeypatch.setattr(
        infra, "oc_get_json", lambda kind, **kw: None if kind == "crd" else {"items": []}
    )
    args = SimpleNamespace(
        mode="rhoai", dsc="default-dsc", rhoai_channel="stable-3.x", rhoai_source="redhat-operators"
    )
    ctx = SimpleNamespace(applications="redhat-ods-applications")
    install.prepare_operator(args, ctx)
    assert [c[0] for c in calls.mock_calls] == [
        "install",
        "wait_crds",
        "init",
        "create",
        "wait_dsc",
    ]
    calls.install.assert_called_once_with(
        package_name="rhods-operator",
        target_namespace="redhat-ods-operator",
        channel=args.rhoai_channel,
        source_name=args.rhoai_source,
        display_name="Red Hat OpenShift AI",
    )
    calls.create.assert_called_once_with(
        datasciencecluster_name=args.dsc, namespace=ctx.applications, components=["mlflowoperator"]
    )
    assert yaml.safe_load(dsc_utils.DSCI_MANIFEST.read_text())["metadata"]["name"] == "default-dsci"


@pytest.mark.parametrize("components", [["mlflowoperator"], ["kserve"]])
def test_shared_dsc_template_only_enables_mlflow_when_requested(components):
    manifest = dsc_utils.render_datasciencecluster(
        datasciencecluster_name="default-dsc",
        namespace="redhat-ods-applications",
        components=components,
        supported_components={"kserve", "mlflowoperator"},
    )
    spec = manifest["spec"]["components"]
    if "mlflowoperator" in components:
        assert spec["mlflowoperator"] == {"managementState": "Managed"}
    else:
        assert spec["mlflowoperator"] == {"managementState": "Removed"}
        assert spec["kserve"]["managementState"] == "Managed"


def test_existing_managed_dsc_is_reused_and_another_name_is_rejected(monkeypatch):
    dsc = {
        "metadata": {"name": "mine"},
        "spec": {"components": {"mlflowoperator": {"managementState": "Managed"}}},
    }
    monkeypatch.setattr(infra, "oc_get_json", lambda kind, **kwargs: {"items": [dsc]})
    monkeypatch.setattr(install, "oc", Mock())
    monkeypatch.setattr(install.wait_dsc, "run", Mock())
    monkeypatch.setattr(install.deploy_operator, "run", Mock())
    args = SimpleNamespace(mode="rhoai", dsc="mine")
    ctx = SimpleNamespace(applications="redhat-ods-applications")
    install.prepare_operator(args, ctx)
    install.wait_dsc.run.assert_called_once_with(
        datasciencecluster_name="mine", namespace=ctx.applications
    )
    args.dsc = "default-dsc"
    with pytest.raises(RuntimeError, match="different DataScienceCluster"):
        install.prepare_operator(args, ctx)
    install.oc.assert_not_called()
    install.deploy_operator.run.assert_not_called()


@pytest.mark.parametrize("namespace", infra.APPLICATIONS.values())
def test_discover_mlflow(namespace, monkeypatch):
    deployment = {"metadata": {"namespace": namespace}}

    def get(kind, **kw):
        return deployment if kw["namespace"] == namespace else None

    monkeypatch.setattr(infra, "oc_get_json", get)
    assert infra.get_mlflow_deployment() == deployment


@pytest.mark.parametrize(
    "result, error", [(None, "No MLflow"), ({"kind": "Deployment"}, "Multiple MLflow")]
)
def test_discovery_requires_a_single_deployment(result, error, monkeypatch):
    monkeypatch.setattr(infra, "oc_get_json", Mock(return_value=result))
    with pytest.raises(RuntimeError, match=error):
        infra.get_mlflow_deployment()


@pytest.mark.parametrize("state", ["Managed", "Removed"])
def test_standalone_takes_over_rhoai_mlflow(state, monkeypatch, tmp_path, operator_repo):
    args = SimpleNamespace(
        mode="standalone",
        dsc="default-dsc",
        artifact_dir=tmp_path,
        operator_image="example/operator:2",
        operator_repo_url=operator_repo[0],
        operator_repo_ref=operator_repo[1],
        operator_overlay=install.OPERATOR["overlay"],
    )
    ctx = SimpleNamespace()
    dsc = {
        "metadata": {"name": args.dsc},
        "spec": {
            "components": {
                "mlflowoperator": {"managementState": state},
                "kserve": {"managementState": "Managed"},
            }
        },
    }
    crd = {"kind": "CustomResourceDefinition", "metadata": {"name": install.CRD}}
    overlay = yaml.safe_dump_all(
        [crd, {"kind": "Deployment", "metadata": {"name": install.CONTROLLER}}]
    )
    oc = Mock(return_value=SimpleNamespace(stdout=overlay))
    monkeypatch.setattr(install, "oc", oc)
    monkeypatch.setattr(infra, "oc", oc)
    resources = {
        "datasciencecluster": {"items": [dsc]},
        "deployment": {"metadata": {}},
        "pods": {"items": [{}]},
        "namespace": {"metadata": {}},
    }

    def get(kind, **kw):
        if kind == "crd":
            return crd
        if kind in ("deployment", "pods"):
            assert kw["namespace"] == "redhat-ods-applications"
        return resources.get(kind)

    monkeypatch.setattr(install, "oc_get_json", get)
    monkeypatch.setattr(infra, "oc_get_json", get)
    install.validate_parameters(args, ctx)
    install.prepare_operator(args, ctx)
    patches = [c.args for c in oc.call_args_list if c.args[0] == "patch"]
    if state == "Managed":
        assert patches[0][:3] == ("patch", "datasciencecluster", args.dsc)
        assert yaml.safe_load(patches[0][-1]) == {
            "spec": {"components": {"mlflowoperator": {"managementState": "Removed"}}}
        }
    else:
        assert not patches
    assert install.wait_for_rhoai_release(args, ctx)[0] is False
    del resources["deployment"]
    assert install.wait_for_rhoai_release(args, ctx)[0] is False
    assert not any(c.args[0] == "apply" for c in oc.call_args_list)
    resources["pods"]["items"].clear()
    assert isinstance(install.wait_for_rhoai_release(args, ctx), str)
    install.apply_standalone(args, ctx)
    takeover, apply_all = oc.call_args_list[-2:]
    assert takeover.args[:-1] == ("apply", "--server-side", "--force-conflicts", "-f")
    assert yaml.safe_load(Path(takeover.args[-1]).read_text()) == crd
    assert apply_all.args == ("apply", "--server-side", "-f", str(ctx.src_dir / "operator.yaml"))


def test_insufficient_workers(monkeypatch):
    monkeypatch.setattr(prepare, "oc_get_json", lambda *a, **kw: {"items": []})
    with pytest.raises(RuntimeError, match="three schedulable workers"):
        prepare.select_workers(SimpleNamespace(replicas=1, workers=8), SimpleNamespace())


@pytest.mark.parametrize(
    "nodes, valid", [("bbccc", True), ("bbbbc", False), ("bb", False), ("a", False)]
)
def test_verify_replica_spread(monkeypatch, nodes, valid):
    pods = [
        {
            "spec": {"nodeName": n},
            "metadata": {"name": f"mlflow-{index}"},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        for index, n in enumerate(nodes)
    ]
    instance = {"status": {"conditions": [{"type": "Available", "status": "True"}]}}
    monkeypatch.setattr(backends, "oc_get_json", Mock(side_effect=[instance, {"items": pods}]))
    monkeypatch.setattr(backends, "deployment_ready", Mock(return_value=True))
    ctx = SimpleNamespace(
        applications="opendatahub",
        mlflow_workers={"host-b": "b", "host-c": "c"},
    )
    ctx.backend = backends.backend_for_mode("standalone", "bench")
    args = SimpleNamespace(replicas=len(nodes), mlflow_image="", upstream_image="")
    if valid:
        assert mlflow.wait_for_mlflow(args, ctx).startswith("https://")
    else:
        with pytest.raises(RuntimeError, match="Uneven MLflow placement"):
            mlflow.wait_for_mlflow(args, ctx)


@pytest.mark.parametrize("denied", [None, "mlflows", "httproutes", "clusterrolebindings"])
def test_operator_access(monkeypatch, denied):
    deployment = {
        "metadata": {"namespace": "opendatahub"},
        "spec": {"template": {"spec": {"serviceAccountName": "controller"}}},
    }
    checks = []

    def review(*args, input_text):
        request = json.loads(input_text)
        assert request["kind"] == "SubjectAccessReview"
        assert request["spec"]["user"] == "system:serviceaccount:opendatahub:controller"
        attrs = request["spec"]["resourceAttributes"]
        checks.append(attrs)
        allowed = attrs["resource"] != denied
        return SimpleNamespace(stdout=json.dumps({"status": {"allowed": allowed}}))

    monkeypatch.setattr(infra, "oc_get_json", Mock(return_value={"metadata": {}}))
    monkeypatch.setattr(infra, "oc", review)
    if denied:
        with pytest.raises(RuntimeError, match=f"cannot list {denied}.*ci prepare"):
            infra.check_operator_access(deployment)
        return
    infra.check_operator_access(deployment)
    assert [check["verb"] for check in checks] == ["list", "watch"] * 3
    assert "namespace" not in checks[0]
    assert checks[2]["namespace"] == "opendatahub"
    assert checks[4]["name"] == "mlflow" and "namespace" not in checks[4]


def test_standalone_requires_isolated_binding(monkeypatch):
    get = Mock(return_value=None)
    monkeypatch.setattr(infra, "oc_get_json", get)
    with pytest.raises(RuntimeError, match="forge-mlflow-operator-manager-rolebinding.*ci prepare"):
        infra.check_operator_access({})
    get.assert_called_once_with(
        "clusterrolebinding", name=infra.STANDALONE_BINDING, ignore_not_found=True
    )


@pytest.mark.skipif(not shutil.which("oc"), reason="requires local oc kustomize")
def test_standalone_cluster_rbac_names(tmp_path, operator_repo):
    # Exercise the real Kustomize name transformer without a cluster.
    repo = tmp_path / "upstream"
    overlay = repo / install.OPERATOR["overlay"]
    (overlay / "kustomization.yaml").write_text("resources: [resources.yaml]\n")
    (overlay / "resources.yaml").write_text("""\
apiVersion: apps/v1
kind: Deployment
metadata: {name: mlflow-operator-controller-manager, namespace: opendatahub}
spec:
  template:
    spec:
      containers:
        - name: manager
          image: upstream
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: mlflow-operator-manager-role}
rules:
  - resources: [clusterroles]
    verbs: [bind]
    resourceNames: [mlflow-operator-mlflow-edit]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: mlflow-operator-mlflow-edit}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: mlflow-operator-manager-rolebinding}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: mlflow-operator-manager-role}
subjects:
  - {kind: ServiceAccount, name: mlflow-operator-controller-manager, namespace: opendatahub}
""")
    subprocess.run(["git", "-C", str(repo), "add", "config"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "RBAC",
        ],
        check=True,
    )
    args = SimpleNamespace(
        mode="standalone",
        operator_image="example/operator:2",
        operator_repo_url=operator_repo[0],
        operator_repo_ref="main",
        operator_overlay=install.OPERATOR["overlay"],
    )
    install.prepare_operator(args, SimpleNamespace(src_dir=tmp_path, dsc=None))
    docs = {
        d["metadata"]["name"]: d
        for d in yaml.safe_load_all((tmp_path / "operator.yaml").read_text())
    }
    binding = docs[infra.STANDALONE_BINDING]
    assert binding["roleRef"]["name"] == "forge-mlflow-operator-manager-role"
    assert binding["subjects"][0]["name"] == infra.CONTROLLER
    manager = docs[binding["roleRef"]["name"]]
    edit = infra.mlflow_role_binding("smoke", "opendatahub", "edit", "smoke-edit-access")
    assert manager["rules"][0]["resourceNames"] == [edit["roleRef"]["name"]]
    assert edit["roleRef"]["name"] in docs
    container = docs[infra.CONTROLLER]["spec"]["template"]["spec"]["containers"][0]
    assert container["env"] == [{"name": "RESOURCE_NAME_PREFIX", "value": "forge-mlflow-operator-"}]
