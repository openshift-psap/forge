#!/usr/bin/env python3
"""Diagnose OpenShift cluster suitability for CPU vLLM benchmarking.

Run before deploying to verify node resources, CPU instruction sets,
NUMA topology, CPU manager policy, and KServe CRD availability.

Optionally apply or remove rhaiis.io/* node labels for CPU scheduling
(see --apply-labels and --remove-labels).
"""

from __future__ import annotations

import json
from pathlib import Path

from projects.core.dsl import (
    entrypoint,
    execute_tasks,
    shell,
    task,
)
from projects.core.dsl.utils.k8s import oc, oc_resource_exists
from projects.rhaiis.toolbox.diagnose_cpu_cluster.node_labels import (
    DEFAULT_BENCHMARK_NODE_SELECTOR,
    LABEL_CPU_BENCHMARK,
    compute_node_labels,
    count_benchmark_eligible_nodes,
    find_managed_labels_on_node,
    is_worker_node,
    parse_cpu_cores,
    parse_cpu_flags,
    select_benchmark_tier,
)


@entrypoint
def run(
    *,
    apply_labels: bool = False,
    remove_labels: bool = False,
    dry_run: bool = False,
    strict: bool = False,
    min_benchmark_cpu: float = 8,
    workers_only: bool = True,
    rhaiis_cpu_image: str | None = None,
    vanilla_cpu_image: str | None = None,
    label_state_path: str | None = None,
):
    """Diagnose OpenShift cluster suitability for CPU vLLM benchmarking.

    Args:
        apply_labels: When True, apply rhaiis.io/* labels to worker nodes.
        remove_labels: When True, remove rhaiis.io/* CPU labels from worker nodes.
        dry_run: With apply_labels or remove_labels, print oc commands without running them.
        strict: When True, fail on missing KServe CRDs or zero benchmark-eligible nodes.
        min_benchmark_cpu: Minimum allocatable CPU cores for cpu-benchmark label.
        workers_only: Skip control-plane nodes for checks and labeling.
            Single-node OpenShift keeps the schedulable node, which carries
            both the ``master`` and ``worker`` roles.
        rhaiis_cpu_image: RHAIIS CPU image to display (passed by orchestration).
        vanilla_cpu_image: Vanilla CPU image to display (passed by orchestration).
        label_state_path: JSON ledger written by --apply-labels, recording the
            keys it added and the keys it rewrote or dropped with their previous
            values. When set, --remove-labels only touches what the ledger
            records, so labels applied (or values chosen) by an operator are
            preserved or restored.
    """
    if apply_labels and remove_labels:
        raise ValueError("Cannot use --apply-labels and --remove-labels together")
    return execute_tasks(locals())


def _skip_diagnose_checks(args) -> bool:
    """Skip slow oc debug checks when only removing labels."""
    return args.remove_labels and not args.apply_labels


def _remove_node_label_keys(node: str, keys: list[str], *, dry_run: bool) -> None:
    """Remove rhaiis.io label keys from a node."""
    if not keys:
        return
    remove_args = [f"{key}-" for key in sorted(keys)]
    cmd = f"oc label node {node} {' '.join(remove_args)}"
    if dry_run:
        print(f"  [dry-run] {cmd}")
        return
    result = oc("label", "node", node, *remove_args, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to remove labels from node {node}: {result.stderr or result.stdout}"
        )
    print(f"  {node}: removed {', '.join(sorted(keys))}")


def _write_label_state(
    path: str,
    added: dict[str, list[str]],
    removed: dict[str, dict[str, str]],
) -> None:
    """Record the labels this run added and removed (with their previous values)."""
    state_path = Path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"added": added, "removed": removed}
    state_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_label_state(path: str) -> dict[str, dict] | None:
    """Read the label ledger, or None when absent."""
    state_path = Path(path)
    if not state_path.exists():
        return None
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    return {
        "added": payload.get("added", {}),
        "removed": payload.get("removed", {}),
    }


def _persist_label_state(
    args, added: dict[str, list[str]], removed: dict[str, dict[str, str]]
) -> None:
    if args.label_state_path and not args.dry_run:
        _write_label_state(args.label_state_path, added, removed)


@task
def show_node_resources(args, context):
    nodes_result = shell.run("oc get nodes -o json", check=False)
    context.nodes = []
    context.node_allocatable_cpu: dict[str, float] = {}
    context.node_labels: dict[str, dict[str, str]] = {}
    context.probe_failures: list[str] = []

    if nodes_result.returncode != 0:
        print(nodes_result.stderr or nodes_result.stdout)
        raise RuntimeError("Failed to list cluster nodes")

    payload = json.loads(nodes_result.stdout)
    rows = []
    for item in payload.get("items", []):
        name = item["metadata"]["name"]
        labels = item.get("metadata", {}).get("labels", {})
        if args.workers_only and not is_worker_node(labels):
            continue

        status = item.get("status", {})
        alloc = status.get("allocatable", {})
        cpu = alloc.get("cpu", "?")
        mem = alloc.get("memory", "?")
        ready = next(
            (
                c.get("type")
                for c in status.get("conditions", [])
                if c.get("type") == "Ready" and c.get("status") == "True"
            ),
            "NotReady",
        )
        rows.append(f"{name}\t{cpu}\t{mem}\t{ready}")
        context.nodes.append(name)
        context.node_labels[name] = labels
        if cpu != "?":
            context.node_allocatable_cpu[name] = parse_cpu_cores(cpu)

    print("NAME\tCPU\tMEM\tSTATUS")
    print("\n".join(rows))
    if args.strict and not context.nodes:
        raise RuntimeError("No eligible worker nodes found (control-plane/infra excluded)")
    return f"Node resources listed ({len(context.nodes)} worker node(s))"


@task
def check_cpu_instruction_sets(args, context):
    if _skip_diagnose_checks(args):
        context.node_features = {}
        return "CPU instruction set checks skipped (remove-labels only)"
    context.node_features: dict[str, dict] = {}
    for node in context.nodes:
        flags_result = shell.run(
            f"oc debug node/{node} -- chroot /host sh -c "
            "'grep -m1 flags /proc/cpuinfo 2>/dev/null'",
            check=False,
        )
        if flags_result.returncode != 0:
            print(
                f"  {node}: WARNING — oc debug failed "
                f"(rc={flags_result.returncode}); "
                f"CPU flags not detected, existing labels will be preserved. "
                f"{(flags_result.stderr or flags_result.stdout).strip()}"
            )
            context.node_features[node] = {"probe_failed": True}
            context.probe_failures.append(node)
            continue
        stdout = flags_result.stdout
        flags_line = next(
            (line for line in stdout.splitlines() if "flags" in line),
            "",
        )
        features = parse_cpu_flags(flags_line)
        context.node_features[node] = features
        avx2 = "YES" if features["avx2"] else "no"
        avx512 = "YES" if features["avx512"] else "no"
        amx = "YES" if features["amx"] else "no"
        print(f"  {node}: AVX2={avx2}  AVX-512={avx512}  AMX={amx}")
    return f"CPU instruction sets checked for {len(context.nodes)} node(s)"


@task
def check_numa_topology(args, context):
    if _skip_diagnose_checks(args):
        return "NUMA topology checks skipped (remove-labels only)"
    for node in context.nodes:
        numa_result = shell.run(
            f"oc debug node/{node} -- chroot /host numactl --hardware",
            check=False,
        )
        available_line = next(
            (line for line in numa_result.stdout.splitlines() if line.startswith("available:")),
            "unknown",
        )
        print(f"  {node}: {available_line}")
    return f"NUMA topology checked for {len(context.nodes)} node(s)"


@task
def check_cpu_manager_policy(args, context):
    if _skip_diagnose_checks(args):
        return "CPU manager policy checks skipped (remove-labels only)"
    for node in context.nodes:
        state_result = shell.run(
            f"oc debug node/{node} -- chroot /host cat /var/lib/kubelet/cpu_manager_state",
            check=False,
        )
        policy = "unknown"
        if state_result.returncode != 0:
            print(
                f"  {node}: WARNING — oc debug failed "
                f"(rc={state_result.returncode}); "
                f"CPU manager policy not detected. "
                f"{(state_result.stderr or state_result.stdout).strip()}"
            )
        else:
            try:
                stdout = state_result.stdout
                start = stdout.find("{")
                end = stdout.rfind("}") + 1
                if start >= 0 and end > start:
                    policy = json.loads(stdout[start:end]).get("policyName", "unknown")
            except (json.JSONDecodeError, AttributeError, ValueError):
                print(
                    f"  {node}: WARNING — failed to parse cpu_manager_state; "
                    "policy reported as unknown"
                )
        static = policy == "static"
        context.node_features.setdefault(node, {})["cpu_manager_static"] = static
        print(f"  {node}: cpuManagerPolicy={policy}")
        if static:
            print(
                f"  {node}: NOTE — static pinning only applies to Guaranteed pods "
                "(limits == requests, integer CPUs, every container); RHOAI KServe "
                "injects kube-rbac-proxy/agent sidecars with fractional non-guaranteed "
                "resources, so CPU predictor pods stay Burstable (CFS-quota limited) "
                "unless sidecar resources are padded to limits == requests"
            )
    return f"CPU manager policy checked for {len(context.nodes)} node(s)"


@task
def check_kserve_crds(args, context):
    if _skip_diagnose_checks(args):
        return "KServe CRD checks skipped (remove-labels only)"
    crds = [
        "inferenceservices.serving.kserve.io",
        "servingruntimes.serving.kserve.io",
    ]
    missing = []
    for crd in crds:
        status = "INSTALLED" if oc_resource_exists("crd", crd) else "MISSING"
        if status == "MISSING":
            missing.append(crd)
        print(f"  {crd}: {status}")
    if missing:
        context.missing_crds = missing
        if args.strict:
            raise RuntimeError(f"Missing required KServe CRDs: {', '.join(missing)}")
    return f"KServe CRDs: {len(crds) - len(missing)}/{len(crds)} installed"


@task
def apply_node_labels(args, context):
    if not args.apply_labels:
        print("  (skipped — pass --apply-labels to write rhaiis.io/* node labels)")
        return "Node labeling skipped (diagnose-only mode)"

    tier = select_benchmark_tier(
        node_features=context.node_features,
        node_allocatable_cpu=context.node_allocatable_cpu,
        min_benchmark_cpu=args.min_benchmark_cpu,
    )
    print(f"  Benchmark tier selected: {tier.upper()} (preference: AMX > AVX-512 > AVX2)")

    planned: list[tuple[str, dict[str, str]]] = []
    for node in context.nodes:
        features = context.node_features.get(node, {})
        if features.get("probe_failed"):
            print(
                f"  {node}: WARNING — CPU probe failed; keeping existing "
                "rhaiis.io labels instead of recomputing them"
            )
            continue
        labels = compute_node_labels(
            avx2=features.get("avx2", False),
            avx512=features.get("avx512", False),
            amx=features.get("amx", False),
            cpu_manager_static=features.get("cpu_manager_static", False),
            allocatable_cpu_cores=context.node_allocatable_cpu.get(node, 0),
            min_benchmark_cpu=args.min_benchmark_cpu,
            benchmark_tier=tier,
        )
        planned.append((node, labels))

    if not context.nodes:
        raise RuntimeError("No worker nodes found to label")

    newly_applied: dict[str, list[str]] = {}
    newly_removed: dict[str, dict[str, str]] = {}

    for node, labels in planned:
        current = context.node_labels.setdefault(node, {})

        # Reconcile: remove managed keys absent from newly computed labels, but
        # remember their previous values so cleanup can restore labels an
        # operator had applied (e.g. cpu-benchmark on an AVX2 node when the
        # selected tier is AMX). A managed key whose value changes is recorded
        # too, so cleanup restores the value that was in place before.
        current_managed = find_managed_labels_on_node(current)
        keys_to_remove = sorted(key for key in current_managed if key not in labels)
        keys_rewritten = sorted(
            key for key in current_managed if key in labels and current[key] != labels[key]
        )
        previous = {key: current[key] for key in [*keys_to_remove, *keys_rewritten]}
        if previous:
            newly_removed[node] = previous
            for key in keys_to_remove:
                current.pop(key, None)
            # Persist before mutating the node: if the removal fails part-way,
            # cleanup still has the values it must put back.
            _persist_label_state(args, newly_applied, newly_removed)
            _remove_node_label_keys(node, keys_to_remove, dry_run=args.dry_run)

        if not labels:
            print(f"  {node}: no rhaiis labels (missing AVX2 or insufficient CPU)")
            _persist_label_state(args, newly_applied, newly_removed)
            continue

        new_keys = sorted(key for key in labels if key not in current)
        if new_keys:
            newly_applied[node] = new_keys

        label_args = " ".join(f"{key}={value}" for key, value in sorted(labels.items()))
        cmd = f"oc label node {node} {label_args} --overwrite"
        if args.dry_run:
            print(f"  [dry-run] {cmd}")
            current.update(labels)
            continue
        result = oc(
            "label",
            "node",
            node,
            *[f"{key}={value}" for key, value in sorted(labels.items())],
            "--overwrite",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to label node {node}: {result.stderr or result.stdout}")
        print(f"  {node}: {', '.join(sorted(labels.keys()))}")
        current.update(labels)

        # Persist incrementally so a later node failure still leaves cleanup
        # knowing which labels this run added or removed.
        _persist_label_state(args, newly_applied, newly_removed)

    mode = "dry-run" if args.dry_run else "applied"
    benchmark_nodes = sum(1 for _, labels in planned if labels.get(LABEL_CPU_BENCHMARK) == "true")
    print(
        f"\n  Benchmark selector {DEFAULT_BENCHMARK_NODE_SELECTOR} matches "
        f"{benchmark_nodes}/{len(planned)} worker node(s)"
    )
    return f"Node labels {mode} on {len(planned)} worker node(s)"


@task
def validate_benchmark_scheduling(args, context):
    if _skip_diagnose_checks(args) or not args.strict:
        return "Benchmark scheduling validation skipped"

    if context.probe_failures:
        raise RuntimeError(
            f"CPU probe failed on node(s): {', '.join(sorted(context.probe_failures))}. "
            "Node capabilities are unknown, so existing labels were preserved. "
            "Retry the diagnose step before scheduling benchmarks."
        )

    eligible = count_benchmark_eligible_nodes(
        nodes=context.nodes,
        node_labels=context.node_labels,
        node_features=context.node_features,
        node_allocatable_cpu=context.node_allocatable_cpu,
        min_benchmark_cpu=args.min_benchmark_cpu,
    )
    print(
        f"  Benchmark-eligible worker nodes: {eligible}/{len(context.nodes)} "
        f"(selector {DEFAULT_BENCHMARK_NODE_SELECTOR})"
    )
    if eligible == 0:
        raise RuntimeError(
            f"No worker nodes match benchmark selector {DEFAULT_BENCHMARK_NODE_SELECTOR!r}. "
            f"Nodes need AVX2 and >={args.min_benchmark_cpu:g} allocatable CPU cores. "
            "Run with --apply-labels after fixing nodes, or lower --min-benchmark-cpu."
        )
    return f"Benchmark scheduling OK ({eligible} eligible node(s))"


@task
def remove_node_labels(args, context):
    if not args.remove_labels:
        print("  (skipped — pass --remove-labels to clear rhaiis.io/* node labels)")
        return "Node label removal skipped"

    recorded = _read_label_state(args.label_state_path) if args.label_state_path else None
    if args.label_state_path and recorded is None:
        print("  no recorded label state — leaving pre-existing node labels in place")
        return "Node label removal skipped (no recorded labels)"
    if recorded is not None and not any(recorded["added"].values() or recorded["removed"].values()):
        print("  recorded label state is empty — nothing to remove")
        return "Node label removal skipped (nothing recorded)"

    if not context.nodes:
        raise RuntimeError("No worker nodes found to clean labels from")

    removed_nodes = 0
    for node in context.nodes:
        if recorded is not None:
            keys = recorded["added"].get(node, [])
            restore = recorded["removed"].get(node, {})
        else:
            keys = find_managed_labels_on_node(context.node_labels.get(node, {}))
            restore = {}

        if not keys and not restore:
            print(f"  {node}: no rhaiis.io CPU labels present")
            continue

        if keys:
            remove_args = [f"{key}-" for key in sorted(keys)]
            cmd = f"oc label node {node} {' '.join(remove_args)}"
            if args.dry_run:
                print(f"  [dry-run] {cmd}")
            else:
                result = oc("label", "node", node, *remove_args, check=False)
                if result.returncode != 0:
                    raise RuntimeError(
                        f"Failed to remove labels from node {node}: {result.stderr or result.stdout}"
                    )
                print(f"  {node}: removed {', '.join(sorted(keys))}")

        # Put back the labels preflight had to rewrite or drop (e.g. a
        # cpu-benchmark label an operator applied to a lower tier node).
        if restore:
            restore_args = [f"{key}={value}" for key, value in sorted(restore.items())]
            cmd = f"oc label node {node} {' '.join(restore_args)} --overwrite"
            if args.dry_run:
                print(f"  [dry-run] {cmd}")
            else:
                result = oc("label", "node", node, *restore_args, "--overwrite", check=False)
                if result.returncode != 0:
                    raise RuntimeError(
                        f"Failed to restore labels on node {node}: {result.stderr or result.stdout}"
                    )
                print(f"  {node}: restored {', '.join(sorted(restore))}")

        removed_nodes += 1

    mode = "dry-run" if args.dry_run else "restored"
    return f"Node labels {mode} on {removed_nodes}/{len(context.nodes)} worker node(s)"


@task
def show_cpu_images(args, context):
    if _skip_diagnose_checks(args):
        return "CPU image references skipped (remove-labels only)"
    # Images come from orchestration through run(): the toolbox must not read
    # project config (another project's config may already be initialized).
    rhaiis_image = args.rhaiis_cpu_image or "(not provided)"
    vanilla_image = args.vanilla_cpu_image or "(not provided)"
    print(f"  RHAIIS:  {rhaiis_image}")
    print(f"  Vanilla: {vanilla_image}")
    if "(not provided)" in (rhaiis_image, vanilla_image):
        print(
            "  (pass --rhaiis-cpu-image/--vanilla-cpu-image to display the "
            "configured images; CI preflight passes them automatically)"
        )
    print("  (listed for reference only — does not verify registry access or pull-secret validity)")
    print(f"  Deploy nodeSelector default for CPU presets: {DEFAULT_BENCHMARK_NODE_SELECTOR}")
    return "vLLM CPU image references listed"


if __name__ == "__main__":
    run.main()
