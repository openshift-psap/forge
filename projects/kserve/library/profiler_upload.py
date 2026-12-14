"""Shared S3 upload helpers for vLLM profiler traces.

Moved from projects/rhaiis/postprocess/s3_dashboard.py so that any project
using the profiler toolbox can upload traces; rhaiis keeps its dashboard
CSV sync where it is.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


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


def select_rank0_profiler_traces(trace_files: Iterable[Path]) -> list[Path]:
    """Return existing rank-0 Chrome trace files, sorted by name."""
    selected = []
    for trace_file in trace_files:
        path = Path(trace_file)
        if path.is_file() and path.name.startswith("trace_rank0_") and path.suffix == ".json":
            selected.append(path)
    return sorted(selected)


def upload_profiler_traces_to_s3(
    traces_dir: Path | Iterable[Path],
    *,
    model_name: str,
    accelerator: str,
    tp_size: int,
    version: str,
    profile_labels: list[str],
    s3_bucket: str,
    s3_prefix: str,
    vault_name: str,
    credentials_file: str = "aws.credentials",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Upload profiler traces to S3.

    Accepts a directory or an iterable of trace files. Only rank-0 traces are
    uploaded to s3://{bucket}/{prefix}/{accel}/{model}/tp{N}/{version}/{profile_label}/.
    """
    if isinstance(traces_dir, Path):
        if not traces_dir.exists():
            return {"status": "skipped", "reason": f"traces dir not found: {traces_dir}"}
        candidates = traces_dir.iterdir()
    else:
        candidates = traces_dir

    trace_files = select_rank0_profiler_traces(candidates)
    if not trace_files:
        return {"status": "skipped", "reason": "no rank-0 trace files found"}

    if dry_run:
        logger.info("DRY RUN: Would upload %d traces to S3", len(trace_files))
        return {"status": "success", "dry_run": True, "trace_count": len(trace_files)}

    from botocore.exceptions import ClientError

    from projects.caliper.cli.s3_export import create_s3_client, get_aws_credentials

    credentials_path = get_aws_credentials(vault_name, credentials_file)
    if not credentials_path:
        return {"status": "failed", "error": f"AWS credentials not found in vault {vault_name}"}

    accel_folder = _accelerator_s3_folder(accelerator)
    model_encoded = model_name.replace("/", "--")
    uploaded = 0

    try:
        s3 = create_s3_client(credentials_path)

        for trace_file in trace_files:
            matched_label = _match_profile_label(trace_file.name, profile_labels)
            if not matched_label:
                matched_label = profile_labels[0] if len(profile_labels) == 1 else None
            if not matched_label:
                logger.warning("Could not match trace %s to a profile label", trace_file.name)
                continue

            s3_key = (
                f"{s3_prefix}/{accel_folder}/{model_encoded}"
                f"/tp{tp_size}/{version}/{matched_label}/{trace_file.name}"
            )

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
                logger.info("Backed up existing trace at s3://%s/%s", s3_bucket, s3_key)

            s3.upload_file(
                str(trace_file),
                s3_bucket,
                s3_key,
                ExtraArgs={"ContentType": "application/json"},
            )
            logger.info("Uploaded trace to s3://%s/%s", s3_bucket, s3_key)
            uploaded += 1

        return {"status": "success", "uploaded": uploaded}
    except Exception as e:
        logger.error("Trace upload failed: %s", e)
        return {"status": "failed", "error": str(e), "uploaded": uploaded}


def _accelerator_s3_folder(accelerator: str) -> str:
    upper = accelerator.upper()
    if upper.startswith("H200"):
        return "H200"
    if upper.startswith("B200"):
        return "B200"
    if upper.startswith("MI300"):
        return "MI300x"
    return accelerator
