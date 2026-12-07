"""GPU allocation evidence derives from the tested deployment, never inventory."""

import copy
import hashlib
import json

import pytest

from projects.inference_playbooks.orchestration import gpu_allocation


def _pod_spec(gpus=1, *, name="server"):
    return {
        "containers": [
            {
                "name": name,
                "resources": {"limits": {"nvidia.com/gpu": gpus}},
            }
        ]
    }


def _deployment(replicas=1, gpus=1):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "authored"},
        "spec": {"replicas": replicas, "template": {"spec": _pod_spec(gpus)}},
    }


def _lws(replicas=1, size=2, leader_gpus=8, worker_gpus=8):
    return {
        "apiVersion": "leaderworkerset.x-k8s.io/v1",
        "kind": "LeaderWorkerSet",
        "metadata": {"name": "authored"},
        "spec": {
            "replicas": replicas,
            "leaderWorkerTemplate": {
                "size": size,
                "leaderTemplate": {"spec": _pod_spec(leader_gpus, name="leader")},
                "workerTemplate": {"spec": _pod_spec(worker_gpus, name="worker")},
            },
        },
    }


def _llmisvc(*, replicas=1, gpus=4, prefill=None, worker=None, parallelism=None):
    workload = {"replicas": replicas, "template": _pod_spec(gpus)}
    if worker is not None:
        workload["worker"] = _pod_spec(worker, name="worker")
        workload["parallelism"] = parallelism
    spec = {"model": {"uri": "hf://example/model"}, **workload}
    if prefill is not None:
        spec["prefill"] = prefill
    return {
        "apiVersion": "serving.kserve.io/v1alpha2",
        "kind": "LLMInferenceService",
        "metadata": {"name": "authored"},
        "spec": spec,
    }


def _observed_pod(name, uid, role, gpus=1, *, owner_kind="Deployment", version="apps/v1"):
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": "target",
            "uid": uid,
            "labels": role,
            "ownerReferences": [
                {
                    "apiVersion": version,
                    "kind": owner_kind,
                    "name": "authored",
                    "uid": "root",
                    "controller": True,
                }
            ],
        },
        "spec": _pod_spec(gpus, name=name),
        "status": {"phase": "Running"},
    }
    return pod


def _context(topology, *, declared=None, test_dir=None):
    return {
        "test_dir": test_dir,
        "topology": topology,
        "declared": declared or {"total_gpus": topology["total_gpus"], "declared_by": "recipe"},
        "recipe_id": "synthetic",
        "recipe_path": "models/model/recipes/recipe/recipe.yaml",
        "recipe_revision": "a" * 40,
        "platform": {"stack": "vllm", "version": "v1"},
        "source_bundle_sha256": "b" * 64,
        "submitted_bundle_sha256": "c" * 64,
    }


def test_declaration_prefers_platform_override_and_requires_a_positive_integer():
    assert gpu_allocation.declared_gpu_allocation({"gpu_allocation": {"total_gpus": 4}}, {}) == {
        "total_gpus": 4,
        "declared_by": "recipe",
    }
    assert gpu_allocation.declared_gpu_allocation(
        {"gpu_allocation": {"total_gpus": 4}},
        {"gpu_allocation": {"total_gpus": 8}},
    ) == {"total_gpus": 8, "declared_by": "platform-override"}
    assert gpu_allocation.declared_gpu_allocation({}, {}) is None
    for bad in (None, {}, {"total_gpus": 0}, {"total_gpus": True}, {"total_gpus": "8"}):
        with pytest.raises(ValueError, match="positive integer"):
            gpu_allocation.declared_gpu_allocation({"gpu_allocation": bad}, {})


def test_deployment_topology_counts_every_replica_and_gpu():
    topology = gpu_allocation.deployment_gpu_topology(_deployment(replicas=3, gpus=2))
    assert topology["total_gpus"] == 6
    assert topology["roles"] == [
        {
            "role": "decode",
            "component": "serving",
            "replicas": 3,
            "gpus_per_replica": 2,
            "total_gpus": 6,
        }
    ]


def test_leader_worker_topology_counts_leader_and_all_workers():
    topology = gpu_allocation.deployment_gpu_topology(_lws(replicas=2, size=3))
    assert topology["total_gpus"] == 48
    assert {
        role["component"]: (role["replicas"], role["total_gpus"]) for role in topology["roles"]
    } == {
        "leader": (2, 16),
        "worker": (4, 32),
    }


def test_llminference_service_counts_decode_prefill_and_worker_roles():
    prefill = {
        "replicas": 1,
        "template": _pod_spec(2, name="prefill-leader"),
        "worker": _pod_spec(2, name="prefill-worker"),
        "parallelism": {"data": 4, "dataLocal": 1},
    }
    topology = gpu_allocation.deployment_gpu_topology(_llmisvc(replicas=2, gpus=4, prefill=prefill))
    assert topology["total_gpus"] == 16
    assert {
        (role["role"], role["component"]): (role["replicas"], role["gpus_per_replica"])
        for role in topology["roles"]
    } == {
        ("decode", "serving"): (2, 4),
        ("prefill", "leader"): (1, 2),
        ("prefill", "worker"): (3, 2),
    }


@pytest.mark.parametrize(
    "primary, message",
    [
        (_deployment(replicas=0), "positive integer"),
        (_lws(size=0), "positive integer"),
        ({"kind": "InferenceService", "metadata": {"name": "x"}, "spec": {}}, "supports"),
        (_llmisvc(prefill={"scaling": {"minReplicas": 1}, "template": _pod_spec(1)}), "fixed"),
        (_llmisvc(worker=1), "parallelism"),
        (_llmisvc(worker=1, parallelism={"tensor": 8}), "pipeline or data"),
    ],
)
def test_unsupported_or_incomplete_topology_is_an_explicit_unknown(primary, message):
    with pytest.raises(ValueError, match=message):
        gpu_allocation.deployment_gpu_topology(primary)


def test_gpu_resources_require_one_consistent_non_dra_integer_request():
    for value, message in (
        ({"limits": {"nvidia.com/gpu": "many"}}, "non-negative integer"),
        ({"requests": {"nvidia.com/gpu": 1}, "limits": {"nvidia.com/gpu": 2}}, "disagree"),
        ({"claims": [{"name": "gpu"}]}, "DRA"),
    ):
        spec = _pod_spec(1)
        spec["containers"][0]["resources"] = value
        with pytest.raises(ValueError, match=message):
            gpu_allocation.deployment_gpu_topology(
                {
                    "kind": "Deployment",
                    "metadata": {"name": "authored"},
                    "spec": {"replicas": 1, "template": {"spec": spec}},
                }
            )


def test_observed_pods_are_grouped_by_role_and_ignore_inactive_pods():
    pods = [
        _observed_pod("leader", "uid-1", {"leaderworkerset.sigs.k8s.io/worker-index": "0"}, 8),
        _observed_pod("worker", "uid-2", {"leaderworkerset.sigs.k8s.io/worker-index": "1"}, 8),
    ]
    terminating = copy.deepcopy(pods[1])
    terminating["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    observed = gpu_allocation.observed_gpu_topology(
        "LeaderWorkerSet",
        [*pods, terminating],
    )
    assert observed["total_gpus"] == 16
    assert observed["pods"] == 2
    assert {
        (role["role"], role["component"]): (role["replicas"], role["total_gpus"])
        for role in observed["roles"]
    } == {("decode", "leader"): (1, 8), ("decode", "worker"): (1, 8)}


def test_observed_allocation_must_reconcile_with_the_tested_topology():
    topology = gpu_allocation.deployment_gpu_topology(_lws(size=2))
    observed = gpu_allocation.observed_gpu_topology(
        "LeaderWorkerSet",
        [
            _observed_pod(
                "leader",
                "uid-1",
                {"leaderworkerset.sigs.k8s.io/worker-index": "0"},
                1,
                owner_kind="LeaderWorkerSet",
                version="leaderworkerset.x-k8s.io/v1",
            )
        ],
    )
    with pytest.raises(ValueError, match="does not match"):
        gpu_allocation.assert_observed_allocation(topology, observed)


def test_write_gpu_allocation_publishes_the_consumer_pointer_and_checksums(tmp_path):
    topology = gpu_allocation.deployment_gpu_topology(_deployment(replicas=2, gpus=2))
    pods = [
        _observed_pod(f"pod-{index}", f"uid-{index}", {"app": "authored"}, 2) for index in range(2)
    ]
    directory = tmp_path / "01__test" / "001__inference_playbooks_test_dir" / "artifacts"
    directory.mkdir(parents=True)
    pods_path = directory / "deployment.pods.yaml"
    pods_path.write_text(
        json.dumps({"apiVersion": "v1", "kind": "List", "items": pods}), encoding="utf-8"
    )
    published = []

    class Private:
        def assert_public(self, value):
            assert "private.invalid" not in json.dumps(value)

        def publish(self, path):
            published.append(path)

    record = gpu_allocation.write_gpu_allocation(
        _context(topology, test_dir=directory.parents[0]),
        "Deployment",
        pods,
        pods_path,
        private=Private(),
    )
    assert record["deployment"]["total_gpus"] == 4
    assert record["deployment"]["scope"] == "deployment"
    assert record["deployment"]["reconciled"] is True
    assert published == [directory.parents[0] / "allocation.json"]
    assert json.loads((directory.parents[0] / "allocation.json").read_text()) == record
    assert record["provenance"]["evidence"]["runtime_pods"] == {
        "path": "artifacts/deployment.pods.yaml",
        "sha256": hashlib.sha256(pods_path.read_bytes()).hexdigest(),
    }


def test_write_gpu_allocation_writes_nothing_when_observed_pods_disagree(tmp_path):
    topology = gpu_allocation.deployment_gpu_topology(_deployment(replicas=2, gpus=2))
    pods = [_observed_pod("pod-0", "uid-0", {"app": "authored"}, 2)]
    directory = tmp_path / "01__test" / "001__inference_playbooks_test_dir"
    artifacts = directory / "artifacts"
    artifacts.mkdir(parents=True)
    pods_path = artifacts / "deployment.pods.yaml"
    pods_path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match"):
        gpu_allocation.write_gpu_allocation(
            _context(topology, test_dir=directory), "Deployment", pods, pods_path
        )
    assert not (directory / "allocation.json").exists()
