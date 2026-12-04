#!/usr/bin/env python3
"""Unit tests for CPU node label helpers."""

from __future__ import annotations

import sys

from projects.rhaiis.orchestration.manifests import build_inferenceservice
from projects.rhaiis.toolbox.diagnose_cpu_cluster.node_labels import (
    LABEL_CPU_AMX,
    LABEL_CPU_AVX512,
    LABEL_CPU_BENCHMARK,
    LABEL_CPU_MANAGER_STATIC,
    LABEL_CPU_VLLM_CAPABLE,
    compute_node_labels,
    count_benchmark_eligible_nodes,
    find_managed_labels_on_node,
    is_worker_node,
    parse_cpu_cores,
    parse_cpu_flags,
    select_benchmark_tier,
)


def test_parse_cpu_flags() -> None:
    line = "flags : fpu vme de pse tsc msr pae mce cx8 apic sep mca cmov pat pse36 clflush mmx fxsr sse sse2 ss ht syscall nx pdpe1gb rdtscp lm constant_tsc rep_good nopl xtopology nonstop_tsc cpuid tsc_known_freq pni pclmulqdq ssse3 fma cx16 pcid sse4_1 sse4_2 x2apic movbe popcnt tsc_deadline_timer aes xsave avx f16c rdrand hypervisor lahf_lm abm 3dnowprefetch cpuid_fault invpcid_single ssbd ibrs ibpb stibp ibrs_enhanced fsgsbase tsc_adjust bmi1 avx2 smep bmi2 erms invpcid avx512f avx512dq rdseed adx smap avx512ifma clflushopt clwb avx512cd sha_ni avx512bw avx512vl xsaveopt xsavec xgetbv1 xsaves avx512vbmi umip pku ospke avx512_vbmi2 gfni vaes vpclmulqdq avx512_vnni avx512_bitalg avx512_vpopcntdq rdpid movdiri movdir64b fsrm avx512_vp2intersect md_clear flush_l1d arch_capabilities"
    flags = parse_cpu_flags(line)
    assert flags["avx2"] is True
    assert flags["avx512"] is True
    assert flags["amx"] is False
    print("  parse_cpu_flags  OK")


def test_parse_cpu_cores() -> None:
    assert parse_cpu_cores("16") == 16.0
    assert parse_cpu_cores("23500m") == 23.5
    print("  parse_cpu_cores  OK")


def test_is_worker_node() -> None:
    assert is_worker_node({"node-role.kubernetes.io/worker": ""}) is True
    assert is_worker_node({"node-role.kubernetes.io/control-plane": ""}) is False
    assert is_worker_node({"node-role.kubernetes.io/master": ""}) is False
    assert is_worker_node({"node-role.kubernetes.io/infra": ""}) is False
    # Single-node OpenShift: the only schedulable node carries both roles.
    assert (
        is_worker_node(
            {
                "node-role.kubernetes.io/master": "",
                "node-role.kubernetes.io/worker": "",
            }
        )
        is True
    )
    print("  is_worker_node  OK")


def test_compute_node_labels() -> None:
    labels = compute_node_labels(
        avx2=True,
        avx512=True,
        amx=False,
        cpu_manager_static=True,
        allocatable_cpu_cores=16,
        min_benchmark_cpu=8,
    )
    assert labels[LABEL_CPU_VLLM_CAPABLE] == "true"
    assert labels[LABEL_CPU_AVX512] == "true"
    assert LABEL_CPU_AMX not in labels
    assert labels[LABEL_CPU_MANAGER_STATIC] == "true"
    assert labels[LABEL_CPU_BENCHMARK] == "true"
    print("  compute_node_labels (full)  OK")

    sparse = compute_node_labels(
        avx2=False,
        avx512=False,
        amx=False,
        cpu_manager_static=False,
        allocatable_cpu_cores=32,
        min_benchmark_cpu=8,
    )
    assert sparse == {}
    print("  compute_node_labels (empty)  OK")


def test_count_benchmark_eligible_nodes() -> None:
    nodes = ["worker-1", "worker-2", "worker-3"]
    node_labels = {
        "worker-1": {LABEL_CPU_BENCHMARK: "true"},
        "worker-2": {},
        "worker-3": {},
    }
    node_features = {
        # worker-1 is labeled and its features compute as eligible → counted
        "worker-1": {"avx2": True, "avx512": False, "amx": False, "cpu_manager_static": False},
        # worker-2 is capable but unlabeled → must be rejected
        "worker-2": {"avx2": True, "avx512": False, "amx": False, "cpu_manager_static": False},
        "worker-3": {"avx2": False, "avx512": False, "amx": False, "cpu_manager_static": False},
    }
    node_allocatable_cpu = {"worker-1": 16.0, "worker-2": 16.0, "worker-3": 32.0}
    assert (
        count_benchmark_eligible_nodes(
            nodes=nodes,
            node_labels=node_labels,
            node_features=node_features,
            node_allocatable_cpu=node_allocatable_cpu,
            min_benchmark_cpu=8,
        )
        == 1  # only worker-1: labeled + features eligible; worker-2 unlabeled → rejected
    )

    # A failed probe preserves the node's existing labels; trust them instead of
    # treating the node as featureless and dropping it from the count.
    probe_failed_features = {
        "worker-1": {"probe_failed": True},
        "worker-2": {"avx2": True},
        "worker-3": {"avx2": False},
    }
    assert (
        count_benchmark_eligible_nodes(
            nodes=nodes,
            node_labels=node_labels,
            node_features=probe_failed_features,
            node_allocatable_cpu=node_allocatable_cpu,
            min_benchmark_cpu=8,
        )
        == 1
    )
    print("  count_benchmark_eligible_nodes  OK")


def test_find_managed_labels_on_node() -> None:
    present = find_managed_labels_on_node(
        {
            LABEL_CPU_BENCHMARK: "true",
            LABEL_CPU_AVX512: "true",
            "kubernetes.io/hostname": "worker-1",
        }
    )
    assert present == [LABEL_CPU_AVX512, LABEL_CPU_BENCHMARK]
    assert find_managed_labels_on_node({"kubernetes.io/hostname": "worker-1"}) == []
    print("  find_managed_labels_on_node  OK")


def test_select_benchmark_tier() -> None:
    amx_features = {"avx2": True, "avx512": True, "amx": True}
    avx512_features = {"avx2": True, "avx512": True, "amx": False}
    avx2_features = {"avx2": True, "avx512": False, "amx": False}
    cpu = {"node-a": 16.0, "node-b": 16.0, "node-c": 16.0}

    # AMX wins when present
    assert select_benchmark_tier({"node-a": amx_features, "node-b": avx512_features}, cpu) == "amx"
    # AVX-512 wins when no AMX
    assert (
        select_benchmark_tier({"node-a": avx512_features, "node-b": avx2_features}, cpu) == "avx512"
    )
    # AVX2 is the fallback
    assert select_benchmark_tier({"node-a": avx2_features}, cpu) == "avx2"
    # Nodes below min_benchmark_cpu are excluded from tier selection
    assert (
        select_benchmark_tier(
            {"node-a": amx_features, "node-b": avx2_features},
            {"node-a": 4.0, "node-b": 16.0},
            min_benchmark_cpu=8,
        )
        == "avx2"
    )
    print("  select_benchmark_tier  OK")


def test_compute_node_labels_with_tier() -> None:
    amx_node = dict(
        avx2=True, avx512=True, amx=True, cpu_manager_static=False, allocatable_cpu_cores=16
    )
    avx512_node = dict(
        avx2=True, avx512=True, amx=False, cpu_manager_static=False, allocatable_cpu_cores=16
    )
    avx2_node = dict(
        avx2=True, avx512=False, amx=False, cpu_manager_static=False, allocatable_cpu_cores=16
    )

    # AMX tier: only AMX nodes get cpu-benchmark
    assert compute_node_labels(**amx_node, benchmark_tier="amx").get(LABEL_CPU_BENCHMARK) == "true"
    assert LABEL_CPU_BENCHMARK not in compute_node_labels(**avx512_node, benchmark_tier="amx")
    assert LABEL_CPU_BENCHMARK not in compute_node_labels(**avx2_node, benchmark_tier="amx")

    # AVX-512 tier: only avx512 (non-AMX) nodes get cpu-benchmark
    assert LABEL_CPU_BENCHMARK not in compute_node_labels(**amx_node, benchmark_tier="avx512")
    assert (
        compute_node_labels(**avx512_node, benchmark_tier="avx512").get(LABEL_CPU_BENCHMARK)
        == "true"
    )
    assert LABEL_CPU_BENCHMARK not in compute_node_labels(**avx2_node, benchmark_tier="avx512")

    # None (default): all eligible nodes get cpu-benchmark
    assert compute_node_labels(**amx_node).get(LABEL_CPU_BENCHMARK) == "true"
    assert compute_node_labels(**avx512_node).get(LABEL_CPU_BENCHMARK) == "true"
    assert compute_node_labels(**avx2_node).get(LABEL_CPU_BENCHMARK) == "true"
    print("  compute_node_labels (tier-filtered)  OK")


def test_label_state_roundtrip() -> None:
    import tempfile

    from projects.rhaiis.toolbox.diagnose_cpu_cluster.main import (
        _read_label_state,
        _write_label_state,
    )

    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/label_state.json"
        assert _read_label_state(path) is None

        _write_label_state(
            path,
            {"worker-1": [LABEL_CPU_AMX]},
            {"worker-2": {LABEL_CPU_BENCHMARK: "true"}},
        )
        assert _read_label_state(path) == {
            "added": {"worker-1": [LABEL_CPU_AMX]},
            "removed": {"worker-2": {LABEL_CPU_BENCHMARK: "true"}},
        }
    print("  label state ledger  OK")


def test_label_restore_roundtrip() -> None:
    import tempfile
    import types

    from projects.rhaiis.toolbox.diagnose_cpu_cluster import main as cpu_main

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    calls: list[tuple] = []

    def fake_oc(*args, **_kwargs):
        calls.append(args)
        return _Result()

    original_oc = cpu_main.oc
    cpu_main.oc = fake_oc
    try:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = f"{tmp}/label_state.json"
            context = types.SimpleNamespace(
                nodes=["avx2-node", "amx-node"],
                node_labels={
                    # Applied ahead of time by an operator: the AMX tier drops it.
                    "avx2-node": {LABEL_CPU_BENCHMARK: "true"},
                    "amx-node": {},
                },
                node_allocatable_cpu={"avx2-node": 16, "amx-node": 16},
                node_features={
                    "avx2-node": {"avx2": True},
                    "amx-node": {"avx2": True, "amx": True},
                },
            )
            cpu_main.apply_node_labels(
                types.SimpleNamespace(
                    apply_labels=True,
                    remove_labels=False,
                    dry_run=False,
                    min_benchmark_cpu=8,
                    label_state_path=state_path,
                ),
                context,
            )

            recorded = cpu_main._read_label_state(state_path)
            assert recorded["removed"] == {"avx2-node": {LABEL_CPU_BENCHMARK: "true"}}, (
                f"preflight must record the label it dropped: {recorded}"
            )
            assert LABEL_CPU_BENCHMARK in recorded["added"]["amx-node"]
            assert LABEL_CPU_BENCHMARK not in context.node_labels["avx2-node"]

            calls.clear()
            cpu_main.remove_node_labels(
                types.SimpleNamespace(
                    apply_labels=False,
                    remove_labels=True,
                    dry_run=False,
                    min_benchmark_cpu=8,
                    label_state_path=state_path,
                ),
                types.SimpleNamespace(nodes=context.nodes, node_labels=context.node_labels),
            )

            applied = [call for call in calls if call[:2] == ("label", "node")]
            assert ("label", "node", "avx2-node", f"{LABEL_CPU_BENCHMARK}=true", "--overwrite") in (
                applied
            ), f"cleanup must restore the dropped label: {applied}"
            avx2_calls = [call for call in applied if call[2] == "avx2-node"]
            assert all(f"{LABEL_CPU_BENCHMARK}-" not in call for call in avx2_calls), (
                f"cleanup must not remove the operator's label: {avx2_calls}"
            )
            amx_removals = [call for call in applied if call[2] == "amx-node"]
            assert amx_removals and all(arg.endswith("-") for arg in amx_removals[0][3:]), (
                f"cleanup must remove the labels preflight added: {amx_removals}"
            )
    finally:
        cpu_main.oc = original_oc
    print("  label restore roundtrip  OK")


def test_build_inferenceservice_node_selector() -> None:
    manifest = build_inferenceservice(
        deployment_name="tinyllama",
        namespace="test-ns",
        engine="vllm",
        engine_port=8080,
        accelerator="cpu",
        gpu_count=1,
        replicas=1,
        cpu_request="16",
        memory_request="64Gi",
        storage_source="hf",
        storage_pvc="model-pvc",
        model_id="TinyLlama/TinyLlama-1.1B-Chat-v1.0",
        node_selector={"rhaiis.io/cpu-benchmark": "true"},
    )
    assert manifest["spec"]["predictor"]["nodeSelector"] == {
        "rhaiis.io/cpu-benchmark": "true",
    }
    print("  build_inferenceservice nodeSelector  OK")


if __name__ == "__main__":
    failures: list[str] = []
    tests = [
        test_parse_cpu_flags,
        test_parse_cpu_cores,
        test_is_worker_node,
        test_compute_node_labels,
        test_compute_node_labels_with_tier,
        test_select_benchmark_tier,
        test_count_benchmark_eligible_nodes,
        test_find_managed_labels_on_node,
        test_label_state_roundtrip,
        test_label_restore_roundtrip,
        test_build_inferenceservice_node_selector,
    ]
    for test in tests:
        print(f"Running {test.__name__}…")
        try:
            test()
        except Exception as exc:
            print(f"  FAIL: {exc}")
            failures.append(test.__name__)

    if failures:
        print(f"\nFAILED: {failures}")
        sys.exit(1)
    print("\nAll CPU node label tests passed.")
