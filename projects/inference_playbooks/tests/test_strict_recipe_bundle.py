import copy
import hashlib
import importlib
import json
import logging
import re
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from projects.inference_playbooks.orchestration import gpu_allocation, test_phase
from projects.inference_playbooks.orchestration import manifest_bundle as contract
from projects.inference_playbooks.toolbox.wait_recipe import gateway as gateway_check
from projects.inference_playbooks.toolbox.wait_recipe import main as waiter


def _manifest(kind="Deployment"):
    pod = {
        "metadata": {"labels": {"app": "authored"}},
        "spec": {
            "securityContext": {"runAsUser": 1000770000},
            "containers": [
                {
                    "name": "server",
                    "image": "quay.io/example/server:pinned",
                    "command": ["vllm"],
                    "args": ["serve", "example/model", "--port", "8000"],
                    "env": [
                        {
                            "name": "HF_TOKEN",
                            "valueFrom": {
                                "secretKeyRef": {"name": "external-auth", "key": "token"}
                            },
                        }
                    ],
                    "resources": {"limits": {"nvidia.com/gpu": 1, "rdma/ib": 1}},
                    "ports": [{"name": "http", "containerPort": 8000}],
                    "readinessProbe": {"httpGet": {"path": "/health", "port": 8000}},
                    "volumeMounts": [{"name": "model", "mountPath": "/models"}],
                }
            ],
            "volumes": [
                {"name": "model", "persistentVolumeClaim": {"claimName": "existing-model"}}
            ],
        },
    }
    versions = {key: value[0] for key, value in contract.RESOURCE_TYPES.items()}
    spec = {"replicas": 1, "selector": {"matchLabels": {"app": "authored"}}, "template": pod}
    if kind == "LeaderWorkerSet":
        spec = {
            "replicas": 1,
            "leaderWorkerTemplate": {
                "size": 2,
                "leaderTemplate": copy.deepcopy(pod),
                "workerTemplate": copy.deepcopy(pod),
            },
        }
    elif kind == "InferenceService":
        spec = {
            "predictor": {
                "model": {"runtime": "authored-runtime", "storageUri": "hf://example/model"}
            }
        }
    elif kind == "LLMInferenceService":
        spec = {
            "model": {"name": "example/model", "uri": "hf://example/model"},
            "template": pod["spec"],
        }
    elif kind == "ServingRuntime":
        spec = {"containers": pod["spec"]["containers"]}
    return {
        "apiVersion": versions[kind],
        "kind": kind,
        "metadata": {"name": "authored-runtime" if kind == "ServingRuntime" else "authored"},
        "spec": spec,
    }


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """All Git and cluster access is mocked; no fixture commits or cluster commands."""
    root = tmp_path / "checkout"
    recipe_path = root / "models/model/recipes/recipe/recipe.yaml"
    folder = recipe_path.parent / "manifests/vllm-v1"
    folder.mkdir(parents=True)
    authored = {
        "schema_version": 4,
        "recipe_id": "synthetic",
        "model_id": "model",
        "platforms": [{"stack": "vllm", "version": "v1", "overrides": "platforms/vllm-v1.yaml"}],
        "hardware_profile": "hardware.yaml",
        "serving": {"model": "example/model", "port": 8000},
    }
    recipe_path.write_text(yaml.safe_dump(authored))
    (recipe_path.parent / "platforms").mkdir()
    (recipe_path.parent / "platforms/vllm-v1.yaml").write_text("{}\n")
    (root / "models/model/model.yaml").write_text(
        "model_id: model\nhuggingface_id: example/model\n"
    )
    (root / "hardware.yaml").write_text("accelerators: {vendor: nvidia, model: H200}\n")
    primary_path = folder / "b-server.yaml"
    primary_path.write_text(yaml.safe_dump(_manifest()))
    snapshots = {}

    def snapshot():
        snapshots.clear()
        snapshots.update(
            {
                path.relative_to(root).as_posix(): path.read_bytes()
                for path in root.rglob("*")
                if path.is_file()
            }
        )

    snapshot()
    monkeypatch.setattr(
        contract, "_revision", lambda directory: "a" * 40 if directory == root else "b" * 40
    )
    monkeypatch.setattr(contract, "_git_bytes", lambda _root, _revision, path: snapshots[path])
    monkeypatch.setattr(
        contract,
        "_git_artifact_paths",
        lambda _root, _revision, directory: sorted(
            root / path
            for path in snapshots
            if (root / path).parent == directory and Path(path).suffix in {".yaml", ".yml"}
        ),
    )
    recipe = {
        **authored,
        "recipe_path": recipe_path,
        "repository_path": root,
        "model_name": "example/model",
        "platform": {"version": "v1"},
    }
    monkeypatch.setattr(
        test_phase.config,
        "project",
        SimpleNamespace(
            get_config=lambda key: (
                primary_path.relative_to(recipe_path.parent).as_posix()
                if key == "inference_playbooks.manifest_path"
                else None
            )
        ),
    )
    return SimpleNamespace(
        root=root,
        recipe=recipe,
        path=primary_path,
        folder=folder,
        snapshot=snapshot,
        snapshots=snapshots,
    )


@pytest.mark.parametrize("kind", ["Service", "Secret", "ConfigMap", "List", "DeploymentList"])
def test_rejects_unsupported_documents_without_payload(kind):
    rejected = {
        "apiVersion": "v1",
        "kind": kind,
        "metadata": {"name": "authored"},
        "data": {"token": "do-not-print"},
        "items": [{"kind": "Service"}],
    }
    with pytest.raises(ValueError) as error:
        contract.classify_documents([_manifest(), rejected])
    assert "do-not-print" not in str(error.value)


@pytest.mark.parametrize(
    "raw",
    [
        b"kind: Deployment\nkind: Service\n",
        b"spec: {env: {TOKEN: do-not-print, TOKEN: changed}}",
        b"spec: [do-not-print",
        b"spec: &cycle {again: *cycle}",
        b"spec: {date: 2026-10-22}",
        b"spec: {.nan: bad}",
        b"\xff",
    ],
)
def test_yaml_rejection_is_duplicate_safe_and_private(raw):
    with pytest.raises(ValueError) as error:
        contract.load_documents(raw)
    assert "do-not-print" not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        3,
        {},
        {"kind": []},
        {"kind": "Deployment", "apiVersion": "bad", "metadata": {"name": "authored"}},
    ],
)
def test_rejects_malformed_documents(bad):
    with pytest.raises(ValueError):
        contract.classify_documents([bad])


@pytest.mark.parametrize("namespace", [None, "", "elsewhere", 123])
def test_explicit_namespace_is_never_repaired(namespace):
    source = _manifest()
    source["metadata"]["namespace"] = namespace
    with pytest.raises(ValueError, match="namespace"):
        contract.normalized_documents([source], "target")


def test_namespace_only_placement_and_identity_collision():
    source = _manifest()
    submitted = contract.normalized_documents([source], "target")
    assert source["metadata"] == {"name": "authored"}
    assert submitted[0]["spec"] == source["spec"]
    contract.assert_submission([source], submitted, "target")
    source["metadata"]["namespace"] = "target"
    assert contract.normalized_documents([source], "target") == submitted
    runtime = _manifest("ServingRuntime")
    with pytest.raises(ValueError, match="Duplicate"):
        contract.normalized_documents(
            [_manifest("InferenceService"), runtime, copy.deepcopy(runtime)], "target"
        )


def test_ci_node_selector_records_and_submits_only_declared_overlay(launch):
    source = _manifest()
    selector = {"kubernetes.io/hostname": "gpu-node-1"}
    launch.values["inference_playbooks.deploy.node_selector"] = selector

    test_phase._launch_recipe("synthetic", launch.checkout.recipe)

    source_bundle = contract.load_documents((launch.src / "source-bundle.yaml").read_bytes())
    submitted = contract.load_documents((launch.src / "submitted-bundle.yaml").read_bytes())
    metadata = yaml.safe_load((launch.src / "bundle-metadata.yaml").read_bytes())
    assert source_bundle == [source]
    assert metadata["contract_version"] == 2
    assert metadata["ci_node_selector"] == selector
    assert metadata["submission_mode"] == "ci-node-selector-override"
    assert contract.checked_submission(launch.src, "target", metadata) == submitted
    created = [
        json.loads(kwargs["input_text"])
        for args, kwargs in launch.actions
        if isinstance(args, tuple) and args[0] == "create"
    ]
    assert created == submitted
    assert submitted == contract.normalized_documents([source], "target", selector)
    assert submitted[0]["spec"]["template"]["spec"]["nodeSelector"] == selector
    assert "nodeSelector" not in source["spec"]["template"]["spec"]
    submitted[0]["spec"]["model"] = {"uri": "changed"}
    with pytest.raises(ValueError, match="differs"):
        contract.assert_submission(source_bundle, submitted, "target", selector)


@pytest.mark.parametrize("selector", [[], "bad", {"gpu": 1}, {"": "B200"}])
def test_invalid_ci_node_selector_fails_before_artifacts_or_cluster_calls(launch, selector):
    launch.values["inference_playbooks.deploy.node_selector"] = selector
    with pytest.raises(ValueError, match="node_selector"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not launch.src.exists()
    assert not launch.actions


def test_ci_node_selector_conflict_fails_before_artifacts_or_cluster_calls(launch):
    source = _manifest()
    source["spec"]["template"]["spec"]["nodeSelector"] = {"nvidia.com/gpu.product": "NVIDIA-H200"}
    launch.checkout.path.write_text(yaml.safe_dump(source))
    launch.checkout.snapshot()
    launch.values["inference_playbooks.deploy.node_selector"] = {
        "nvidia.com/gpu.product": "NVIDIA-B200"
    }
    with pytest.raises(ValueError, match="conflicts with authored"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not launch.src.exists()
    assert not launch.actions


def test_ci_node_selector_keeps_compatible_authored_constraints():
    source = _manifest()
    source["spec"]["template"]["spec"]["nodeSelector"] = {"topology.kubernetes.io/zone": "rdu"}
    submitted = contract.normalized_documents(
        [source], "target", {"nvidia.com/gpu.product": "NVIDIA-B200"}
    )
    assert submitted[0]["spec"]["template"]["spec"]["nodeSelector"] == {
        "topology.kubernetes.io/zone": "rdu",
        "nvidia.com/gpu.product": "NVIDIA-B200",
    }
    assert source["spec"]["template"]["spec"]["nodeSelector"] == {
        "topology.kubernetes.io/zone": "rdu"
    }


def test_ci_node_selector_accepts_empty_label_value():
    submitted = contract.normalized_documents(
        [_manifest()], "target", {"node-role.kubernetes.io/gpu": ""}
    )
    assert submitted[0]["spec"]["template"]["spec"]["nodeSelector"] == {
        "node-role.kubernetes.io/gpu": ""
    }


@pytest.mark.parametrize("kind", ["LeaderWorkerSet", "InferenceService", "LLMInferenceService"])
def test_ci_node_selector_rejects_unsupported_recipe_kind(kind):
    with pytest.raises(ValueError, match="Deployment recipes only"):
        contract.normalized_documents(
            [_manifest(kind)], "target", {"kubernetes.io/hostname": "gpu-node-1"}
        )


def test_ci_node_selector_rejects_authored_node_name():
    source = _manifest()
    source["spec"]["template"]["spec"]["nodeName"] = "other-gpu-node"
    with pytest.raises(ValueError, match="nodeName"):
        contract.normalized_documents([source], "target", {"kubernetes.io/hostname": "gpu-node-1"})


@pytest.mark.parametrize(
    "field",
    [
        "name",
        "labels",
        "selector",
        "command",
        "args",
        "env",
        "security",
        "resources",
        "storage",
        "probe",
        "extra",
        "missing",
        "scalar-type",
        "list-order",
    ],
)
def test_whole_document_comparison_rejects_mutations(field):
    source = [_manifest()]
    submitted = contract.normalized_documents(source, "target")
    primary = submitted[0]
    pod = primary["spec"]["template"]["spec"]
    container = pod["containers"][0]
    if field == "name":
        primary["metadata"]["name"] = "renamed"
    elif field == "labels":
        primary["spec"]["template"]["metadata"]["labels"]["forge.openshift.io/run"] = "random"
    elif field == "selector":
        primary["spec"]["selector"]["matchLabels"]["app"] = "changed"
    elif field in {"command", "args", "env"}:
        container[field] = []
    elif field == "security":
        del pod["securityContext"]["runAsUser"]
    elif field == "resources":
        container["resources"]["limits"]["rdma/ib"] = 2
    elif field == "storage":
        pod["volumes"][0]["persistentVolumeClaim"]["claimName"] = "other-pvc"
    elif field == "probe":
        container["readinessProbe"]["initialDelaySeconds"] = 10
    elif field == "extra":
        submitted.append(_manifest("ServingRuntime"))
    elif field == "missing":
        submitted.clear()
    elif field == "scalar-type":
        primary["spec"]["replicas"] = True  # True == 1 in Python; must still fail.
    else:
        container["args"].reverse()
    with pytest.raises(ValueError, match="differs"):
        contract.assert_submission(source, submitted, "target")


def test_selection_captures_every_platform_file_and_document(checkout):
    checkout.path.write_text(yaml.safe_dump(_manifest("InferenceService")))
    runtime_path = checkout.folder / "a-runtime.yml"
    runtime_path.write_text("---\n" + yaml.safe_dump(_manifest("ServingRuntime")) + "---\n")
    # Neither another platform nor nested files are customer artifacts for this platform.
    nested = checkout.folder / "nested"
    nested.mkdir()
    (nested / "unsupported.yaml").write_text("kind: Service")
    other = checkout.folder.parent / "rhoai-3.5"
    other.mkdir()
    (other / "unselected.yaml").write_text("kind: Service")
    checkout.snapshot()
    bundle = test_phase._load_manifest_override(
        checkout.root,
        str(checkout.path.relative_to(checkout.recipe["recipe_path"].parent)),
        checkout.recipe,
    )
    assert [doc["kind"] for doc in bundle["documents"]] == ["ServingRuntime", "InferenceService"]
    assert [Path(item["path"]).name for item in bundle["source_files"]] == [
        "a-runtime.yml",
        "b-server.yaml",
    ]
    assert [item["document_count"] for item in bundle["source_files"]] == [1, 1]


@pytest.mark.parametrize("loader", ["override", "recipe"])
@pytest.mark.parametrize("kind", ["Service", "Secret", "ConfigMap", "List"])
def test_all_launch_loaders_reject_unselected_sibling_resources(checkout, loader, kind):
    (checkout.folder / "companion.yml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": kind,
                "metadata": {"name": "authored"},
                "data": {"token": "do-not-publish"},
            }
        )
    )
    checkout.snapshot()
    with pytest.raises(ValueError, match="Unsupported"):
        if loader == "override":
            test_phase._load_manifest_override(
                checkout.root,
                str(checkout.path.relative_to(checkout.recipe["recipe_path"].parent)),
                checkout.recipe,
            )
        else:
            test_phase._manifest_bundle_from_recipe(checkout.recipe)
    assert not (checkout.root / "artifacts").exists()


def test_ambiguous_platform_requires_selection(checkout):
    recipe_path = checkout.recipe["recipe_path"]
    authored = yaml.safe_load(recipe_path.read_bytes())
    authored["platforms"].append({"stack": "rhoai", "version": "3.5"})
    recipe_path.write_text(yaml.safe_dump(authored))
    checkout.snapshot()
    with pytest.raises(ValueError, match="explicit manifest_path"):
        contract.load_source_bundle(checkout.root, checkout.recipe)
    assert (
        contract.load_source_bundle(checkout.root, checkout.recipe, checkout.path)["platform"][
            "stack"
        ]
        == "vllm"
    )


@pytest.mark.parametrize(
    "change", ["modified", "missing", "untracked", "symlink", "empty", "arbitrary"]
)
def test_noncanonical_or_incomplete_source_fails(checkout, change):
    selection = checkout.path
    if change == "modified":
        checkout.path.write_text(yaml.safe_dump(_manifest("LeaderWorkerSet")))
    elif change == "missing":
        checkout.path.unlink()
    elif change == "untracked":
        (checkout.folder / "extra.yaml").write_text(yaml.safe_dump(_manifest("ServingRuntime")))
    elif change == "symlink":
        alias = checkout.folder / "alias.yml"
        alias.symlink_to(checkout.path)
        checkout.snapshot()
    elif change == "empty":
        checkout.path.write_text("---\n# empty\n")
        checkout.snapshot()
    else:
        selection = checkout.recipe["recipe_path"].parent / "raw.yaml"
        selection.write_bytes(checkout.path.read_bytes())
    with pytest.raises(ValueError):
        contract.load_source_bundle(checkout.root, checkout.recipe, selection)


def test_artifact_contract_and_final_byte_boundary(checkout, tmp_path):
    bundle = contract.load_source_bundle(checkout.root, checkout.recipe, checkout.path)
    submitted = contract.normalized_documents(bundle["documents"], "target")
    src = tmp_path / "src"
    metadata = contract.write_bundle_artifacts(bundle, submitted, "target", src, Path("/forge"))
    assert {path.name for path in src.iterdir()} == {
        "source-bundle.yaml",
        "submitted-bundle.yaml",
        "bundle-metadata.yaml",
    }
    assert metadata["contract_version"] == 1
    assert metadata["recipe_revision"] == "a" * 40
    assert metadata["forge_revision"] == "b" * 40
    assert metadata["recipe_path"] == "models/model/recipes/recipe/recipe.yaml"
    assert (
        metadata["source_files"][0]["sha256"]
        == hashlib.sha256(checkout.path.read_bytes()).hexdigest()
    )
    assert contract.checked_submission(src, "target", metadata) == submitted
    with (src / "submitted-bundle.yaml").open("a") as handle:
        handle.write("\n# tampered bytes\n")
    with pytest.raises(ValueError, match="hash mismatch"):
        contract.checked_submission(src, "target", metadata)


@pytest.mark.parametrize("kind", ["Deployment", "LeaderWorkerSet", "LLMInferenceService"])
def test_private_checked_injection_and_capture(checkout, tmp_path, monkeypatch, kind):
    from projects.inference_playbooks.orchestration.private_images import PrivateImage, placeholder

    binding = {"image_visibility": "private", "image_env": "RHOAI_36_RC_IMAGE"}
    secret = "restricted.example.org/internal/runtime:secret-rc2"
    digest = "sha256:" + "c" * 64
    private = PrivateImage(binding, secret)
    source = _manifest(kind)

    def containers(value):
        if isinstance(value, dict):
            yield from value.get("containers", [])
            for child in value.values():
                yield from containers(child)
        elif isinstance(value, list):
            for child in value:
                yield from containers(child)

    for container in containers(source):
        container.update(
            name="main" if kind == "LLMInferenceService" else "vllm", image=placeholder(binding)
        )
    recipe_path = checkout.recipe["recipe_path"]
    authored = yaml.safe_load(recipe_path.read_text())
    authored["serving"].update(binding)
    recipe_path.write_text(yaml.safe_dump(authored))
    checkout.path.write_text(yaml.safe_dump(source))
    checkout.snapshot()
    bundle = contract.load_source_bundle(checkout.root, checkout.recipe, checkout.path)
    src = tmp_path / "artifacts/src"
    metadata = contract.write_bundle_artifacts(
        bundle,
        contract.normalized_documents(bundle["documents"], "target"),
        "target",
        src,
        Path("/forge"),
    )
    assert metadata["contract_version"] == 3
    monkeypatch.setattr(
        test_phase, "oc_get_json", lambda resource, **kw: {} if resource == "namespaces" else None
    )
    submitted = []

    def create(*args, **kwargs):
        assert kwargs["handled_secretly"] is True
        value = json.loads(kwargs["input_text"])
        assert all(c["image"] == secret for c in containers(value))
        value["metadata"]["uid"] = "created"
        submitted.append(value)
        return SimpleNamespace(returncode=0, stdout=json.dumps(value))

    monkeypatch.setattr(test_phase, "oc", create)
    created = []
    test_phase._create_checked_bundle(src, "target", metadata, created, private=private)
    assert created == submitted
    pod = {
        "kind": "Pod",
        "metadata": {"name": "pod"},
        "spec": {"containers": [copy.deepcopy(next(containers(created[0])))]},
        "status": {
            "containerStatuses": [
                {
                    "name": next(containers(created[0]))["name"],
                    "ready": True,
                    "image": secret,
                    "imageID": secret + "@" + digest,
                }
            ]
        },
    }
    monkeypatch.setattr(test_phase.wait_recipe, "owned_pods", lambda *a: [pod])
    monkeypatch.setattr(test_phase, "oc_get_json", lambda *a, **kw: {"items": []})
    monkeypatch.setattr(test_phase.env, "ARTIFACT_DIR", src.parent)
    monkeypatch.setattr(
        test_phase, "oc", lambda *a, **kw: pytest.fail("private captures must not read Pod logs")
    )
    original_write = Path.write_text

    def checked_write(path, text, *args, **kwargs):
        assert all(
            token not in text
            for token in (secret, "restricted.example.org", "secret-rc2", digest, "c" * 64)
        )
        return original_write(path, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", checked_write)
    pod["metadata"]["annotations"] = {"diagnostic": secret}
    pod["status"]["message"] = secret
    pod["status"]["containerStatuses"][0]["state"] = {"terminated": {"message": secret}}
    test_phase._capture_admitted_state("target", created[0], created[0], private=private)
    captured = yaml.safe_load((src.parent / "artifacts" / f"{kind.lower()}.pods.yaml").read_text())
    assert captured["items"][0]["status"]["containerStatuses"][0]["imageID"] == "private"
    assert "annotations" not in captured["items"][0]["metadata"]
    assert set(captured["items"][0]["status"]) == {"containerStatuses"}
    assert set(captured["items"][0]["status"]["containerStatuses"][0]) == {
        "name",
        "ready",
        "imageID",
    }
    assert all(secret not in path.read_text() for path in src.rglob("*.yaml"))
    with pytest.raises(ValueError, match="vault binding"):
        test_phase._create_checked_bundle(src, "target", metadata, [])


def test_private_vault_and_errors_do_not_echo_values(tmp_path, monkeypatch):
    from projects.inference_playbooks.orchestration import private_images as images

    binding = {"image_visibility": "private", "image_env": "RHOAI_36_RC_IMAGE"}
    secret = "restricted.example.org/internal/runtime:secret-rc2"
    path = tmp_path / "vault/images.json"
    path.parent.mkdir()
    path.write_text(json.dumps({binding["image_env"]: secret}))
    monkeypatch.setattr(images.env, "ARTIFACT_DIR", tmp_path / "artifacts")
    monkeypatch.setattr(images.vault, "get_vault_content_path", lambda *a: path)
    assert secret not in repr(images.PrivateImage.load(binding))
    path.write_text("{invalid " + secret)
    with pytest.raises(ValueError) as error:
        images.PrivateImage.load(binding)
    assert secret not in str(error.value)
    monkeypatch.setattr(
        images, "_oc_get_json", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(secret))
    )
    with pytest.raises(RuntimeError) as error:
        images.oc_get_json("pods")
    assert secret not in str(error.value)


@pytest.mark.parametrize("failure", [None, "workload", "leak", "interrupt"])
def test_private_publication_checks_registered_payload(tmp_path, failure, monkeypatch):
    from projects.inference_playbooks.orchestration import private_images as images

    # Other fixtures replace this dynamic module attribute with a plain value.
    monkeypatch.delattr(images.env, "ARTIFACT_DIR", raising=False)
    private = images.PrivateImage(
        {"image_visibility": "private", "image_env": "RC_IMAGE"},
        "restricted.example.org/internal/runtime:secret-rc2",
    )
    destination = tmp_path / "published"

    def execute():
        with images.env.TempArtifactDir(destination), private.artifact_scope():
            (images.env.ARTIFACT_DIR / "measurements.json").write_text('{"throughput": 123}')
            private.publish(images.env.ARTIFACT_DIR / "measurements.json")
            (images.env.ARTIFACT_DIR / "diagnostics.txt").write_text(private.value)
            if failure == "leak":
                (images.env.ARTIFACT_DIR / "unexpected.txt").write_text(private.value)
                private.publish(images.env.ARTIFACT_DIR / "unexpected.txt")
            if failure == "workload":
                raise RuntimeError("synthetic workload failure")
            if failure == "interrupt":
                raise KeyboardInterrupt()
            assert not (destination / "measurements.json").exists()

    if failure:
        with pytest.raises((RuntimeError, ValueError, KeyboardInterrupt)):
            execute()
    else:
        execute()
    assert (destination / "measurements.json").exists() == (failure is None)
    assert not (destination / "unexpected.txt").exists()
    assert not (destination / "diagnostics.txt").exists()


def test_private_native_publication_projects_jobs_and_reports(tmp_path, monkeypatch):
    from projects.inference_playbooks.orchestration import private_images as images

    monkeypatch.delattr(images.env, "ARTIFACT_DIR", raising=False)
    private = images.PrivateImage(
        {"image_visibility": "private", "image_env": "RC_IMAGE"},
        "restricted.example.org/internal/runtime:private",
    )
    destination = tmp_path / "published"
    step = Path("001__benchmark_ci-quick/001__run_guidellm_benchmark")
    report_path = step / "artifacts/results/benchmarks.json"
    job_path = step / "src/guidellm-job.yaml"
    raw_report = json.dumps(
        {
            "benchmarks": [
                {"metrics": {"request_totals": {"successful": 7}}, "diagnostic": private.value}
            ]
        }
    ).encode()
    raw_job = yaml.safe_dump(
        {
            "kind": "Job",
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "command": [
                                    "guidellm",
                                    "run",
                                    "--profile",
                                    '{"kind":"concurrent","streams":[1,5]}',
                                    "--target",
                                    "http://192.0.2.1:8000",
                                ],
                                "image": "public.example.org/harness:v1",
                            }
                        ]
                    }
                }
            },
        }
    ).encode()
    with images.env.TempArtifactDir(destination), private.artifact_scope():
        for name, raw in (
            (report_path, raw_report),
            (job_path, raw_job),
            (step / "task.log", private.value.encode()),
        ):
            path = images.env.ARTIFACT_DIR / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
    exported = json.loads((destination / report_path).read_bytes())
    assert exported["benchmarks"][0]["metrics"]["request_totals"]["successful"] == 7
    assert (
        exported["_public_evidence"]["source_sha256"]
        == "sha256:" + hashlib.sha256(raw_report).hexdigest()
    )
    invocation = json.loads(
        (destination / step / "artifacts/guidellm-invocation.json").read_bytes()
    )
    assert invocation["concurrencies"] == [1, 5]
    assert invocation["source_sha256"] == "sha256:" + hashlib.sha256(raw_job).hexdigest()
    assert not (destination / job_path).exists()
    assert not (destination / step / "task.log").exists()
    assert all(
        private.value not in path.read_text() for path in destination.rglob("*") if path.is_file()
    )


def test_private_launch_publishes_only_checked_staging(launch, monkeypatch):
    from projects.inference_playbooks.orchestration.private_images import PrivateImage, placeholder

    launch.values["vaults.test"] = ["psap-forge-private-images"]
    binding = {"image_visibility": "private", "image_env": "RC_IMAGE"}
    private = PrivateImage(binding, "restricted.example.org/internal/runtime:secret-rc2")
    path = launch.checkout.recipe["recipe_path"]
    recipe = yaml.safe_load(path.read_text())
    recipe["serving"].update(binding)
    path.write_text(yaml.safe_dump(recipe))
    source = _manifest()
    source["spec"]["template"]["spec"]["containers"][0].update(
        name="vllm", image=placeholder(binding)
    )
    launch.checkout.path.write_text(yaml.safe_dump(source))
    launch.checkout.snapshot()
    monkeypatch.setattr(PrivateImage, "load", lambda binding, **kwargs: private)
    monkeypatch.setattr(test_phase, "_capture_created_recipe", lambda *args, **kw: None)
    pod = {
        "kind": "Pod",
        "spec": copy.deepcopy(source["spec"]["template"]["spec"]),
        "status": {
            "containerStatuses": [{"name": "vllm", "ready": True, "imageID": "sha256:" + "c" * 64}]
        },
    }
    pod["spec"]["containers"][0]["image"] = private.value
    monkeypatch.setattr(test_phase.wait_recipe, "owned_pods", lambda *args: [pod])
    monkeypatch.delattr(test_phase.env, "ARTIFACT_DIR", raising=False)
    with test_phase.env.TempArtifactDir(launch.src.parent):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert placeholder(binding) in (launch.src / "submitted-bundle.yaml").read_text()
    assert all(private.value not in p.read_text() for p in launch.src.rglob("*.yaml"))
    posts = [
        json.loads(kwargs["input_text"])
        for args, kwargs in launch.actions
        if isinstance(args, tuple) and args[0] == "create"
    ]
    assert posts[0]["spec"]["template"]["spec"]["containers"][0]["image"] == private.value


@pytest.fixture
def launch(checkout, monkeypatch, tmp_path):
    actions = []
    live = {}
    capture_kwargs = []
    namespace = "target"
    artifact_dir = tmp_path / "run"
    values = {
        "inference_playbooks.recipe": "model/recipes/recipe",
        "inference_playbooks.manifest_path": checkout.path.relative_to(
            checkout.recipe["recipe_path"].parent
        ).as_posix(),
        "inference_playbooks.namespace": namespace,
        "inference_playbooks.workload": "profile1",
        "inference_playbooks.lws_ready_timeout_seconds": 90,
        "inference_playbooks.readiness_timeout_seconds": 80,
    }
    monkeypatch.setenv("KUBECONFIG", "/not-used")
    monkeypatch.setenv("CLUSTERLESS_MODE", "false")
    monkeypatch.setattr(test_phase.env, "ARTIFACT_DIR", artifact_dir, raising=False)
    monkeypatch.setattr(
        test_phase.config, "project", SimpleNamespace(get_config=lambda key: values.get(key))
    )

    def get(resource, *, name=None, **kwargs):
        if resource == "namespaces":
            return {"metadata": {"name": namespace}}
        return live.get((resource, name))

    def oc(*args, **kwargs):
        actions.append((args, kwargs))
        assert args[0] in {"create", "delete"}
        body = json.loads(kwargs["input_text"])
        if args[0] == "delete":
            assert body["preconditions"]["uid"].startswith("created-")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        assert "--raw=" in args[1] and args[-2:] == ("-f", "-")
        assert body["kind"] not in {"Service", "Secret"}
        body["metadata"]["uid"] = f"created-{body['kind']}"
        body["metadata"]["resourceVersion"] = "admitted"
        live[(test_phase._resource_type(body), body["metadata"]["name"])] = body
        return SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr(test_phase, "oc_get_json", get)
    monkeypatch.setattr(test_phase, "oc", oc)
    monkeypatch.setattr(
        test_phase.wait_recipe,
        "run",
        lambda **kwargs: actions.append(("wait", kwargs)) or "http://10.0.0.1:8000",
    )

    def capture(*args, **kwargs):
        capture_kwargs.append(kwargs)
        actions.append(("capture", args))

    monkeypatch.setattr(test_phase, "_capture_created_recipe", capture)
    monkeypatch.setattr(
        test_phase, "_run_workload", lambda *args, **kwargs: actions.append(("benchmark", args))
    )
    return SimpleNamespace(
        actions=actions,
        live=live,
        values=values,
        src=artifact_dir / "src",
        checkout=checkout,
        capture_kwargs=capture_kwargs,
    )


@pytest.mark.parametrize(
    "kind", ["Deployment", "LeaderWorkerSet", "InferenceService", "LLMInferenceService"]
)
def test_launch_preserves_every_authored_field_and_owns_cleanup(launch, kind):
    source = _manifest(kind)
    launch.checkout.path.write_text(yaml.safe_dump(source))
    if kind == "InferenceService":
        (launch.checkout.folder / "a-runtime.yml").write_text(
            yaml.safe_dump(_manifest("ServingRuntime"))
        )
    launch.checkout.snapshot()
    recipe = launch.checkout.recipe
    # Even old cache hints must not invoke model preparation or storage repair.
    recipe["model_cache"] = {"volume_name": "model"}
    test_phase._launch_recipe("synthetic", recipe)
    raw_calls = [(args, kwargs) for args, kwargs in launch.actions if isinstance(args, tuple)]
    submitted = list(yaml.safe_load_all((launch.src / "submitted-bundle.yaml").read_bytes()))
    created = [
        json.loads(kwargs["input_text"]) for args, kwargs in raw_calls if args[0] == "create"
    ]
    assert created == submitted
    primary = next(doc for doc in submitted if doc["kind"] == kind)
    expected = copy.deepcopy(source)
    expected["metadata"]["namespace"] = "target"
    assert primary == expected
    assert any(action[0] == "benchmark" for action in launch.actions)
    deletions = [(args, kwargs) for args, kwargs in raw_calls if args[0] == "delete"]
    assert len(deletions) == len(created)
    assert all("/services/" not in args[1] for args, _kwargs in deletions)
    assert all(
        json.loads(kwargs["input_text"])["preconditions"]["uid"].startswith("created-")
        for _args, kwargs in deletions
    )
    assert len(list(launch.src.glob("*.yaml"))) == 3 + len(created)


@pytest.mark.parametrize("storage", ["pvc", "hostpath", "mixed"])
def test_lws_launch_preserves_authored_storage(launch, storage):
    source = _manifest("LeaderWorkerSet")
    for template in source["spec"]["leaderWorkerTemplate"].values():
        if not isinstance(template, dict):
            continue
        pod = template["spec"]
        if storage == "hostpath":
            pod["volumes"][0] = {
                "name": "model",
                "hostPath": {"path": "/var/lib/models/example", "type": "Directory"},
            }
            pod["containers"][0]["volumeMounts"][0]["readOnly"] = True
        elif storage == "mixed":
            pod["volumes"].append(
                {"name": "cache", "hostPath": {"path": "/var/lib/vllm", "type": "Directory"}}
            )
            pod["containers"][0]["volumeMounts"].append({"name": "cache", "mountPath": "/cache"})
        pod["nodeSelector"] = {"models.example.com/ready": "true"}
    launch.checkout.path.write_text(yaml.safe_dump(source))
    launch.checkout.snapshot()

    test_phase._launch_recipe("synthetic", launch.checkout.recipe)

    submitted = contract.load_documents((launch.src / "submitted-bundle.yaml").read_bytes())
    assert submitted[0]["spec"] == source["spec"]
    creates = [
        json.loads(kwargs["input_text"])
        for args, kwargs in launch.actions
        if isinstance(args, tuple) and args[0] == "create"
    ]
    assert creates == submitted
    assert [doc["kind"] for doc in creates] == ["LeaderWorkerSet"]
    assert any(action[0] == "benchmark" for action in launch.actions)


def _set_recipe_deployment(launch, deployment):
    path = launch.checkout.recipe["recipe_path"]
    authored = yaml.safe_load(path.read_text())
    authored["deployment"] = deployment
    path.write_text(yaml.safe_dump(authored))
    launch.checkout.snapshot()


def test_gpu_allocation_matching_topology_is_captured(launch):
    _set_recipe_deployment(launch, {"gpu_allocation": {"total_gpus": 1}})

    test_phase._launch_recipe("synthetic", launch.checkout.recipe)

    allocation = launch.capture_kwargs[0]["allocation"]
    assert allocation["declared"] == {"total_gpus": 1, "declared_by": "recipe"}
    assert allocation["topology"]["total_gpus"] == 1
    assert allocation["topology"]["kind"] == "Deployment"


def test_gpu_allocation_platform_override_is_the_effective_declaration(launch):
    _set_recipe_deployment(launch, {"gpu_allocation": {"total_gpus": 8}})
    override = launch.checkout.recipe["recipe_path"].parent / "platforms/vllm-v1.yaml"
    override.write_text(yaml.safe_dump({"gpu_allocation": {"total_gpus": 1}}))
    launch.checkout.snapshot()

    test_phase._launch_recipe("synthetic", launch.checkout.recipe)

    assert launch.capture_kwargs[0]["allocation"]["declared"] == {
        "total_gpus": 1,
        "declared_by": "platform-override",
    }


def test_gpu_allocation_declaration_mismatch_fails_before_artifacts(launch):
    _set_recipe_deployment(launch, {"gpu_allocation": {"total_gpus": 8}})

    with pytest.raises(ValueError, match="does not match"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)

    assert launch.actions == []
    assert not launch.src.exists()


@pytest.mark.parametrize(
    "location", [("template",), ("worker",), ("prefill", "template"), ("prefill", "worker")]
)
@pytest.mark.parametrize("hostpath", [{"path": "/do-not-print", "type": "Directory"}, {}, None])
def test_llmisvc_hostpath_rejected_before_artifacts_or_cluster_calls(launch, location, hostpath):
    source = _manifest("LLMInferenceService")
    pod = source["spec"]
    for key in location:
        pod = pod.setdefault(key, {})
    pod["volumes"] = [{"name": "model", "hostPath": hostpath}]
    launch.checkout.path.write_text(yaml.safe_dump(source))
    launch.checkout.snapshot()

    with pytest.raises(ValueError, match="LLMInferenceService.*hostPath") as error:
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)

    assert "/do-not-print" not in str(error.value)
    assert launch.actions == []
    assert not launch.src.exists()


def test_conflict_checks_all_objects_before_any_create(launch):
    launch.checkout.path.write_text(yaml.safe_dump(_manifest("InferenceService")))
    (launch.checkout.folder / "a-runtime.yml").write_text(
        yaml.safe_dump(_manifest("ServingRuntime"))
    )
    launch.checkout.snapshot()
    runtime = _manifest("ServingRuntime")
    launch.live[(test_phase._resource_type(runtime), runtime["metadata"]["name"])] = {
        "metadata": {"uid": "preexisting"}
    }
    with pytest.raises(RuntimeError, match="conflict"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not any(isinstance(args, tuple) for args, _kwargs in launch.actions)


def test_final_tamper_fails_before_any_create(launch, monkeypatch):
    writer = test_phase.write_bundle_artifacts

    def tamper(*args):
        metadata = writer(*args)
        (launch.src / "submitted-bundle.yaml").write_text(
            yaml.safe_dump(_manifest("LeaderWorkerSet"))
        )
        return metadata

    monkeypatch.setattr(test_phase, "write_bundle_artifacts", tamper)
    with pytest.raises(ValueError, match="hash mismatch"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not any(isinstance(args, tuple) for args, _kwargs in launch.actions)


def test_race_conflict_does_not_delete_racing_resource(launch, monkeypatch):
    def conflict(*args, **kwargs):
        launch.actions.append((args, kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr="AlreadyExists")

    monkeypatch.setattr(test_phase, "oc", conflict)
    with pytest.raises(RuntimeError, match="creation failed"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert [args[0] for args, _kwargs in launch.actions if isinstance(args, tuple)] == ["create"]


def test_partial_creation_cleans_only_proven_created_companion(launch, monkeypatch):
    launch.checkout.path.write_text(yaml.safe_dump(_manifest("InferenceService")))
    (launch.checkout.folder / "a-runtime.yml").write_text(
        yaml.safe_dump(_manifest("ServingRuntime"))
    )
    launch.checkout.snapshot()
    original = test_phase.oc

    def fail_primary(*args, **kwargs):
        body = json.loads(kwargs["input_text"])
        if args[0] == "create" and body["kind"] == "InferenceService":
            return SimpleNamespace(returncode=1, stdout="", stderr="admission failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(test_phase, "oc", fail_primary)
    with pytest.raises(RuntimeError, match="creation failed"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    deletes = [
        args for args, _kwargs in launch.actions if isinstance(args, tuple) and args[0] == "delete"
    ]
    assert len(deletes) == 1 and "/servingruntimes/authored-runtime" in deletes[0][1]


def test_replacement_uid_is_not_deleted(monkeypatch):
    created = _manifest()
    created["metadata"].update(namespace="target", uid="owned")
    monkeypatch.setattr(
        test_phase, "oc_get_json", lambda *args, **kwargs: {"metadata": {"uid": "replacement"}}
    )
    monkeypatch.setattr(
        test_phase, "oc", lambda *args, **kwargs: pytest.fail("must not delete replacement")
    )
    with pytest.raises(RuntimeError, match="UID changed"):
        test_phase._delete_created_resources("target", [created])


def _owned(
    kind,
    name,
    uid,
    owner_uid="root",
    owner_kind="LeaderWorkerSet",
    owner_version="leaderworkerset.x-k8s.io/v1",
):
    return {
        "apiVersion": "v1",
        "kind": kind,
        "metadata": {
            "name": name,
            "namespace": "target",
            "uid": uid,
            "ownerReferences": [
                {
                    "apiVersion": owner_version,
                    "kind": owner_kind,
                    "name": "authored",
                    "uid": owner_uid,
                    "controller": True,
                }
            ],
        },
    }


def test_endpoint_without_http_service_uses_only_owned_ready_leader(monkeypatch, tmp_path):
    primary = _manifest("LeaderWorkerSet")
    primary["metadata"].update(namespace="target", uid="root")
    leader = _owned("Pod", "leader", "pod-uid")
    leader["metadata"]["labels"] = {"leaderworkerset.sigs.k8s.io/worker-index": "0"}
    leader["status"] = {"podIP": "10.0.0.5", "conditions": [{"type": "Ready", "status": "True"}]}
    worker = copy.deepcopy(leader)
    worker["metadata"].update(
        name="worker", labels={"leaderworkerset.sigs.k8s.io/worker-index": "1"}
    )
    unrelated = copy.deepcopy(leader)
    unrelated["metadata"]["ownerReferences"][0]["uid"] = "not-this-run"
    unrelated["metadata"]["ownerReferences"][0]["kind"] = "UnknownController"
    calls = []

    def get(resource, **kwargs):
        calls.append(resource)
        if resource == "pods":
            return {"items": [leader, worker, unrelated]}
        assert resource == waiter.PRIMARY_RESOURCES["LeaderWorkerSet"]
        return primary

    monkeypatch.setattr(waiter, "oc_get_json", get)
    monkeypatch.setattr(
        waiter, "oc", lambda *args, **kwargs: pytest.fail("endpoint discovery must not mutate")
    )
    ctx = SimpleNamespace()
    args = SimpleNamespace(
        namespace="target",
        kind="LeaderWorkerSet",
        name="authored",
        uid="root",
        port=8000,
        artifact_dir=tmp_path,
    )
    waiter.resolve_endpoint.original_func(args, ctx)
    assert ctx.endpoint_url == "http://10.0.0.5:8000"
    assert "services" not in calls  # A portless operator headless Service is immaterial.


def test_owner_chain_checks_controller_uids_not_labels_or_name_prefix(monkeypatch):
    pod = _owned(
        "Pod",
        "authored-looks-related",
        "pod",
        owner_uid="rs",
        owner_kind="ReplicaSet",
        owner_version="apps/v1",
    )
    replica = _owned(
        "ReplicaSet", "authored", "rs", owner_kind="Deployment", owner_version="apps/v1"
    )
    monkeypatch.setattr(waiter, "oc_get_json", lambda *args, **kwargs: replica)
    assert waiter.owned_by(pod, "root", "target")
    replica["metadata"]["uid"] = "replacement-rs"
    assert not waiter.owned_by(pod, "root", "target")
    pod["metadata"].pop("ownerReferences")
    pod["metadata"]["labels"] = {"app": "authored", "forge.openshift.io/run": "authored"}
    assert not waiter.owned_by(pod, "root", "target")


@pytest.mark.parametrize("kind", ["InferenceService", "LLMInferenceService"])
def test_controller_url_is_not_repaired_or_given_a_guessed_port(kind):
    primary = _manifest(kind)
    url = "https://controller.example/v1"
    primary["status"] = {"url": url} if kind == "InferenceService" else {"address": {"url": url}}
    selected = waiter._status_endpoint(primary, namespace="target", name="authored")
    assert selected == {"url": url, "origin": None}


GATEWAY_NAMESPACE = "openshift-ingress"
GATEWAY_NAME = "openshift-ai-inference"
GATEWAY_SERVICE = "openshift-ai-inference-openshift-ai-inference"
INTERNAL_HOST = f"{GATEWAY_SERVICE}.{GATEWAY_NAMESPACE}.svc.cluster.local"

GATEWAY_ORIGIN = {
    "group": "gateway.networking.k8s.io",
    "kind": "Gateway",
    "name": GATEWAY_NAME,
    "namespace": GATEWAY_NAMESPACE,
}


def _gateway_address(url, origin=GATEWAY_ORIGIN):
    return {"url": url, "origin": dict(origin)}


def _listener(name, hostname, *, port=443, protocol="HTTPS", tls_secret="listener-tls"):
    listener = {
        "name": name,
        "protocol": protocol,
        "port": port,
        "hostname": hostname,
    }
    if tls_secret:
        listener["tls"] = {
            "mode": "Terminate",
            "certificateRefs": [{"name": tls_secret}],
        }
    return listener


def _listener_status(name, **overrides):
    conditions = {"ResolvedRefs": "True", "Accepted": "True", "Programmed": "True"}
    conditions.update(overrides)
    return {
        "name": name,
        "conditions": [
            {"type": condition, "status": status}
            for condition, status in conditions.items()
        ],
    }


def _gateway_document(listeners=None):
    listeners = listeners or [
        _listener("https", "inference-gateway.example", tls_secret="default-gateway-tls"),
        _listener("internal", INTERNAL_HOST, tls_secret="internal-tls"),
    ]
    return {
        "spec": {
            "gatewayClassName": GATEWAY_NAME,
            "listeners": listeners,
        },
        "status": {
            "conditions": [{"type": "Programmed", "status": "True"}],
            "listeners": [_listener_status(listener["name"]) for listener in listeners],
        },
    }


def _backing_service(name=GATEWAY_SERVICE, namespace=GATEWAY_NAMESPACE):
    return {"metadata": {"name": name, "namespace": namespace}}


def _advertised_addresses(namespace="target", name="authored"):
    """The six addresses an RHOAI 3.6 gateway-routed service publishes."""
    external = "https://inference-gateway.example"
    per_model = f"/{namespace}/{name}"
    publisher = f"/publishers/{namespace}/models/example/model"
    return [
        _gateway_address(f"{external}{per_model}"),
        _gateway_address(f"{external}{publisher}"),
        _gateway_address(f"{external}/"),
        _gateway_address(f"https://{INTERNAL_HOST}{per_model}"),
        _gateway_address(f"https://{INTERNAL_HOST}{publisher}"),
        _gateway_address(f"https://{INTERNAL_HOST}/"),
    ]


def test_gateway_endpoint_selects_internal_per_model_route(controller_endpoint):
    fixture = controller_endpoint
    fixture.primary["status"] = {"addresses": _advertised_addresses()}
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(fixture.args, ctx)

    expected = f"https://{INTERNAL_HOST}/target/authored"
    assert ctx.endpoint_url == expected
    # Publisher routes, gateway roots and the external plane are never read back.
    assert fixture.calls == [
        ("llminferenceservices.serving.kserve.io", "authored", "target"),
        ("gateway", GATEWAY_NAME, GATEWAY_NAMESPACE),
        ("services", None, GATEWAY_NAMESPACE),
    ]
    artifacts = fixture.args.artifact_dir / "artifacts"
    assert (artifacts / "endpoint.url").read_text() == expected + "\n"
    assert not (artifacts / "endpoint-service.json").exists()


def test_gateway_endpoint_rejects_a_host_no_listener_serves(controller_endpoint):
    fixture = controller_endpoint
    fixture.primary["status"] = {"addresses": _advertised_addresses()}
    # The pre-repair janus shape: only the external listener exists.
    fixture.gateway["spec"]["listeners"] = [
        _listener("https", "inference-gateway.example", tls_secret="default-gateway-tls")
    ]
    fixture.gateway["status"]["listeners"] = [_listener_status("https")]
    with pytest.raises(ValueError, match="no listener accepts"):
        waiter.resolve_endpoint.original_func(fixture.args, SimpleNamespace())
    assert not (fixture.args.artifact_dir / "artifacts/endpoint.url").exists()


ENDPOINT = f"https://{INTERNAL_HOST}/target/authored"


def _gateway_reader(gateway, services=(GATEWAY_SERVICE,)):
    def get(resource, *, name=None, namespace, **kwargs):
        assert namespace == GATEWAY_NAMESPACE
        if resource == "gateway":
            return gateway
        assert resource == "services"
        return {
            "items": [
                {"metadata": {"name": service, "namespace": namespace}}
                for service in services
            ]
        }

    return get


def test_gateway_validation_accepts_a_served_internal_host():
    gateway_check.validate_published_endpoint(
        ENDPOINT, GATEWAY_ORIGIN, get_json=_gateway_reader(_gateway_document())
    )


def test_gateway_validation_accepts_a_wildcard_listener():
    gateway = _gateway_document(
        [_listener("wildcard", f"*.{GATEWAY_NAMESPACE}.svc.cluster.local")]
    )
    gateway_check.validate_published_endpoint(
        ENDPOINT, GATEWAY_ORIGIN, get_json=_gateway_reader(gateway)
    )


def test_gateway_validation_reports_the_missing_internal_listener():
    gateway = _gateway_document(
        [_listener("https", "inference-gateway.example", tls_secret="default-gateway-tls")]
    )
    with pytest.raises(ValueError) as error:
        gateway_check.validate_published_endpoint(
            ENDPOINT, GATEWAY_ORIGIN, get_json=_gateway_reader(gateway)
        )
    message = str(error.value)
    assert f"no listener accepts {INTERNAL_HOST} on port 443 (HTTPS)" in message
    assert "- https: HTTPS/443 host=inference-gateway.example" in message
    assert "administrator-owned platform prerequisite" in message


def test_gateway_validation_reports_a_duplicate_backing_service():
    with pytest.raises(ValueError) as error:
        gateway_check.validate_published_endpoint(
            ENDPOINT,
            GATEWAY_ORIGIN,
            get_json=_gateway_reader(
                _gateway_document(), services=("aaa-stale", GATEWAY_SERVICE)
            ),
        )
    message = str(error.value)
    assert "2 Services carry" in message
    assert "alphabetically first one (aaa-stale)" in message


def test_gateway_validation_reports_a_foreign_published_service():
    with pytest.raises(ValueError, match="KServe publishes from"):
        gateway_check.validate_published_endpoint(
            ENDPOINT,
            GATEWAY_ORIGIN,
            get_json=_gateway_reader(_gateway_document(), services=("other-service",)),
        )


def test_gateway_validation_reports_a_failed_listener_condition():
    gateway = _gateway_document()
    gateway["status"]["listeners"] = [
        _listener_status("https"),
        _listener_status("internal", Programmed="False"),
    ]
    with pytest.raises(ValueError, match="listener internal: Programmed=False"):
        gateway_check.validate_published_endpoint(
            ENDPOINT, GATEWAY_ORIGIN, get_json=_gateway_reader(gateway)
        )


def test_gateway_validation_requires_certificate_refs_for_https():
    gateway = _gateway_document([_listener("internal", INTERNAL_HOST, tls_secret=None)])
    with pytest.raises(ValueError, match="without a certificateRefs entry"):
        gateway_check.validate_published_endpoint(
            ENDPOINT, GATEWAY_ORIGIN, get_json=_gateway_reader(gateway)
        )


def test_gateway_validation_reports_a_missing_gateway():
    with pytest.raises(ValueError, match="does not exist"):
        gateway_check.validate_published_endpoint(
            ENDPOINT, GATEWAY_ORIGIN, get_json=_gateway_reader(None)
        )


def test_gateway_validation_rejects_a_host_outside_the_gateway_namespace():
    url = "https://workload.target.svc.cluster.local/target/authored"
    with pytest.raises(ValueError, match="live in openshift-ingress"):
        gateway_check.validate_published_endpoint(
            url, GATEWAY_ORIGIN, get_json=_gateway_reader(_gateway_document())
        )


def test_gateway_endpoint_rejects_every_non_per_model_route(controller_endpoint):
    fixture = controller_endpoint
    internal = "authored-kserve.target.svc.cluster.local"
    fixture.primary["status"] = {
        "addresses": [
            _gateway_address(f"https://{internal}/publishers/target/models/example/model"),
            _gateway_address(f"https://{internal}/"),
            _gateway_address("https://inference-gateway.example/target/authored"),
            _gateway_address("https://inference-gateway.example/"),
        ]
    }
    with pytest.raises(ValueError) as error:
        waiter.resolve_endpoint.original_func(fixture.args, SimpleNamespace())
    message = str(error.value)
    assert "no internal per-model route /target/authored" in message
    assert "1 internal publisher route" in message
    assert "1 internal model-routing root" in message
    assert "1 external per-model route" in message
    # The diagnostic summarizes shapes and never echoes controller URLs.
    assert internal not in message
    assert "inference-gateway.example" not in message
    assert not (fixture.args.artifact_dir / "artifacts/endpoint.url").exists()


def test_gateway_endpoint_rejects_ambiguous_per_model_routes(controller_endpoint):
    fixture = controller_endpoint
    fixture.primary["status"] = {
        "addresses": [
            _gateway_address("https://first.target.svc.cluster.local/target/authored"),
            _gateway_address("https://second.target.svc.cluster.local/target/authored"),
        ]
    }
    with pytest.raises(ValueError, match="2 internal per-model routes"):
        waiter.resolve_endpoint.original_func(fixture.args, SimpleNamespace())
    assert not (fixture.args.artifact_dir / "artifacts/endpoint.url").exists()


def test_gateway_endpoint_explains_dropped_per_model_paths(controller_endpoint):
    fixture = controller_endpoint
    internal = "authored-kserve.target.svc.cluster.local"
    fixture.primary["status"] = {
        "addresses": [_gateway_address(f"https://{internal}/")],
        "conditions": [
            {
                "type": "PerModelPathsDropped",
                "status": "True",
                "reason": "EnabledOnService",
                "message": "model-based-routing-only drops per-model paths",
            }
        ],
    }
    with pytest.raises(ValueError) as error:
        waiter.resolve_endpoint.original_func(fixture.args, SimpleNamespace())
    message = str(error.value)
    assert "PerModelPathsDropped: model-based-routing-only drops per-model paths" in message
    assert internal not in message


def test_workload_service_status_needs_no_gateway_route(controller_endpoint):
    fixture = controller_endpoint
    # A controller without gateway routing publishes the workload Service alone.
    fixture.primary["status"] = {
        "addresses": [{"url": "https://workload.target.svc.cluster.local"}]
    }
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(fixture.args, ctx)
    assert ctx.endpoint_url == "https://workload.target.svc.cluster.local:8000"
    assert ("services", "workload", "target") in fixture.calls


@pytest.fixture
def controller_endpoint(monkeypatch, tmp_path):
    primary = _manifest("LLMInferenceService")
    primary["metadata"].update(namespace="target", uid="root")
    primary["status"] = {"addresses": [{"url": "https://workload.target.svc.cluster.local/v1"}]}
    service = _owned(
        "Service",
        "workload",
        "service-uid",
        owner_kind=primary["kind"],
        owner_version=primary["apiVersion"],
    )
    service["spec"] = {"ports": [{"name": "https", "port": 8000, "targetPort": 8443}]}
    calls = []
    gateway = _gateway_document()

    def get(resource, *, name=None, namespace, **kwargs):
        calls.append((resource, name, namespace))
        if resource == waiter.PRIMARY_RESOURCES[primary["kind"]]:
            assert namespace == "target"
            return primary
        if namespace == GATEWAY_NAMESPACE:
            if resource == "gateway":
                assert kwargs == {"ignore_not_found": True}
                return gateway
            assert resource == "services"
            return {"items": [_backing_service()]}
        assert namespace == "target"
        assert resource == "services"
        if name is None:
            return {"items": [service]}
        assert name == "workload"
        assert kwargs == {"ignore_not_found": True}
        return service

    monkeypatch.setattr(waiter, "oc_get_json", get)
    monkeypatch.setattr(
        waiter, "oc", lambda *a, **kw: pytest.fail("endpoint discovery must not mutate")
    )
    args = SimpleNamespace(
        namespace="target",
        kind=primary["kind"],
        name="authored",
        uid="root",
        port=9999,
        artifact_dir=tmp_path,
    )
    return SimpleNamespace(
        primary=primary,
        service=service,
        args=args,
        calls=calls,
        gateway=gateway,
    )


@pytest.mark.parametrize(
    "host",
    [
        "workload.target.svc.cluster.local",
        "workload.target.svc",
        "workload.target.svc.cluster.local.",
    ],
)
@pytest.mark.parametrize("explicit", [False, True])
def test_internal_status_endpoint_uses_owned_service_port(controller_endpoint, host, explicit):
    fixture = controller_endpoint
    url = f"https://{host}" + (":8000" if explicit else "") + "/v1/models;revision"
    fixture.primary["status"]["addresses"][0]["url"] = url
    fixture.service["metadata"]["annotations"] = {"private": "do-not-publish"}
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(fixture.args, ctx)
    assert ctx.endpoint_url == f"https://{host}:8000/v1/models;revision"
    assert ("services", "workload", "target") in fixture.calls
    artifacts = fixture.args.artifact_dir / "artifacts"
    assert (artifacts / "endpoint.url").read_text() == ctx.endpoint_url + "\n"
    evidence = json.loads((artifacts / "endpoint-service.json").read_text())
    assert evidence["controller_url"] == url
    assert evidence["endpoint_url"] == ctx.endpoint_url
    assert evidence["primary_uid"] == "root"
    assert evidence["service"]["metadata"]["uid"] == "service-uid"
    assert evidence["selected_port"] == {"name": "https", "port": 8000, "targetPort": 8443}
    assert "do-not-publish" not in (artifacts / "endpoint-service.json").read_text()


@pytest.mark.parametrize("kind", ["InferenceService", "LLMInferenceService"])
def test_external_status_endpoint_does_not_read_backend_service(controller_endpoint, kind):
    fixture = controller_endpoint
    url = "https://controller.example/v1"
    fixture.primary["kind"] = fixture.args.kind = kind
    fixture.primary["status"] = (
        {"url": url} if kind == "InferenceService" else {"addresses": [{"url": url}]}
    )
    fixture.primary["status"]["workloads"] = {"service": {"kind": "Service", "name": "workload"}}
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(fixture.args, ctx)
    assert ctx.endpoint_url == url
    assert len(fixture.calls) == 1


@pytest.mark.parametrize(
    "invalid", ["missing", "owner", "unowned", "namespace", "name", "cross-namespace"]
)
def test_internal_status_endpoint_rejects_unverified_service(controller_endpoint, invalid):
    fixture = controller_endpoint
    if invalid == "missing":
        fixture.service.clear()
    elif invalid == "owner":
        fixture.service["metadata"]["ownerReferences"][0]["uid"] = "another-run"
    elif invalid == "unowned":
        fixture.service["metadata"]["ownerReferences"] = []
    elif invalid == "cross-namespace":
        fixture.primary["status"]["addresses"][0]["url"] = (
            "https://workload.other.svc.cluster.local"
        )
    else:
        fixture.service["metadata"][invalid] = "unrelated"
    with pytest.raises(ValueError, match="Service.*(ownership|namespace)"):
        waiter.resolve_endpoint.original_func(fixture.args, SimpleNamespace())
    assert not (fixture.args.artifact_dir / "artifacts/endpoint.url").exists()


@pytest.mark.parametrize(
    "ports, suffix, expected",
    [
        (
            [
                {"name": "https", "port": 443},
                {"name": "https-alt", "appProtocol": "https", "port": 8000},
            ],
            "",
            "",
        ),
        ([{"name": "https", "port": 8000}, {"name": "http", "port": 80}], "", ":8000"),
        ([{"name": "serving", "appProtocol": "https", "port": 8443}], "", ":8443"),
        ([{"port": 8443}], ":8443", ":8443"),
        (
            [
                {"name": "https", "port": 8000},
                {"name": "https-alt", "appProtocol": "https", "port": 8443},
            ],
            ":8443",
            ":8443",
        ),
    ],
)
def test_internal_status_endpoint_selects_port_from_url_and_service(
    controller_endpoint, ports, suffix, expected
):
    fixture = controller_endpoint
    fixture.service["spec"]["ports"] = ports
    fixture.primary["status"]["addresses"][0]["url"] = f"https://workload.target.svc{suffix}/v1"
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(fixture.args, ctx)
    assert ctx.endpoint_url == f"https://workload.target.svc{expected}/v1"


@pytest.mark.parametrize(
    "ports, suffix",
    [
        ([{"name": "https", "port": 8000}], ":443"),
        (
            [
                {"name": "https", "port": 8000},
                {"name": "other", "appProtocol": "https", "port": 8443},
            ],
            "",
        ),
        ([{"name": "http", "port": 8000}], ""),
        ([{"name": "https", "port": 8000, "protocol": "UDP"}], ""),
        ([{"port": 8000}], ""),
        ([], ""),
    ],
)
def test_internal_status_endpoint_rejects_unsupported_or_ambiguous_ports(
    controller_endpoint, ports, suffix
):
    fixture = controller_endpoint
    fixture.service["spec"]["ports"] = ports
    fixture.primary["status"]["addresses"][0]["url"] = f"https://workload.target.svc{suffix}"
    with pytest.raises(ValueError, match="Service.*port"):
        waiter.resolve_endpoint.original_func(fixture.args, SimpleNamespace())
    assert not (fixture.args.artifact_dir / "artifacts/endpoint.url").exists()


def test_controller_without_status_url_uses_owned_service(controller_endpoint):
    fixture = controller_endpoint
    fixture.primary["status"] = {}
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(fixture.args, ctx)
    assert ctx.endpoint_url == "https://workload.target.svc.cluster.local:8000"
    assert ("services", None, "target") in fixture.calls


def test_service_free_deployment_uses_owned_ready_pod(monkeypatch, tmp_path):
    primary = _manifest("Deployment")
    primary["metadata"].update(namespace="target", uid="root")
    pod = _owned("Pod", "server", "pod", owner_kind="Deployment", owner_version="apps/v1")
    pod["status"] = {"podIP": "10.0.0.5", "conditions": [{"type": "Ready", "status": "True"}]}

    def get(resource, **kwargs):
        if resource == waiter.PRIMARY_RESOURCES["Deployment"]:
            return primary
        assert resource == "pods"  # Service-free discovery never queries Services.
        return {"items": [pod]}

    monkeypatch.setattr(waiter, "oc_get_json", get)
    args = SimpleNamespace(
        namespace="target",
        kind="Deployment",
        name="authored",
        uid="root",
        port=8000,
        artifact_dir=tmp_path,
    )
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(args, ctx)
    assert ctx.endpoint_url == "http://10.0.0.5:8000"


def _runtime_capture_objects(kind):
    primary = _manifest(kind)
    primary["metadata"].update(namespace="target", uid="root")
    if kind == "LeaderWorkerSet":
        templates = primary["spec"]["leaderWorkerTemplate"]
        specs = [templates[key]["spec"] for key in ("leaderTemplate", "workerTemplate")]
        names = ["vllm-leader", "vllm-worker"]
    elif kind == "LLMInferenceService":
        specs = [primary["spec"]["template"]]
        names = ["main"]
    else:
        specs = [primary["spec"]["template"]["spec"]]
        names = ["vllm"]
    pods = []
    for index, (spec, name) in enumerate(zip(specs, names, strict=True)):
        spec["containers"][0]["name"] = name
        pod = _owned(
            "Pod",
            f"owned-{index}",
            f"pod-{index}",
            owner_kind=kind,
            owner_version=primary["apiVersion"],
        )
        pod["spec"] = copy.deepcopy(spec)
        # An admitted-only field must remain separate from the authored primary
        # and must never be printed into run.log by runtime attribution capture.
        pod["spec"]["containers"][0]["env"].append(
            {"name": "ADMISSION_ONLY", "value": "do-not-log-env"}
        )
        pod["status"] = {
            "containerStatuses": [
                {
                    "containerID": f"cri-o://container-{index}",
                    "image": spec["containers"][0]["image"],
                    "imageID": "quay.io/example/server@sha256:" + "c" * 64,
                    "name": name,
                    "ready": True,
                }
            ]
        }
        pods.append(pod)
    return primary, pods


@pytest.fixture
def lws_owner_chain(monkeypatch):
    primary, pods = _runtime_capture_objects("LeaderWorkerSet")
    leader, worker = pods
    leader["metadata"]["name"] = "authored-0"
    worker["metadata"]["name"] = "authored-0-1"
    leader_set = _owned("StatefulSet", "authored", "leader-set")
    leader_set["apiVersion"] = "apps/v1"
    worker_set = _owned(
        "StatefulSet", "authored-0", "worker-set", leader["metadata"]["uid"], "Pod", "v1"
    )
    worker_set["apiVersion"] = "apps/v1"
    worker_set["metadata"]["ownerReferences"][0]["name"] = leader["metadata"]["name"]
    for index, (pod, parent) in enumerate(zip(pods, [leader_set, worker_set], strict=True)):
        pod["metadata"]["ownerReferences"] = [
            {
                "apiVersion": parent["apiVersion"],
                "kind": parent["kind"],
                "name": parent["metadata"]["name"],
                "uid": parent["metadata"]["uid"],
                "controller": True,
            }
        ]
        pod["metadata"]["labels"] = {"leaderworkerset.sigs.k8s.io/worker-index": str(index)}
        pod["status"].update(
            podIP=f"10.0.0.{index + 5}", conditions=[{"type": "Ready", "status": "True"}]
        )
    unrelated = copy.deepcopy(worker)
    unrelated["metadata"].update(name="authored-0-unrelated", uid="unrelated", ownerReferences=[])
    objects = {
        ("pods", leader["metadata"]["name"]): copy.deepcopy(leader),
        ("statefulsets.apps", "authored"): leader_set,
        ("statefulsets.apps", "authored-0"): worker_set,
        (waiter.PRIMARY_RESOURCES["LeaderWorkerSet"], "authored"): primary,
    }
    calls = []

    def get(resource, *, namespace, name=None, **kwargs):
        assert namespace == "target"
        calls.append((resource, name))
        if name is None:
            assert resource in {"pods", "deployments.apps"}
            return {"items": [*pods, unrelated] if resource == "pods" else []}
        if resource in {"pods", "statefulsets.apps"}:
            assert kwargs == {"ignore_not_found": True}
        return objects.get((resource, name))

    monkeypatch.setattr(waiter, "oc_get_json", get)
    monkeypatch.setattr(test_phase, "oc_get_json", get)
    return SimpleNamespace(primary=primary, pods=pods, objects=objects, calls=calls)


@pytest.mark.parametrize("extra_noncontroller", [False, True])
def test_owned_pods_follows_complete_lws_chain(lws_owner_chain, extra_noncontroller):
    chain = lws_owner_chain
    if extra_noncontroller:
        chain.objects[("pods", "authored-0")]["metadata"]["ownerReferences"].append(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "name": "other",
                "uid": "other",
                "controller": False,
            }
        )
    assert waiter.owned_pods("target", "root") == chain.pods
    assert chain.calls == [
        ("pods", None),
        ("statefulsets.apps", "authored"),
        ("statefulsets.apps", "authored-0"),
        ("pods", "authored-0"),
    ]


@pytest.mark.parametrize(
    "invalid",
    [
        "namespace",
        "namespace-missing",
        "uid-missing",
        "replacement",
        "missing",
        "cycle",
        "controller-missing",
        "controller-false",
        "controller-not-bool",
        "controller-multiple",
        "owner-uid-missing",
        "owner-version",
        "owner-kind",
    ],
)
def test_owned_pods_rejects_invalid_nested_pod_owner(lws_owner_chain, invalid):
    chain = lws_owner_chain
    metadata = chain.objects[("pods", "authored-0")]["metadata"]
    owner = metadata["ownerReferences"][0]
    if invalid == "namespace":
        metadata["namespace"] = "elsewhere"
    elif invalid == "namespace-missing":
        metadata.pop("namespace")
    elif invalid == "uid-missing":
        metadata.pop("uid")
    elif invalid == "replacement":
        metadata["uid"] = "replacement-leader"
    elif invalid == "missing":
        chain.objects.pop(("pods", "authored-0"))
    elif invalid == "cycle":
        owner.update(name="authored-0", uid="worker-set")
    elif invalid == "controller-missing":
        owner.pop("controller")
    elif invalid == "controller-false":
        owner["controller"] = False
    elif invalid == "controller-not-bool":
        owner["controller"] = "true"
    elif invalid == "controller-multiple":
        metadata["ownerReferences"].append(dict(owner, uid="other-controller"))
    elif invalid == "owner-uid-missing":
        owner.pop("uid")
    elif invalid == "owner-version":
        owner["apiVersion"] = "unknown/v1"
    else:
        owner["kind"] = "UnknownController"
    assert waiter.owned_pods("target", "root") == [chain.pods[0]]
    assert ("pods", "authored-0") in chain.calls
    assert len(chain.calls) == 4  # Cycles terminate without fetching any owner twice.


def test_pod_ownership_does_not_expand_supported_primaries(monkeypatch):
    assert set(waiter.PRIMARY_RESOURCES) == contract.PRIMARY_KINDS
    monkeypatch.setattr(
        waiter, "oc_get_json", lambda *args, **kwargs: pytest.fail("must not fetch a Pod primary")
    )
    with pytest.raises(KeyError):
        waiter.get_primary("target", "Pod", "authored-0", "pod-0")


def test_endpoint_with_complete_lws_chain_still_selects_only_leader(lws_owner_chain, tmp_path):
    args = SimpleNamespace(
        namespace="target",
        kind="LeaderWorkerSet",
        name="authored",
        uid="root",
        port=8000,
        artifact_dir=tmp_path,
    )
    ctx = SimpleNamespace()
    waiter.resolve_endpoint.original_func(args, ctx)
    assert ctx.endpoint_url == "http://10.0.0.5:8000"
    assert ("pods", "authored-0") in lws_owner_chain.calls
    assert (tmp_path / "artifacts/endpoint.url").read_text() == ctx.endpoint_url + "\n"


def _capture_environment(monkeypatch, tmp_path):
    test_dir = tmp_path / "01__test" / "001__inference_playbooks_test_dir"
    test_dir.mkdir(parents=True)
    if "ARTIFACT_DIR" in vars(test_phase.env):
        monkeypatch.delattr(test_phase.env, "ARTIFACT_DIR")
    monkeypatch.setattr(test_phase.env, "_GLOBAL_ARTIFACT_DIR", test_dir)
    monkeypatch.setattr(test_phase.env._tls_artifact_dir, "val", test_dir, raising=False)
    monkeypatch.setenv("ARTIFACT_DIR", str(test_dir))
    return test_dir


def test_capture_complete_lws_chain_saves_leader_and_worker(lws_owner_chain, monkeypatch, tmp_path):
    test_dir = _capture_environment(monkeypatch, tmp_path)
    chain = lws_owner_chain
    original = copy.deepcopy(chain.primary)
    calls = []

    def logs(*args, **kwargs):
        calls.append((args, kwargs))
        kwargs["stdout_dest"].write_text(f"logs for {args[1]}\n")

    monkeypatch.setattr(test_phase, "oc", logs)
    test_phase._capture_created_recipe("target", [chain.primary])
    captures = list(test_dir.glob("*__capture_lws_state"))
    assert len(captures) == 1
    directory = captures[0] / "artifacts"
    assert {path.name for path in directory.iterdir()} == {
        "leaderworkerset.yaml",
        "leaderworkerset.pods.yaml",
        "leaderworkerset.deployments.yaml",
        "leaderworkerset.authored-0.log",
        "leaderworkerset.authored-0-1.log",
    }
    assert yaml.safe_load((directory / "leaderworkerset.yaml").read_text()) == original
    assert yaml.safe_load((directory / "leaderworkerset.pods.yaml").read_text()) == {
        "apiVersion": "v1",
        "kind": "List",
        "items": chain.pods,
    }
    for pod, (args, kwargs) in zip(chain.pods, calls, strict=True):
        name = pod["metadata"]["name"]
        assert args == ("logs", name, "-n", "target", "--all-containers=true")
        assert kwargs == {
            "check": False,
            "log_stdout": False,
            "log_stderr": False,
            "stdout_dest": directory / f"leaderworkerset.{name}.log",
        }
        assert kwargs["stdout_dest"].read_text() == f"logs for {name}\n"
    assert chain.primary == original
    assert test_phase.env.ARTIFACT_DIR == test_dir


def test_capture_writes_allocation_from_reconciled_lws_topology(
    lws_owner_chain, monkeypatch, tmp_path
):
    test_dir = _capture_environment(monkeypatch, tmp_path)
    chain = lws_owner_chain
    monkeypatch.setattr(test_phase, "oc", lambda *args, **kwargs: None)
    topology = gpu_allocation.deployment_gpu_topology(chain.primary)
    allocation = {
        "test_dir": test_dir,
        "topology": topology,
        "declared": {"total_gpus": 2, "declared_by": "recipe"},
        "recipe_id": "synthetic",
        "recipe_path": "models/model/recipes/recipe/recipe.yaml",
        "recipe_revision": "a" * 40,
        "platform": {"stack": "vllm", "version": "v1"},
        "source_bundle_sha256": "b" * 64,
        "submitted_bundle_sha256": "c" * 64,
    }

    test_phase._capture_created_recipe("target", [chain.primary], allocation=allocation)

    record = json.loads((test_dir / "allocation.json").read_text())
    assert record["deployment"]["total_gpus"] == 2
    assert record["deployment"]["scope"] == "deployment"
    assert record["deployment"]["declared_total_gpus"] == 2
    assert {
        (role["role"], role["component"]): (role["replicas"], role["total_gpus"])
        for role in record["deployment"]["roles"]
    } == {("decode", "leader"): (1, 1), ("decode", "worker"): (1, 1)}
    captures = list(test_dir.glob("*__capture_lws_state"))
    assert len(captures) == 1
    assert record["provenance"]["evidence"]["runtime_pods"]["path"] == (
        f"{captures[0].name}/artifacts/leaderworkerset.pods.yaml"
    )
    assert record["provenance"]["evidence"]["runtime_pods"]["sha256"] == (
        hashlib.sha256(
            (captures[0] / "artifacts/leaderworkerset.pods.yaml").read_bytes()
        ).hexdigest()
    )


def test_capture_rejects_observed_allocation_mismatch_before_publishing(
    lws_owner_chain, monkeypatch, tmp_path
):
    test_dir = _capture_environment(monkeypatch, tmp_path)
    chain = lws_owner_chain
    monkeypatch.setattr(test_phase, "oc", lambda *args, **kwargs: None)
    chain.pods[0]["spec"]["containers"][0]["resources"]["limits"]["nvidia.com/gpu"] = 8
    allocation = {
        "test_dir": test_dir,
        "topology": gpu_allocation.deployment_gpu_topology(chain.primary),
        "declared": {"total_gpus": 2, "declared_by": "recipe"},
        "recipe_id": "synthetic",
        "recipe_path": "models/model/recipes/recipe/recipe.yaml",
        "recipe_revision": "a" * 40,
        "platform": {"stack": "vllm", "version": "v1"},
        "source_bundle_sha256": "b" * 64,
        "submitted_bundle_sha256": "c" * 64,
    }

    with pytest.raises(ValueError, match="does not match"):
        test_phase._capture_created_recipe("target", [chain.primary], allocation=allocation)

    assert not (test_dir / "allocation.json").exists()


@pytest.mark.parametrize("kind", ["LeaderWorkerSet", "LLMInferenceService", "Deployment"])
def test_capture_preserves_consumer_locations_and_runtime_protocol(
    monkeypatch, tmp_path, caplog, kind
):
    test_dir = _capture_environment(monkeypatch, tmp_path)
    primary, pods = _runtime_capture_objects(kind)
    original = copy.deepcopy(primary)
    unrelated = copy.deepcopy(pods[0])
    unrelated["metadata"].update(name="authored-unrelated", uid="unrelated", ownerReferences=[])
    unrelated["status"]["containerStatuses"][0]["imageID"] = "quay.io/unrelated@sha256:" + "d" * 64

    def get(resource, **kwargs):
        if resource == "pods":
            return {"items": [*pods, unrelated]}
        if resource == "deployments.apps" and "name" not in kwargs:
            return {"items": []}
        assert resource == test_phase._resource_type(primary)
        return primary

    monkeypatch.setattr(test_phase, "oc_get_json", get)
    monkeypatch.setattr(waiter, "oc_get_json", get)
    calls = []
    monkeypatch.setattr(test_phase, "oc", lambda *args, **kwargs: calls.append((args, kwargs)))
    caplog.set_level(logging.INFO, logger=test_phase.__name__)
    run_log = test_dir.parent / "run.log"
    handler = logging.FileHandler(run_log)
    test_phase.logger.addHandler(handler)
    try:
        # Exercise the real capture callback, real NextArtifactDir and real UID
        # filtering; only Kubernetes responses/log commands are mocked.
        test_phase._capture_created_recipe("target", [primary])
    finally:
        test_phase.logger.removeHandler(handler)
        handler.close()
    if kind == "Deployment":
        directory = test_dir / "artifacts"
        log = run_log.read_text()
        # deployment_serving_values splits run.log on a plain containerID key,
        # then requires these observed ready image/name/imageID fields.
        blocks = re.split(r"(?m)^\s*containerID:", log)[1:]
        assert len(blocks) == 1
        assert re.search(r"(?m)^\s*image: quay.io/example/server:pinned$", blocks[0])
        assert (
            re.search(r"(?m)^\s*imageID: \S*@(sha256:[a-f0-9]{64})$", blocks[0])[1]
            == "sha256:" + "c" * 64
        )
        assert re.search(r"(?m)^\s*name: vllm$", blocks[0])
        assert re.search(r"(?m)^\s*ready: true$", blocks[0])
        assert "do-not-log-env" not in log and "env:" not in log and "Secret" not in log
        assert "d" * 64 not in log
    else:
        capture_name = "lws" if kind == "LeaderWorkerSet" else "llmisvc"
        captures = [
            path
            for path in test_dir.iterdir()
            if path.is_dir() and re.fullmatch(r"\d+__capture_" + capture_name + "_state", path.name)
        ]
        assert len(captures) == 1
        directory = captures[0] / "artifacts"
        assert not (test_dir / "artifacts").exists()
    stem = kind.lower()
    assert yaml.safe_load((directory / f"{stem}.yaml").read_bytes())["metadata"]["uid"] == "root"
    captured = yaml.safe_load((directory / f"{stem}.pods.yaml").read_bytes())
    assert captured["kind"] == "List"
    assert captured["items"] == pods
    assert all(
        status["ready"] is True and status["imageID"].endswith("sha256:" + "c" * 64)
        for pod in captured["items"]
        for status in pod["status"]["containerStatuses"]
    )
    assert primary == original  # Capturing admission observations never changes the source.
    assert test_phase.env.ARTIFACT_DIR == test_dir
    assert [args[1] for args, _kwargs in calls] == [pod["metadata"]["name"] for pod in pods]
    assert all(kwargs["log_stdout"] is False for _args, kwargs in calls)
    assert "do-not-log-env" not in caplog.text


@pytest.mark.parametrize("kind", ["LeaderWorkerSet", "LLMInferenceService", "Deployment"])
def test_runtime_capture_rejects_replacement_before_creating_capture(monkeypatch, tmp_path, kind):
    test_dir = _capture_environment(monkeypatch, tmp_path)
    primary, _pods = _runtime_capture_objects(kind)
    replacement = copy.deepcopy(primary)
    replacement["metadata"]["uid"] = "replacement"
    monkeypatch.setattr(test_phase, "oc_get_json", lambda *args, **kwargs: replacement)
    monkeypatch.setattr(
        waiter, "owned_pods", lambda *args: pytest.fail("replacement must not be captured")
    )
    with pytest.raises(RuntimeError, match="capture UID changed"):
        test_phase._capture_created_recipe("target", [primary])
    assert list(test_dir.iterdir()) == []


@pytest.mark.parametrize("namespace", [None, "", "different"])
def test_launch_requires_explicit_selected_matching_namespace(launch, namespace):
    primary = _manifest()
    primary["metadata"]["namespace"] = "target"
    launch.checkout.path.write_text(yaml.safe_dump(primary))
    launch.checkout.snapshot()
    launch.values["inference_playbooks.namespace"] = namespace
    with pytest.raises(ValueError, match="namespace"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not launch.src.exists()
    assert not launch.actions


def test_forbidden_rdma_override_fails_before_artifacts_or_cluster_calls(launch):
    launch.values["inference_playbooks.rdma_resource"] = "different.example/rdma"
    with pytest.raises(ValueError, match="RDMA"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not launch.src.exists()
    assert not launch.actions


def test_preexisting_lws_operator_service_is_not_adopted(launch):
    launch.checkout.path.write_text(yaml.safe_dump(_manifest("LeaderWorkerSet")))
    launch.checkout.snapshot()
    launch.live[("services", "authored")] = {"metadata": {"uid": "unrelated"}}
    with pytest.raises(RuntimeError, match="operator Service name conflicts"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not any(isinstance(args, tuple) for args, _kwargs in launch.actions)


def test_missing_namespace_is_not_provisioned(launch, monkeypatch):
    def forbidden(*args, **kwargs):
        raise RuntimeError("namespace unavailable")

    monkeypatch.setattr(test_phase, "oc_get_json", forbidden)
    with pytest.raises(RuntimeError, match="namespace unavailable"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not any(isinstance(args, tuple) for args, _kwargs in launch.actions)


def test_success_response_without_uid_never_triggers_guessed_cleanup(launch, monkeypatch):
    monkeypatch.setattr(
        test_phase,
        "oc",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(_manifest()), stderr=""
        ),
    )
    with pytest.raises(RuntimeError, match="ownership proof"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert launch.live == {}


def test_uid_precondition_is_sent_even_if_replacement_races_after_read(monkeypatch):
    created = _manifest()
    created["metadata"].update(namespace="target", uid="owned")
    monkeypatch.setattr(test_phase, "oc_get_json", lambda *args, **kwargs: created)
    requests = []

    def raced(*args, **kwargs):
        requests.append(json.loads(kwargs["input_text"]))
        return SimpleNamespace(returncode=1, stdout="", stderr="Conflict: UID precondition failed")

    monkeypatch.setattr(test_phase, "oc", raced)
    with pytest.raises(RuntimeError, match="UID-preconditioned deletion failed"):
        test_phase._delete_created_resources("target", [created])
    assert requests[0]["preconditions"] == {"uid": "owned"}


@pytest.mark.parametrize(
    "url",
    [
        "http://user:do-not-print@example.test",
        "https://example.test?token=do-not-print",
        "file:///tmp/work",
        "http://example:bad-port",
        "http://[broken]",
    ],
)
def test_invalid_or_credentialed_status_endpoint_is_not_logged(url):
    primary = _manifest("InferenceService")
    primary["status"] = {"url": url}
    with pytest.raises(ValueError) as error:
        waiter._status_endpoint(primary, namespace="target", name="authored")
    assert "do-not-print" not in str(error.value)


@pytest.mark.parametrize("kind", ["Deployment", "LeaderWorkerSet"])
def test_ambiguous_pod_endpoint_fails_instead_of_selecting_first(monkeypatch, tmp_path, kind):
    primary = _manifest(kind)
    primary["metadata"].update(namespace="target", uid="root")
    pod = _owned("Pod", "first", "pod")
    pod["metadata"]["labels"] = {"leaderworkerset.sigs.k8s.io/worker-index": "0"}
    pod["status"] = {"podIP": "10.0.0.5", "conditions": [{"type": "Ready", "status": "True"}]}
    monkeypatch.setattr(waiter, "get_primary", lambda *args: primary)
    monkeypatch.setattr(waiter, "owned_pods", lambda *args: [pod, copy.deepcopy(pod)])
    args = SimpleNamespace(
        namespace="target", kind=kind, name="authored", uid="root", port=8000, artifact_dir=tmp_path
    )
    with pytest.raises(ValueError, match="Multiple owned endpoint pods"):
        waiter.resolve_endpoint.original_func(args, SimpleNamespace())


def test_portless_headless_service_is_not_an_http_endpoint():
    service = _owned("Service", "authored", "service")
    service["spec"] = {"clusterIP": "None"}
    assert waiter._service_endpoint(service, "target", 8000) is None


def test_mapping_order_is_not_a_workload_change():
    source = [_manifest()]
    submitted = contract.normalized_documents(source, "target")
    submitted[0] = dict(reversed(list(submitted[0].items())))
    contract.assert_submission(source, submitted, "target")


def test_cannot_narrow_multidocument_file_to_primary(checkout):
    checkout.path.write_text(
        yaml.safe_dump_all(
            [_manifest(), {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "authored"}}]
        )
    )
    checkout.snapshot()
    with pytest.raises(ValueError, match="Unsupported"):
        contract.load_source_bundle(checkout.root, checkout.recipe, checkout.path)


def test_valid_multidocument_file_records_complete_document_count(checkout):
    checkout.path.write_text(
        yaml.safe_dump_all([_manifest("InferenceService"), _manifest("ServingRuntime")])
    )
    checkout.snapshot()
    bundle = contract.load_source_bundle(checkout.root, checkout.recipe, checkout.path)
    assert len(bundle["documents"]) == 2
    assert bundle["source_files"][0]["document_count"] == 2


def test_authored_name_cannot_overwrite_fixed_bundle_artifacts(launch):
    source = _manifest("LLMInferenceService")
    source["metadata"]["name"] = "source-bundle"
    launch.checkout.path.write_text(yaml.safe_dump(source))
    launch.checkout.snapshot()
    test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    recorded_source = yaml.safe_load((launch.src / "source-bundle.yaml").read_bytes())
    assert recorded_source == source
    assert (launch.src / "launch-source-bundle.yaml").is_file()


@pytest.mark.parametrize(
    "value",
    [
        "__missing__",
        None,
        "",
        "  ",
        123,
        [],
        {},
        "not-an-artifact.yaml",
        "../outside.yaml",
        "./models/model/recipes/recipe/manifests/vllm-v1/b-server.yaml",
        "models/model/recipes/recipe/recipe.yaml",
    ],
)
def test_every_selected_launch_requires_explicit_canonical_manifest_path(launch, value):
    if value == "__missing__":
        launch.values.pop("inference_playbooks.manifest_path")
    else:
        launch.values["inference_playbooks.manifest_path"] = value
    with pytest.raises(ValueError, match="manifest_path"):
        test_phase._launch_recipe("synthetic", launch.checkout.recipe)
    assert not launch.actions
    assert not launch.src.exists()


@pytest.mark.parametrize("value", ["__missing__", None, "", "  ", 123])
def test_selected_recipe_without_explicit_path_fails_at_entrypoint(checkout, monkeypatch, value):
    values = {"inference_playbooks.recipe": "model/recipes/recipe"}
    if value != "__missing__":
        values["inference_playbooks.manifest_path"] = value
    monkeypatch.setattr(test_phase.foreign_repository, "initialize", lambda: checkout.root)
    monkeypatch.setattr(
        test_phase.config, "project", SimpleNamespace(get_config=lambda key: values.get(key))
    )
    monkeypatch.setattr(
        test_phase,
        "_load_recipe_metadata",
        lambda *args: pytest.fail("missing path must fail before source selection"),
    )
    monkeypatch.setattr(test_phase, "oc", lambda *args, **kwargs: pytest.fail("must not submit"))
    with pytest.raises(ValueError, match="requires an explicit nonempty"):
        test_phase.do_test()


def test_even_single_platform_bundle_cannot_be_inferred(checkout):
    with pytest.raises(ValueError, match="cannot be inferred"):
        contract.load_source_bundle(checkout.root, checkout.recipe)


def test_catalog_only_validation_does_not_require_path_or_launch(checkout, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(test_phase.foreign_repository, "initialize", lambda: checkout.root)
    monkeypatch.setattr(test_phase.config, "project", SimpleNamespace(get_config=lambda key: None))
    monkeypatch.setattr(
        test_phase, "load_recipe_catalog", lambda root: calls.append("catalog") or {}
    )
    monkeypatch.setattr(test_phase.env, "NextArtifactDir", lambda name: nullcontext())
    monkeypatch.setattr(test_phase, "create_custom_test_metadata", lambda recipe_id: tmp_path)
    monkeypatch.setattr(test_phase, "update_test_labels_with_timing", lambda *args: None)
    monkeypatch.setattr(test_phase, "update_test_labels_with_status", lambda *args: None)
    monkeypatch.setattr(
        test_phase, "_launch_recipe", lambda *args: pytest.fail("catalog-only must not launch")
    )
    assert test_phase.do_test() == 0
    assert calls == ["catalog"]


def test_waiter_entrypoint_runs_real_dsl_with_mocked_cluster(monkeypatch, tmp_path):
    import projects.core.dsl.runtime as runtime

    importlib.reload(waiter)  # Register tasks even when neighboring DSL tests reset the manager.
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    if "ARTIFACT_DIR" in vars(test_phase.env):
        monkeypatch.delattr(test_phase.env, "ARTIFACT_DIR")
    monkeypatch.setattr(test_phase.env, "_GLOBAL_ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(test_phase.env._tls_artifact_dir, "val", tmp_path, raising=False)
    # Do not persist the invoking developer's environment in offline test artifacts.
    monkeypatch.setattr(runtime, "_generate_env_file", lambda *args: None)
    primary = _manifest("InferenceService")
    primary["metadata"].update(namespace="target", uid="owned")
    primary["status"] = {"url": "http://controller.example/v1"}
    monkeypatch.setattr(waiter, "oc_get_json", lambda *args, **kwargs: primary)
    calls = []
    monkeypatch.setattr(waiter, "oc", lambda *args, **kwargs: calls.append(args))
    endpoint = waiter.run(
        namespace="target",
        kind="InferenceService",
        name="authored",
        uid="owned",
        timeout_seconds=90,
    )
    assert endpoint == "http://controller.example/v1"
    assert calls[0][0] == "wait"
    assert "--timeout=90s" in calls[0]
    assert (
        next(tmp_path.glob("*__wait_recipe/artifacts/endpoint.url")).read_text().strip() == endpoint
    )


def test_direct_selection_reads_only_selected_recipe_and_dependencies(checkout, monkeypatch):
    recipe_path = checkout.recipe["recipe_path"]
    with recipe_path.open("a") as handle:
        handle.write(
            "image:\n  recommended:\n    status: {date: 2026-09-28}\n  pin_for_disconnected:\n    status: {date: 2026-09-28}\n"
        )
    model_path = checkout.root / "models/model/model.yaml"
    hardware_path = checkout.root / "hardware.yaml"
    for path in (model_path, hardware_path):
        with path.open("a") as handle:
            handle.write("metadata_date: 2026-09-28\n")
    unrelated = checkout.root / "models/qwen/recipes/unrelated/recipe.yaml"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text(
        "recipe_id: synthetic\nimage: {recommended: {status: {date: 2026-09-28}}}\n"
    )
    broken = unrelated.parent.parent / "broken/recipe.yaml"
    broken.parent.mkdir()
    broken.write_text(
        "recipe_id: same\nrecipe_id: duplicate\nunsupported: !!python/object:do_not_construct {}\n"
    )
    checkout.snapshot()
    allowed = {
        recipe_path,
        model_path,
        hardware_path,
        checkout.path,
        recipe_path.parent / "platforms/vllm-v1.yaml",
    }
    seen = set()
    original_open, original_glob = Path.open, Path.glob

    def guarded_open(path, mode="r", *args, **kwargs):
        assert path in allowed, f"Read outside selected recipe and dependencies: {path}"
        seen.add(path)
        return original_open(path, mode, *args, **kwargs)

    def guarded_glob(path, pattern, *args, **kwargs):
        assert path == checkout.folder and pattern == "*", "Repository-wide discovery is forbidden"
        return original_glob(path, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(Path, "glob", guarded_glob)
    monkeypatch.setattr(
        Path, "rglob", lambda *args, **kwargs: pytest.fail("recursive discovery is forbidden")
    )
    recipe = test_phase._load_recipe_metadata(checkout.root, "model/recipes/recipe")
    bundle = test_phase._load_manifest_override(
        checkout.root, "manifests/vllm-v1/b-server.yaml", recipe
    )
    assert seen == allowed
    assert recipe["recipe_id"] == bundle["recipe_id"] == "synthetic"
    assert recipe["image"]["recommended"]["status"]["date"] == "2026-09-28"
    assert recipe["image"]["pin_for_disconnected"]["status"]["date"] == "2026-09-28"
    assert recipe["hardware_profile_data"]["metadata_date"] == "2026-09-28"
    assert bundle["recipe_path"] == "models/model/recipes/recipe/recipe.yaml"
    assert (
        bundle["source_files"][0]["path"]
        == "models/model/recipes/recipe/manifests/vllm-v1/b-server.yaml"
    )


@pytest.mark.parametrize(
    "selector",
    [
        None,
        "",
        123,
        [],
        "synthetic",
        "model",
        "model/recipe",
        "model/recipes/recipe/extra",
        "/model/recipes/recipe",
        "model/recipes/../recipe",
        "./model/recipes/recipe",
        "model//recipes/recipe",
        "model/recipes//recipe",
        "model/recipes/./recipe",
        "model/recipes/recipe/",
        "model/not-recipes/recipe",
        "models/model/recipes/recipe",
        "model/recipes/missing",
    ],
)
def test_invalid_selector_has_no_scan_or_opaque_id_fallback(checkout, monkeypatch, selector):
    monkeypatch.setattr(Path, "glob", lambda *args, **kwargs: pytest.fail("must not scan"))
    monkeypatch.setattr(
        Path, "open", lambda *args, **kwargs: pytest.fail("must not read fallback inputs")
    )
    with pytest.raises(ValueError):
        test_phase._load_recipe_metadata(checkout.root, selector)


@pytest.mark.parametrize("target", ["recipe", "model", "hardware"])
def test_selected_metadata_still_rejects_duplicate_keys(checkout, target):
    paths = {
        "recipe": checkout.recipe["recipe_path"],
        "model": checkout.root / "models/model/model.yaml",
        "hardware": checkout.root / "hardware.yaml",
    }
    with paths[target].open("a") as handle:
        handle.write("metadata_date: 2026-09-28\nmetadata_date: 2026-10-22\n")
    with pytest.raises(ValueError, match="Invalid metadata YAML"):
        test_phase._load_recipe_metadata(checkout.root, "model/recipes/recipe")


@pytest.mark.parametrize(
    "raw",
    [b"x: !!set {a: null}", b"x: !!python/object:unsupported {}", b"x: &cycle {again: *cycle}"],
)
def test_metadata_parser_does_not_hide_unsupported_yaml(raw):
    with pytest.raises(ValueError, match="Invalid metadata YAML"):
        contract.load_metadata_document(raw)


def test_metadata_dates_do_not_relax_workload_yaml():
    raw = b"date: 2026-09-28\ntimestamp: 2026-09-28T01:02:03Z\n"
    assert contract.load_metadata_document(raw) == {
        "date": "2026-09-28",
        "timestamp": "2026-09-28T01:02:03Z",
    }
    with pytest.raises(ValueError, match="Invalid manifest YAML"):
        contract.load_documents(raw)


@pytest.mark.parametrize("target", ["recipe-file", "recipe-folder", "model", "hardware"])
def test_selector_and_dependency_symlinks_are_rejected(checkout, tmp_path, target):
    recipe_path = checkout.recipe["recipe_path"]
    if target == "recipe-folder":
        alias = recipe_path.parent.parent / "alias"
        alias.symlink_to(recipe_path.parent, target_is_directory=True)
        selector = "model/recipes/alias"
    else:
        paths = {
            "recipe-file": recipe_path,
            "model": checkout.root / "models/model/model.yaml",
            "hardware": checkout.root / "hardware.yaml",
        }
        path = paths[target]
        outside = tmp_path / "outside.yaml"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(outside)
        selector = "model/recipes/recipe"
    with pytest.raises(ValueError, match="without symlinks"):
        test_phase._load_recipe_metadata(checkout.root, selector)


@pytest.mark.parametrize(
    "selection",
    [
        "models/model/recipes/recipe/manifests/vllm-v1/b-server.yaml",
        "../manifests/vllm-v1/b-server.yaml",
        "./manifests/vllm-v1/b-server.yaml",
        "manifests/vllm-v1/../vllm-v1/b-server.yaml",
        "manifests/vllm-v1//b-server.yaml",
        "manifests/rhoai-3.5/server.yaml",
        "absolute",
        "symlink",
        "escape",
    ],
)
def test_recipe_relative_manifest_path_is_canonical_and_selected(checkout, tmp_path, selection):
    if selection == "absolute":
        selection = str(checkout.path)
    elif selection in {"symlink", "escape"}:
        target = checkout.path
        if selection == "escape":
            target = tmp_path / "outside.yaml"
            target.write_bytes(checkout.path.read_bytes())
        alias = checkout.folder / "alias.yaml"
        alias.symlink_to(target)
        selection = "manifests/vllm-v1/alias.yaml"
    elif "rhoai" in selection:
        wrong = checkout.recipe["recipe_path"].parent / selection
        wrong.parent.mkdir()
        wrong.write_bytes(checkout.path.read_bytes())
    with pytest.raises(ValueError):
        test_phase._load_manifest_override(checkout.root, selection, checkout.recipe)


def test_selected_labels_use_authored_id_without_rewriting_config(checkout, monkeypatch, tmp_path):
    values = {
        "inference_playbooks.recipe": "model/recipes/recipe",
        "inference_playbooks.manifest_path": "manifests/vllm-v1/b-server.yaml",
    }
    unchanged = copy.deepcopy(values)
    labels = []
    calls = []
    monkeypatch.setattr(test_phase.foreign_repository, "initialize", lambda: checkout.root)
    monkeypatch.setattr(
        test_phase.config,
        "project",
        SimpleNamespace(
            get_config=lambda key: values.get(key),
            set_config=lambda *args: pytest.fail("must not rewrite selectors"),
        ),
    )
    monkeypatch.setattr(test_phase.env, "NextArtifactDir", lambda name: nullcontext())
    monkeypatch.setattr(test_phase.env, "ARTIFACT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(test_phase, "_get_workload_configs", lambda: [("fixture", {})])
    monkeypatch.setattr(
        test_phase, "create_test_metadata", lambda directory, data: labels.append(data)
    )
    monkeypatch.setattr(test_phase, "update_test_labels_with_timing", lambda *args: None)
    monkeypatch.setattr(test_phase, "update_test_labels_with_status", lambda *args: None)

    def launch(recipe_id, recipe):
        bundle = test_phase._manifest_bundle_from_recipe(recipe)
        assert bundle["recipe_id"] == recipe_id == "synthetic"
        kpis = test_phase._benchmark_kpi_labels(recipe_id, recipe, "fixture")
        assert kpis["deployment_profile"] == "synthetic"
        calls.append(recipe_id)

    monkeypatch.setattr(test_phase, "_launch_recipe", launch)
    assert test_phase.do_test() == 0
    assert labels[0]["recipe_id"] == "synthetic"
    assert calls == ["synthetic"]
    assert values == unchanged
