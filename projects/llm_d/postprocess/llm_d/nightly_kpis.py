"""KPI definitions and artifact parsing for the Gemma EPP nightly."""

import gzip
import hashlib
import json
import re
import zlib
from collections import defaultdict
from math import isfinite
from pathlib import Path

import yaml

from projects.caliper.engine.kpi import KpiComputationStatus, KpiRecord
from projects.caliper.engine.kpi.analyze import AnalysisConfig
from projects.caliper.engine.model import BaseTestNode, UnifiedRunModel
from projects.guidellm.postprocess.guidellm.dashboard import is_benchmarks_artifact
from projects.llm_d.postprocess.llm_d.plugin import LlmDGuideLLMPlugin

DIGEST_LABEL = "epp_image_digest"
RUN_LABEL = "run_uuid"
TOKEN_COUNT_KPIS = ["mean_prompt_tokens", "mean_output_tokens"]
PROMPT_COUNTER = "vllm:prompt_tokens_by_source_total"
AFFINITY_COUNTER = "llm_d_epp_prefix_cache_affinity_filter_decisions_total"
AFFINITY_OUTCOMES = ("sticky", "no_match", "load_override")
LABEL_PATTERN = re.compile(r'(\w+)="([^"\\]*(?:\\.[^"\\]*)*)"')


def get_analysis_config() -> AnalysisConfig:
    return AnalysisConfig(
        # A repeat with the same EPP image can still test a different recipe or stack.
        comparison_labels=[DIGEST_LABEL, RUN_LABEL],
        ignored_labels=[
            "model_name",
            "deployment_profile",
            "benchmark_key",
            "gpu_type",
            "platform",
            "product_version",
            "workload_config",
            "serving_config",
        ],
        regression_config={
            "SCALAR_RELATIVE_CHANGE": {
                "max_relative_regression": 0.1,
                "min_baseline_points": 1,
                "directional": True,
                "two_sided_kpis": TOKEN_COUNT_KPIS,
            },
        },
    )


def _guidellm_kpis(metrics: dict) -> list[KpiRecord]:
    records = []
    for name, source in (("ttft", "time_to_first_token_ms"), ("itl", "inter_token_latency_ms")):
        stats = metrics.get(source, {}).get("successful", {})
        for percentile in (50, 90, 95, 99):
            value = stats.get("percentiles", {}).get(f"p{percentile}")
            if stats.get("count") and value is not None and isfinite(value):
                records.append(
                    KpiRecord(f"{name}_p{percentile}", value, unit="ms", higher_is_better=False)
                )

    for kpi, source, unit in (
        ("output_throughput", "output_tokens_per_second", "tokens/s"),
        ("mean_prompt_tokens", "prompt_token_count", "tokens"),
        ("mean_output_tokens", "output_token_count", "tokens"),
    ):
        stats = metrics.get(source, {}).get("successful", {})
        value = stats.get("mean")
        if stats.get("count") and value is not None and isfinite(value):
            records.append(KpiRecord(kpi, value, unit=unit))

    totals = metrics["request_totals"]
    for name, source in (
        ("completed", "successful"),
        ("incomplete", "incomplete"),
        ("failed", "errored"),
    ):
        records.append(
            KpiRecord(
                f"{name}_requests",
                totals[source],
                unit="count",
                higher_is_better=name == "completed",
            )
        )
    return records


def _counter_delta(samples: list[tuple[float, float]], start: float, end: float) -> float | None:
    """Use the last pre-window scrape and the scrapes during the benchmark."""
    before = [sample for sample in samples if sample[0] <= start]
    during = [sample for sample in samples if start < sample[0] <= end]
    if not during:
        return None

    # A labelled counter can be created by the first decision of that type.
    previous = max(before)[1] if before else 0.0
    delta = 0.0
    for _, value in sorted(during):
        delta += value - previous if value >= previous else value
        previous = value
    return delta


def _prometheus_kpis(
    dump: Path, start: float, end: float, serving_pods: set[str], router_pods: set[str]
) -> list[KpiRecord]:
    """Aggregate the saved counter samples, keeping one scrape series per pod and label."""
    samples = defaultdict(list)
    with gzip.open(dump, "rt", encoding="utf-8") as stream:
        for line in stream:
            metric, _, remainder = line.partition("{")
            name = metric.removeprefix("kserve_")
            if name not in (PROMPT_COUNTER, AFFINITY_COUNTER):
                continue
            raw_labels, separator, raw_sample = remainder.partition("}")
            if not separator:
                continue
            labels = dict(LABEL_PATTERN.findall(raw_labels))
            pod = labels.get("pod")
            if name == PROMPT_COUNTER and pod in serving_pods and labels.get("source"):
                label = labels["source"]
                engine = labels.get("engine", "")
            elif name == AFFINITY_COUNTER and pod in router_pods and labels.get("outcome"):
                label = labels["outcome"]
                engine = labels.get("plugin_name", "")
            else:
                continue
            value, timestamp, *_ = raw_sample.split()
            value, timestamp = float(value), float(timestamp)
            if isfinite(value) and isfinite(timestamp) and timestamp <= end:
                samples[
                    (name, pod, engine, label, metric, labels.get("job"), labels.get("instance"))
                ].append((timestamp, value))

    # KServe can publish the same counter through multiple scrape targets.
    selected = {}
    for (*key, _metric, _job, _instance), series in samples.items():
        key = tuple(key)
        value = _counter_delta(series, start, end)
        if value is not None and len(series) > selected.get(key, (0, 0))[0]:
            selected[key] = (len(series), value)

    prompt_tokens = defaultdict(float)
    outcomes = defaultdict(float)
    observed = defaultdict(set)
    for (name, pod, _engine, label), (_, value) in selected.items():
        observed[name].add(pod)
        if name == PROMPT_COUNTER:
            prompt_tokens[label] += value
        else:
            outcomes[label] += value

    records = []
    total_prompt = sum(prompt_tokens.values())
    if total_prompt > 0 and observed[PROMPT_COUNTER] == serving_pods:
        records.append(
            KpiRecord(
                "vllm_local_cache_hit_share",
                prompt_tokens["local_cache_hit"] / total_prompt,
                unit="%",
            )
        )

    total_decisions = sum(outcomes.values())
    if observed[AFFINITY_COUNTER] == router_pods and router_pods:
        for outcome in AFFINITY_OUTCOMES:
            higher_is_better = outcome == "sticky"
            count = outcomes[outcome]
            records.append(
                KpiRecord(
                    f"affinity_{outcome}_decisions",
                    count,
                    unit="count",
                    higher_is_better=higher_is_better,
                )
            )
            if total_decisions > 0:
                records.append(
                    KpiRecord(
                        f"affinity_{outcome}_share",
                        count / total_decisions,
                        unit="%",
                        higher_is_better=higher_is_better,
                    )
                )
    return records


def _test_identity(node: BaseTestNode, workload: Path) -> tuple[dict[str, str], set[str], set[str]]:
    """Read the running EPP digest and record the benchmark and serving configuration."""
    pods_path = next(node.directory.glob("*__deploy_llmisvc/artifacts/pod_definitions.yaml"), None)
    if pods_path is None:
        raise ValueError("Cannot identify the nightly deployment without captured pod definitions")
    pods = yaml.safe_load(pods_path.read_text())["items"]
    router_pods, serving_pods = set(), set()
    digests, recipes, serving = set(), set(), []
    for pod in pods:
        name = pod["metadata"]["name"]
        spec = next(
            container for container in pod["spec"]["containers"] if container["name"] == "main"
        )
        status = next(
            (
                entry
                for entry in pod.get("status", {}).get("containerStatuses", [])
                if entry["name"] == "main"
            ),
            {},
        )
        image_id = status.get("imageID", "")
        if not image_id:
            raise ValueError(f"Missing main container image ID for pod {name}")
        if "-kserve-router-" in name:
            router_pods.add(name)
            digests.add(image_id.partition("@")[2])
            args = spec.get("args", [])
            if "--config-text" in args:
                recipes.add(args[args.index("--config-text") + 1])
        else:
            serving_pods.add(name)
            vllm_args = next(
                (
                    item.get("value", "")
                    for item in spec.get("env", [])
                    if item["name"] == "VLLM_ADDITIONAL_ARGS"
                ),
                "",
            )
            serving.append((image_id, vllm_args))

    if len(digests) != 1 or "" in digests or not serving_pods:
        raise ValueError("Could not identify the EPP build and serving pods")

    labels = node.test_labels["labels"]
    kpi_labels = node.test_labels["kpi_labels"]
    gpu_type = kpi_labels["gpu_type"]
    if not gpu_type or gpu_type == "unknown":
        raise ValueError("Could not identify the nightly GPU type")
    return (
        {
            DIGEST_LABEL: digests.pop(),
            RUN_LABEL: labels[RUN_LABEL],
            "model_name": labels["model_name"],
            "deployment_profile": labels["deployment_profile"],
            "benchmark_key": labels["guidellm_loadshape"],
            "gpu_type": gpu_type,
            "platform": kpi_labels["platform"],
            "product_version": kpi_labels["product_version"],
            "workload_config": hashlib.sha256(workload.read_bytes()).hexdigest(),
            "serving_config": hashlib.sha256(
                json.dumps([sorted(serving), sorted(recipes)]).encode()
            ).hexdigest(),
        },
        serving_pods,
        router_pods,
    )


class EppNightlyPlugin(LlmDGuideLLMPlugin):
    """Keep llm-d's reports and compute the nightly's comparable scalar KPIs."""

    def compute_kpis(self, model: UnifiedRunModel) -> tuple[list[KpiRecord], KpiComputationStatus]:
        records, warnings = [], []
        processed = 0
        for node in model.test_nodes:
            benchmark_path = next(
                (path for path in node.artifact_paths if is_benchmarks_artifact(path)), None
            )
            if benchmark_path is None:
                continue
            (benchmark,) = json.loads(benchmark_path.read_text())["benchmarks"]
            workload = benchmark_path.parent.parent / "src" / "guidellm-config.yaml"
            labels, serving, routers = _test_identity(node, workload)
            kpis = _guidellm_kpis(benchmark["metrics"])
            dump = next(
                node.directory.glob(
                    "*__prometheus_metrics/*__capture_prometheus_db_uwm/prom_db/open_metrics.gz"
                ),
                None,
            )
            if dump is None:
                warnings.append("User-workload Prometheus dump unavailable")
            else:
                # GuideLLM reports the measurement boundaries after excluding warm-up and cooldown.
                start = benchmark["start_time"]
                end = benchmark["end_time"]
                try:
                    kpis.extend(_prometheus_kpis(dump, start, end, serving, routers))
                except (OSError, EOFError, zlib.error, ValueError) as error:
                    warnings.append(
                        f"Could not read nightly Prometheus KPIs ({type(error).__name__})"
                    )

            for kpi in kpis:
                kpi.labels = labels
                kpi.run_id = str(node.test_path)
                kpi.timestamp = node.test_labels["timing"]["benchmark"]["start"]
            records.extend(kpis)
            processed += 1

        if not records:
            return [], KpiComputationStatus.failure_status("No nightly benchmark KPIs found")
        status = KpiComputationStatus.success_status(processed, len(model.test_nodes))
        status.warnings.extend(warnings)
        return records, status


def get_plugin() -> EppNightlyPlugin:
    return EppNightlyPlugin()
