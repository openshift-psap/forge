"""Shared S3 upload helpers for vLLM traces and EPP CPU profiles.

Moved from projects/rhaiis/postprocess/s3_dashboard.py so that any project
using the profiler toolbox can upload traces; rhaiis keeps its dashboard
CSV sync where it is.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

_PROFILER_NAMES = {"pytorch": "PyTorch trace", "epp": "EPP CPU profile"}


@dataclass(frozen=True)
class ProfilerArtifact:
    path: Path
    kind: Literal["pytorch", "epp"]
    label: str | None


def _match_profile_label(trace_name: str, profile_labels: list[str]) -> str | None:
    """Match a trace filename to a profile label.

    The label must appear as a complete component after 'run' (the gate
    value embedded in the trace name) followed by '.', '_' or end-of-name,
    so a label that is a prefix of a longer label ('isl512_osl512' vs
    'isl512_osl5120') cannot capture the other's traces.
    """
    for label in profile_labels:
        if re.search(rf"run{re.escape(label)}(?=[._]|$)", trace_name):
            return label
    return None


def select_rank0_profiler_traces(trace_files: Iterable[str | Path]) -> list[Path]:
    """Return existing rank-0 Chrome trace files, sorted by name."""
    selected = []
    for trace_file in trace_files:
        path = Path(trace_file)
        if path.is_file() and path.name.startswith("trace_rank0_") and path.suffix == ".json":
            selected.append(path)
    return sorted(selected)


def pytorch_profiler_artifacts(
    trace_files: Iterable[str | Path], profile_labels: list[str]
) -> list[ProfilerArtifact]:
    """Associate each discovered rank-0 trace with its workload label."""
    artifacts = []
    for path in select_rank0_profiler_traces(trace_files):
        label = (
            profile_labels[0]
            if len(profile_labels) == 1
            else _match_profile_label(path.name, profile_labels)
        )
        artifacts.append(ProfilerArtifact(path, "pytorch", label))
    return artifacts


def upload_profiler_traces_to_s3(
    profiles: list[ProfilerArtifact],
    *,
    model_name: str,
    accelerator: str,
    tp_size: int,
    version: str,
    s3_bucket: str,
    s3_prefix: str,
    vault_name: str,
    credentials_file: str = "aws.credentials",
    dry_run: bool = False,
    epp_image_digest: str | None = None,
) -> dict[str, Any]:
    """Upload profiling files with one S3 client.

    EPP uses the epp/ subdirectory of its profile label, with an image
    digest subdirectory when available. The result includes the paths
    uploaded successfully, even when other files fail.
    """
    if not profiles:
        return {"status": "skipped", "reason": "no profiler files found"}

    profilers = " and ".join(dict.fromkeys(_PROFILER_NAMES[profile.kind] for profile in profiles))
    if dry_run:
        logger.info("DRY RUN: Would upload %d files to S3 (%s)", len(profiles), profilers)
        return {"status": "success", "dry_run": True, "trace_count": len(profiles)}

    from botocore.exceptions import ClientError

    from projects.caliper.cli.s3_export import create_s3_client, get_aws_credentials

    credentials_path = get_aws_credentials(vault_name, credentials_file)
    if not credentials_path:
        error = (
            f"{profilers} upload could not start: AWS credentials not found in vault {vault_name}"
        )
        logger.error("%s", error)
        return {"status": "failed", "error": error, "uploaded": 0}

    try:
        s3 = create_s3_client(credentials_path)
    except Exception as exc:
        error = f"{profilers} upload could not start: {exc}"
        logger.error("%s", error)
        return {"status": "failed", "error": error, "uploaded": 0}

    accel_folder = _accelerator_s3_folder(accelerator)
    model_encoded = model_name.replace("/", "--")
    prefix = f"{s3_prefix}/{accel_folder}/{model_encoded}/tp{tp_size}/{version}"
    epp_folder = f"epp/{epp_image_digest}" if epp_image_digest else "epp"
    uploaded_files = []
    failures = []
    for profile in profiles:
        profile_file = profile.path
        is_epp = profile.kind == "epp"
        kind = _PROFILER_NAMES[profile.kind]
        try:
            if not profile.label:
                raise ValueError("no matching profile label")
            if not profile_file.is_file():
                raise FileNotFoundError("profile file is missing from the run artifacts")
            name = f"{epp_folder}/{profile_file.name}" if is_epp else profile_file.name
            s3_key = f"{prefix}/{profile.label}/{name}"
            try:
                s3.head_object(Bucket=s3_bucket, Key=s3_key)
            except ClientError as e:
                status_code = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status_code != 404:
                    raise
                # No existing trace at this key; nothing to back up.
            else:
                # The existing trace is backed up before the overwrite. A
                # failed backup must propagate: overwriting anyway and then
                # deleting the local copy would lose data with no report.
                s3.copy_object(
                    Bucket=s3_bucket,
                    CopySource={"Bucket": s3_bucket, "Key": s3_key},
                    Key=s3_key + ".bak",
                )
                logger.info("Backed up existing %s at s3://%s/%s", kind, s3_bucket, s3_key)

            s3.upload_file(
                str(profile_file),
                s3_bucket,
                s3_key,
                ExtraArgs={
                    "ContentType": "application/octet-stream" if is_epp else "application/json"
                },
            )
            logger.info("Uploaded %s to s3://%s/%s", kind, s3_bucket, s3_key)
            uploaded_files.append(profile_file)
        except Exception as exc:
            error = f"{kind} upload failed for {profile_file.name}: {exc}"
            logger.error("%s", error)
            failures.append(error)

    result = {
        "status": "success",
        "uploaded": len(uploaded_files),
        "uploaded_files": uploaded_files,
    }
    if failures:
        result.update(status="failed", error="\n".join(failures))
    return result


def _accelerator_s3_folder(accelerator: str) -> str:
    upper = accelerator.upper()
    if upper.startswith("H200"):
        return "H200"
    if upper.startswith("B200"):
        return "B200"
    if upper.startswith("MI300"):
        return "MI300x"
    return accelerator
