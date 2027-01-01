"""CPT matrix launcher for RHAIIS nightly releases.

Expands a pipeline from ``projects/rhaiis/orchestration/cpt.d/cpt.yaml`` (for
example ``cpt-rhaiis-3.6-h200``) into one FournosJob per model entry, submits
all jobs to Fournos/Kueue, and posts a single kickoff summary to Slack.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from projects.core.dsl.utils.k8s import sanitize_k8s_name
from projects.core.library import ci as ci_lib
from projects.core.library import config, env
from projects.core.nightly.base_launcher import NightlyLauncher
from projects.core.nightly.base_receiver import ResolvedImage
from projects.core.nightly.base_verifier import NightlyVerifier
from projects.core.nightly.handler import _get_fjob_env
from projects.fournos_launcher.toolbox.submit_and_wait.main import run as submit_and_wait

logger = logging.getLogger(__name__)

_DEFAULT_CPT_FILE = Path(__file__).resolve().parents[1] / "orchestration" / "cpt.d" / "cpt.yaml"
_TP_SUFFIX_RE = re.compile(r"^(?P<preset>.+)/tp(?P<tp>\d+)$", re.IGNORECASE)
_TP_ARG_KEYS = {
    "vllm": "tensor-parallel-size",
    "sglang": "tp-size",
    "trtllm": "tp_size",
}
_K8S_NAME_MAX = 63


@dataclass(frozen=True)
class CptModelJobSpec:
    """Resolved launch parameters for one model in a CPT pipeline matrix."""

    model_entry: str
    model_preset: str
    tp: int
    gpu_type: str
    engine: str
    accelerator: str
    workloads: list[str]
    args: list[str]
    overrides: dict[str, Any]
    display_name: str
    job_name: str


def parse_cpt_model_entry(model_entry: str) -> tuple[str, int | None]:
    """Split a CPT ``__models`` key like ``llama-70b/tp4`` into ``(preset, tp)``."""
    match = _TP_SUFFIX_RE.fullmatch(model_entry.strip())
    if not match:
        return model_entry.strip(), None
    return match.group("preset"), int(match.group("tp"))


def build_cpt_job_name(
    *,
    version: str,
    model_entry: str,
    launch_id: str,
    index: int,
) -> str:
    """Build a unique, K8s-valid FournosJob name (<= 63 chars) for a CPT model.

    RHAIIS deployment naming and post-cleanup key off the final hyphen-delimited
    token of ``FJOB_NAME``, so the final token encodes both the per-launch ID
    and the model index (e.g. ``a1b2c301``) to prevent collisions across
    concurrent or retried matrix launches.
    """
    clean_launch = re.sub(r"[^a-z0-9]+", "", launch_id.lower())
    if not clean_launch:
        raise ValueError(f"launch_id must contain alphanumeric characters, got {launch_id!r}")
    suffix = f"-{clean_launch}{index:02d}"
    version_slug = re.sub(r"[^a-z0-9]+", "-", version.lower()).strip("-")
    model_slug = re.sub(r"[^a-z0-9]+", "-", model_entry.lower()).strip("-")
    prefix = f"rhaiis-{version_slug}-{model_slug}"
    max_prefix = _K8S_NAME_MAX - len(suffix)
    truncated_prefix = prefix[:max_prefix].rstrip("-")
    return sanitize_k8s_name(f"{truncated_prefix}{suffix}")


def expand_cpt_pipeline(
    *,
    cpt_file: Path,
    cpt_pipeline: str,
    cluster: str,
    image: ResolvedImage,
    compare_version: str,
    base_overrides: dict[str, Any],
    slack_user: str,
    child_experiment: str | None,
    version_key: str | None,
    launch_id: str,
) -> list[CptModelJobSpec]:
    """Expand a CPT pipeline definition into per-model FournosJob specs."""
    data = yaml.safe_load(cpt_file.read_text(encoding="utf-8")) or {}
    if cpt_pipeline not in data or not isinstance(data[cpt_pipeline], dict):
        raise ValueError(f"CPT pipeline {cpt_pipeline!r} not found in {cpt_file}")

    pipeline_def = data[cpt_pipeline]
    engine = str(pipeline_def.get("__engine") or "vllm").strip()
    accelerator = str(pipeline_def.get("__accelerator") or "nvidia").strip()
    gpu_type = str(pipeline_def.get("__gpu_type") or "").strip()
    allowed_clusters = list(pipeline_def.get("__clusters") or [])
    if allowed_clusters and cluster not in allowed_clusters:
        raise ValueError(
            f"Cluster {cluster!r} is not supported by CPT pipeline {cpt_pipeline!r} "
            f"(allowed: {allowed_clusters})"
        )

    default_workloads = list(pipeline_def.get("__workloads") or [])
    global_overrides = {
        key: value for key, value in pipeline_def.items() if not key.startswith("__")
    }
    models = pipeline_def.get("__models") or {}
    if not isinstance(models, dict) or not models:
        raise ValueError(f"CPT pipeline {cpt_pipeline!r} defines no __models")

    tp_arg_key = _TP_ARG_KEYS.get(engine)
    jobs: list[CptModelJobSpec] = []

    for index, (model_entry, raw_model_cfg) in enumerate(models.items(), start=1):
        model_cfg = dict(raw_model_cfg or {}) if isinstance(raw_model_cfg, dict) else {}
        model_preset, parsed_tp = parse_cpt_model_entry(model_entry)
        model_workloads = list(model_cfg.get("__workloads") or default_workloads)
        model_overrides = {
            key: value for key, value in model_cfg.items() if not key.startswith("__")
        }

        overrides: dict[str, Any] = dict(global_overrides)
        overrides.update(base_overrides)
        overrides.update(model_overrides)

        if model_workloads:
            overrides["tests.rhaiis.workload_keys"] = model_workloads

        tp_override_key = f"rhaiis.engines.{engine}.args.{tp_arg_key}" if tp_arg_key else None
        effective_tp = parsed_tp
        if effective_tp is None and tp_override_key and tp_override_key in overrides:
            effective_tp = int(overrides[tp_override_key])
        if effective_tp is None:
            effective_tp = 1
        if tp_override_key:
            overrides.setdefault(tp_override_key, effective_tp)

        overrides["rhaiis.accelerator"] = accelerator
        overrides["rhaiis.engine"] = engine
        overrides.update(image.overrides)

        if compare_version:
            overrides["tests.rhaiis.compare_version"] = compare_version
        else:
            overrides.pop("tests.rhaiis.compare_version", None)

        if slack_user:
            overrides["tests.rhaiis.slack_user"] = slack_user

        if version_key:
            overrides[version_key] = image.version

        if child_experiment:
            overrides["caliper.export.backend.mlflow.config.experiment"] = child_experiment

        args = [accelerator, engine, cluster, model_preset]
        display_name = f"nightly {cpt_pipeline} {image.version} {model_entry} ({cluster})"
        job_name = build_cpt_job_name(
            version=image.version,
            model_entry=model_entry,
            launch_id=launch_id,
            index=index,
        )

        jobs.append(
            CptModelJobSpec(
                model_entry=model_entry,
                model_preset=model_preset,
                tp=effective_tp,
                gpu_type=gpu_type,
                engine=engine,
                accelerator=accelerator,
                workloads=model_workloads,
                args=args,
                overrides=overrides,
                display_name=display_name,
                job_name=job_name,
            )
        )

    return jobs


def build_cpt_job_annotations(
    *,
    cpt_run_id: str,
    cpt_pipeline: str,
    project: str,
    version: str,
    cluster: str,
    fournos_pipeline: str,
    owner: str,
    forge_source: str,
    configured_model_count: int,
    started_at: str,
    spec: CptModelJobSpec,
) -> dict[str, str]:
    """Build FournosJob annotations so Control Center groups the matrix on its CPT Jobs view."""
    image_key = f"rhaiis.engines.{spec.engine}.images.{spec.accelerator}"
    metadata = {
        "project": project,
        "pipeline_key": cpt_pipeline,
        "version_label": version,
        "cluster": cluster,
        "accelerator": spec.accelerator,
        "engine": spec.engine,
        "engine_version": str(spec.overrides.get(image_key) or ""),
        "fournos_pipeline": fournos_pipeline,
        "forge_source": forge_source,
        "owner": owner,
        "configured_model_count": configured_model_count,
        "started_at": started_at,
        "model_key": spec.model_entry,
        "model_name": spec.model_entry,
        "model_preset": spec.model_preset,
        "workloads": list(spec.workloads),
    }
    return {
        "fournos.dev/cpt-run-id": cpt_run_id,
        "fournos.dev/cpt-pipeline-key": cpt_pipeline,
        "fournos.dev/cpt-run-metadata": json.dumps(metadata, separators=(",", ":")),
    }


def format_kickoff_slack_message(
    *,
    version: str,
    compare_version: str,
    serving_image: str,
    cpt_pipeline: str,
    cluster: str,
    priority: str,
    owner: str,
    slack_user: str,
    submitted_jobs: list[tuple[str, str]],
) -> str:
    """Format the single Slack kickoff summary posted when a nightly CPT matrix starts."""
    from projects.rhaiis.postprocess.regression import (
        _format_owner_line,
        _format_slack_user_line,
    )

    user_line = _format_slack_user_line(slack_user)
    owner_line = _format_owner_line(owner)
    compare_line = f"*Compare Version:* {compare_version}\n" if compare_version else ""
    image_line = f"*Image:* `{serving_image}`\n" if serving_image else ""
    priority_suffix = f" (`priority: {priority}`)" if priority else ""

    lines = [
        ":rocket: *RHAIIS Nightly vLLM CPT Matrix Triggered*\n",
        f"{user_line}"
        f"{owner_line}"
        f"*Version:* {version}\n"
        f"{compare_line}"
        f"{image_line}"
        f"*CPT Pipeline:* `{cpt_pipeline}`\n"
        f"*Cluster:* {cluster}{priority_suffix}\n"
        f"*Jobs Launched:* {len(submitted_jobs)}",
    ]

    if submitted_jobs:
        preview = "\n".join(
            f"• `{model_entry}` → `{job_name}`" for model_entry, job_name in submitted_jobs
        )
        lines.append(f"\n*Submitted Jobs:*\n{preview}")

    return "\n".join(lines)


def _send_kickoff_slack_message(message: str) -> bool:
    """Post the kickoff summary to the configured RHAIIS Slack channel."""
    from projects.rhaiis.postprocess.regression import (
        _get_slack_channel_id,
        _send_via_topsail_bot,
    )

    channel_id = _get_slack_channel_id()
    if not channel_id:
        logger.warning("tests.rhaiis.slack_channel_id is empty; skipping kickoff Slack message")
        return False

    if config.project.get_config("caliper.export.dry_run", False):
        logger.info("DRY RUN kickoff Slack message:\n%s", message)
        return True

    return _send_via_topsail_bot(
        message,
        notification_vault="psap-forge-notifications",
        channel_id=channel_id,
    )


class RhaiisCptNightlyLauncher(NightlyLauncher):
    """Expand a RHAIIS CPT pipeline and submit one FournosJob per model."""

    def __init__(self, launcher_config: dict):
        super().__init__(launcher_config)
        cpt_pipeline = launcher_config.get("cpt_pipeline")
        if not isinstance(cpt_pipeline, str) or not cpt_pipeline.strip():
            raise ValueError("RhaiisCptNightlyLauncher requires a non-empty 'cpt_pipeline'")
        self.cpt_pipeline = cpt_pipeline.strip()
        cpt_file = launcher_config.get("cpt_file")
        self.cpt_file = Path(cpt_file) if cpt_file else _DEFAULT_CPT_FILE
        self.child_experiment = launcher_config.get("child_experiment")
        self.slack_user = str(launcher_config.get("slack_user") or "").strip()
        self.notify_kickoff = bool(launcher_config.get("notify_kickoff", True))
        self.wait = bool(launcher_config.get("wait", False))
        self.ttl = str(launcher_config.get("ttl") or "24h")

    def _resolve_compare_version(self, image: ResolvedImage, last_version: str | None) -> str:
        """Prefer the receiver's previous-major baseline; fall back to last_version if absent."""
        receiver_baseline = str(image.overrides.get("tests.rhaiis.compare_version") or "").strip()
        if receiver_baseline and receiver_baseline != image.version:
            return receiver_baseline
        if last_version and last_version != image.version:
            return last_version
        return ""

    def launch(
        self,
        *,
        project: str,
        image: ResolvedImage,
        last_version: str | None,
        verifier_cfg: dict,
        verifier: NightlyVerifier,
    ) -> dict[str, str] | None:
        cluster = config.project.get_config("nightly.fjob.cluster")
        if not cluster:
            raise ValueError("nightly.fjob.cluster must be set for RhaiisCptNightlyLauncher")

        pipeline = config.project.get_config("nightly.fjob.pipeline")
        owner = config.project.get_config("nightly.fjob.owner")
        exclusive_cfg = config.project.get_config("nightly.fjob.exclusive")
        exclusive = False if exclusive_cfg is None else bool(exclusive_cfg)
        priority = config.project.get_config("nightly.fjob.priority") or ""
        capture_pod_logs = bool(config.project.get_config("nightly.fjob.capture_pod_logs"))
        fjob_env = config.project.get_config("nightly.fjob.env")
        extra_fjob_env = config.project.get_config("nightly.fjob.extraEnv")
        job_env = _get_fjob_env(fjob_env, extra_fjob_env)
        base_overrides = dict(config.project.get_config("nightly.forge.configOverrides") or {})
        version_key = config.project.get_config("nightly.forge.version_key")
        slack_user = self.slack_user or str(
            config.project.get_config("tests.rhaiis.slack_user", "") or ""
        )
        namespace = os.environ.get("FOURNOS_WORKLOAD_NAMESPACE", "fournos-workloads")

        compare_version = self._resolve_compare_version(image, last_version)
        cpt_run_id = str(uuid4())
        launch_id = cpt_run_id.replace("-", "")[:6]
        started_at = datetime.now(UTC).isoformat()
        forge_source = job_env.get("PULL_PULL_SHA") or job_env.get("PULL_NUMBER") or "main"

        job_specs = expand_cpt_pipeline(
            cpt_file=self.cpt_file,
            cpt_pipeline=self.cpt_pipeline,
            cluster=cluster,
            image=image,
            compare_version=compare_version,
            base_overrides=base_overrides,
            slack_user=slack_user,
            child_experiment=self.child_experiment,
            version_key=version_key,
            launch_id=launch_id,
        )

        logger.info(
            "Launching %d CPT FournosJobs for %s (%s on %s, cpt_run_id=%s, priority=%s, compare=%s)",
            len(job_specs),
            image.version,
            self.cpt_pipeline,
            cluster,
            cpt_run_id,
            priority or "<default>",
            compare_version or "<none>",
        )

        submitted_jobs: list[tuple[str, str]] = []
        for spec in job_specs:
            annotations = build_cpt_job_annotations(
                cpt_run_id=cpt_run_id,
                cpt_pipeline=self.cpt_pipeline,
                project=project,
                version=image.version,
                cluster=cluster,
                fournos_pipeline=pipeline,
                owner=owner,
                forge_source=forge_source,
                configured_model_count=len(job_specs),
                started_at=started_at,
                spec=spec,
            )
            job_context = submit_and_wait(
                project,
                cluster_name=cluster,
                clusterless=False,
                args=spec.args,
                variables_overrides=spec.overrides,
                job_name=spec.job_name,
                namespace=namespace,
                owner=owner,
                display_name=spec.display_name,
                pipeline_name=pipeline,
                env=job_env,
                exclusive=exclusive,
                gpu_count=spec.tp,
                gpu_type=spec.gpu_type or None,
                priority=priority,
                annotations=annotations,
                ttl=self.ttl,
                capture_pod_logs=capture_pod_logs if self.wait else False,
                wait=self.wait,
            )
            final_name = getattr(job_context, "final_job_name", None) or spec.job_name
            submitted_jobs.append((spec.model_entry, final_name))

        summary = {
            "cpt_run_id": cpt_run_id,
            "cpt_pipeline": self.cpt_pipeline,
            "version": image.version,
            "compare_version": compare_version,
            "cluster": cluster,
            "priority": priority,
            "jobs": [
                {"model": model_entry, "job_name": job_name}
                for model_entry, job_name in submitted_jobs
            ],
        }
        (env.ARTIFACT_DIR / "submitted_cpt_jobs.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8"
        )

        ci_lib.add_notification_file(
            "nightly-cpt-launched",
            f"Launched {len(submitted_jobs)} CPT jobs ({self.cpt_pipeline}) on {cluster} "
            f"for {image.version}"
            + (f" (comparing vs {compare_version})" if compare_version else ""),
        )

        if self.notify_kickoff:
            serving_image = next(
                (v for k, v in image.overrides.items() if ".images." in k),
                "",
            )
            kickoff_msg = format_kickoff_slack_message(
                version=image.version,
                compare_version=compare_version,
                serving_image=serving_image,
                cpt_pipeline=self.cpt_pipeline,
                cluster=cluster,
                priority=priority,
                owner=owner,
                slack_user=slack_user,
                submitted_jobs=submitted_jobs,
            )
            try:
                sent = _send_kickoff_slack_message(kickoff_msg)
                if not sent:
                    logger.warning("Kickoff Slack notification was not delivered")
            except Exception:
                logger.warning("Failed to send kickoff Slack notification", exc_info=True)

        metadata: dict[str, str] = {}
        if self.child_experiment:
            metadata["test_experiment"] = self.child_experiment
        return metadata or None
