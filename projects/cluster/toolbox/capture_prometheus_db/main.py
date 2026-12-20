#!/usr/bin/env python3

"""
Capture Prometheus TSDB Toolbox

Extracts cluster Prometheus metrics for a specific time window and saves them
as a compressed OpenMetrics archive. The output can later be imported into a
local Prometheus instance for offline querying.

Can be run standalone:
    ./bin/run_toolbox cluster capture_prometheus_db \\
        "2026-07-26T10:00:00+00:00" \\
        "2026-07-26T10:20:00+00:00" \\
        /path/to/output
"""

from __future__ import annotations

import gzip
import logging
import shlex
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from projects.cluster.toolbox.capture_prometheus_db.public import (
    copy_openmetrics_with_quoted_labels,
)
from projects.core.dsl import always, entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc, oc_cp_from_pod, oc_exec

logger = logging.getLogger("DSL")

PROMETHEUS_NAMESPACE = "openshift-monitoring"
PROMETHEUS_POD = "prometheus-k8s-0"
PROMETHEUS_CONTAINER = "prometheus"
TSDB_PATH = "/prometheus"
COPY_CHUNK_BYTES = 16 * 1024 * 1024


@entrypoint
def run(
    start_time: datetime,
    end_time: datetime,
    output_dir: str | Path | None = None,
    *,
    pod_name: str = PROMETHEUS_POD,
    namespace: str = PROMETHEUS_NAMESPACE,
    container: str = PROMETHEUS_CONTAINER,
    head_only: bool = True,
) -> int:
    """
    Capture Prometheus metrics for a specific time window.

    Extracts all metrics between start_time and end_time from the cluster's
    Prometheus TSDB and writes them as a compressed OpenMetrics file to output_dir.

    Args:
        start_time: Start of the capture window (UTC)
        end_time: End of the capture window (UTC)
        output_dir: Directory to write the metrics archive into (optional, defaults to artifacts_dir/prom_db)
        pod_name: Prometheus pod to extract from
        namespace: Namespace where Prometheus runs
        container: Container name within the Prometheus pod
        head_only: if true, restrict the TSDB scan to the recent in-memory data
    """
    execute_tasks(locals())
    return 0


def _pod_kwargs(ctx) -> dict:
    """Return the common namespace/pod/container kwargs for oc_exec/oc_cp_from_pod."""
    return {"namespace": ctx.namespace, "pod": ctx.pod_name, "container": ctx.container}


def _parse_time(value) -> datetime:
    """Parse a datetime from string (ISO format) or pass through if already datetime.

    Naive datetimes are assumed UTC. Aware datetimes are normalized to UTC.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@task
def validate_parameters(args, ctx):
    """Validate inputs and compute time bounds."""

    ctx.start_time = _parse_time(args.start_time)
    ctx.end_time = _parse_time(args.end_time)

    if ctx.end_time <= ctx.start_time:
        raise ValueError("end_time must be after start_time")

    max_duration_seconds = 2 * 3600
    duration = (ctx.end_time - ctx.start_time).total_seconds()
    if duration > max_duration_seconds:
        raise ValueError(
            f"Test duration ({int(duration)}s) exceeds the 2-hour WAL window. "
            f"Tests longer than 2 hours require persistent block handling (not yet implemented)."
        )

    if args.output_dir is not None:
        ctx.output_dir = Path(args.output_dir)
    else:
        ctx.output_dir = args.artifact_dir / "prom_db"
    ctx.output_dir.mkdir(parents=True, exist_ok=True)
    ctx.start_ms = int(ctx.start_time.timestamp() * 1000)
    ctx.end_ms = int(ctx.end_time.timestamp() * 1000)
    ctx.duration_seconds = int((ctx.end_time - ctx.start_time).total_seconds())

    ctx.namespace = args.namespace
    ctx.pod_name = args.pod_name
    ctx.container = args.container

    return (
        f"Capture window: {ctx.start_time.isoformat()} → {ctx.end_time.isoformat()} "
        f"({ctx.duration_seconds}s)"
    )


@task
def validate_prometheus_pod(args, ctx):
    """Verify the Prometheus pod is running and accessible."""

    result = oc(
        "-n",
        ctx.namespace,
        "get",
        "pod",
        ctx.pod_name,
        "-o",
        "jsonpath={.status.phase}",
    )

    phase = result.stdout.strip()
    if phase != "Running":
        raise RuntimeError(
            f"Prometheus pod {ctx.pod_name} is in phase '{phase}', expected 'Running'"
        )

    return f"Prometheus pod {ctx.pod_name} is running"


@task
def create_temp_tsdb_dir(args, ctx):
    """Create a temp directory on the PVC, symlinking the WAL and chunks_head when head_only.

    This limits promtool to scanning only recent in-memory data (~1-2 GB)
    instead of the full TSDB which can be tens of GB.

    Stale directories left behind by interrupted runs are swept first so
    nothing accumulates on the Prometheus PVC.
    """

    ctx.temp_dir = f"{TSDB_PATH}/.capture-tmp-{ctx.start_ms}"

    # Directories untouched for more than 24h can only be from interrupted runs:
    # a live capture (30-minute dump timeout) is never that old.
    sweep_stale = (
        f"find {TSDB_PATH} -maxdepth 1 -type d -name '.capture-tmp-*' -mtime +0"
        " -exec rm -rf '{}' +"
    )
    symlinks = (
        f" && ln -sf {TSDB_PATH}/wal {ctx.temp_dir}/wal"
        f" && ln -sf {TSDB_PATH}/chunks_head {ctx.temp_dir}/chunks_head"
        if args.head_only
        else ""
    )

    oc_exec("sh", "-c", f"{sweep_stale} && mkdir -p {ctx.temp_dir}{symlinks}", **_pod_kwargs(ctx))

    return f"Created temp TSDB dir at {ctx.temp_dir}"


def _copy_raw_from_pod(
    local_path: Path, remote_path: str, expected_size: int, *, attempts: int = 3, **pod_kwargs
) -> None:
    """Copy the Prometheus dump in bounded chunks so failed transfers can resume."""
    local_path = Path(local_path)
    chunk_count = (expected_size + COPY_CHUNK_BYTES - 1) // COPY_CHUNK_BYTES
    logger.info(
        "Copying Prometheus dump in %d chunks of up to %d bytes",
        chunk_count,
        COPY_CHUNK_BYTES,
    )

    with tempfile.TemporaryDirectory(dir=local_path.parent) as transfer_dir:
        transfer_dir = Path(transfer_dir)
        assembled_path = transfer_dir / local_path.name
        with assembled_path.open("wb") as assembled:
            for chunk_index in range(chunk_count):
                chunk_offset = chunk_index * COPY_CHUNK_BYTES
                expected_chunk_size = min(COPY_CHUNK_BYTES, expected_size - chunk_offset)
                remote_chunk = f"{remote_path}.chunk-{chunk_index:05d}"
                local_chunk = transfer_dir / f"chunk-{chunk_index:05d}"
                stage_command = (
                    f"dd if={shlex.quote(remote_path)} of={shlex.quote(remote_chunk)} "
                    f"bs={COPY_CHUNK_BYTES} skip={chunk_index} count=1"
                )
                staged = oc_exec("sh", "-c", stage_command, check=False, **pod_kwargs)
                if staged.returncode != 0:
                    raise RuntimeError(
                        f"Could not stage Prometheus dump chunk {chunk_index + 1}/"
                        f"{chunk_count} from {remote_path}: {staged.stderr or ''}"
                    )

                _copy_chunk_from_pod(
                    local_chunk,
                    remote_chunk,
                    expected_chunk_size,
                    attempts=attempts,
                    chunk_label=f"{chunk_index + 1}/{chunk_count}",
                    **pod_kwargs,
                )
                oc_exec(
                    "sh",
                    "-c",
                    f"rm -f {shlex.quote(remote_chunk)}",
                    check=False,
                    **pod_kwargs,
                )
                with local_chunk.open("rb") as chunk:
                    shutil.copyfileobj(chunk, assembled)

        transferred = assembled_path.stat().st_size
        if transferred != expected_size:
            raise RuntimeError(
                f"Prometheus dump assembled to {transferred} bytes; expected "
                f"{expected_size} bytes from {remote_path}."
            )
        assembled_path.replace(local_path)


def _copy_chunk_from_pod(
    local_path: Path,
    remote_path: str,
    expected_size: int,
    *,
    attempts: int,
    chunk_label: str,
    **pod_kwargs,
) -> None:
    """Retry one bounded-size pod-to-runner transfer independently."""
    for attempt in range(1, attempts + 1):
        local_path.unlink(missing_ok=True)
        try:
            result = oc_cp_from_pod(
                remote_path, local_path, check=False, timeout_seconds=1800, **pod_kwargs
            )
        except Exception as error:
            transferred = local_path.stat().st_size if local_path.exists() else 0
            logger.warning(
                "Prometheus dump chunk %s attempt %d/%d raised %s after %d bytes",
                chunk_label,
                attempt,
                attempts,
                type(error).__name__,
                transferred,
            )
            if attempt == attempts:
                raise RuntimeError(
                    f"Could not copy Prometheus dump chunk {chunk_label} from the pod "
                    f"after {attempts} attempts."
                ) from error
            continue

        transferred = local_path.stat().st_size if local_path.exists() else 0
        if result.returncode == 0 and transferred == expected_size:
            return

        logger.warning(
            "Prometheus dump chunk %s attempt %d/%d failed "
            "(returncode=%d, transferred=%d bytes, expected=%d)",
            chunk_label,
            attempt,
            attempts,
            result.returncode,
            transferred,
            expected_size,
        )

    raise RuntimeError(
        f"Could not copy Prometheus dump chunk {chunk_label} from the pod after "
        f"{attempts} attempts: expected {expected_size} bytes from {remote_path}."
    )


@task
def dump_metrics(args, ctx):
    """Dump the TSDB on the pod, verify it, then copy it locally and quote label names."""

    remote_raw = f"{ctx.temp_dir}/raw.gz"

    dump_command = (
        f"promtool tsdb dump-openmetrics"
        f" --min-time={ctx.start_ms} --max-time={ctx.end_ms}"
        f" {ctx.temp_dir if args.head_only else TSDB_PATH}"
        f" | gzip > {remote_raw}"
    )
    result = oc_exec(
        "sh", "-c", dump_command, check=False, timeout_seconds=1800, **_pod_kwargs(ctx)
    )
    if result.returncode != 0:
        logger.warning(
            "promtool exited with code %d (torn WAL record is expected on live Prometheus)",
            result.returncode,
        )

    # The dump now lives on the pod filesystem: a pipeline killed mid-run
    # leaves a truncated stream, caught here instead of surfacing locally.
    oc_exec("gzip", "-t", remote_raw, **_pod_kwargs(ctx))
    remote_size = int(oc_exec("stat", "-c", "%s", remote_raw, **_pod_kwargs(ctx)).stdout.strip())

    output_file = ctx.output_dir / "open_metrics.gz"
    with tempfile.TemporaryDirectory(dir=ctx.output_dir) as temp_dir:
        local_raw = Path(temp_dir) / "raw.gz"
        _copy_raw_from_pod(local_raw, remote_raw, remote_size, **_pod_kwargs(ctx))

        corrected_file = Path(temp_dir) / output_file.name
        try:
            with (
                gzip.open(local_raw, "rb") as source,
                gzip.open(corrected_file, "wb", compresslevel=6) as destination,
            ):
                copy_openmetrics_with_quoted_labels(source, destination)
        except EOFError as exc:
            raise RuntimeError(
                f"The copied Prometheus dump is corrupt: expected {remote_size} bytes,"
                f" the local file holds {local_raw.stat().st_size}."
            ) from exc
        corrected_file.replace(output_file)

    ctx.archive_size_bytes = output_file.stat().st_size

    return f"Dumped metrics ({ctx.archive_size_bytes} bytes compressed)"


@always
@task
def cleanup_pod(args, ctx):
    """Remove temp files from the Prometheus pod."""

    temp_dir = getattr(ctx, "temp_dir", None)
    if not temp_dir:
        # validate_parameters failed before anything was created on the pod:
        # ctx.namespace/pod_name/container were never set, and there is nothing to clean.
        return "Nothing to clean up on the Prometheus pod"

    oc_exec("rm", "-rf", temp_dir, check=False, **_pod_kwargs(ctx))

    return "Cleaned up temp files on Prometheus pod"


if __name__ == "__main__":
    run.main()
