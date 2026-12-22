"""Capture lifecycle composition for project orchestration.

Resolves tracing settings, deploys the collector, records benchmark windows,
captures traces, and removes the collector. Only orchestration calls this:
it reads project configuration and hands explicit typed inputs to the toolbox
commands. Shared helpers and toolbox commands never import project
orchestration.

Benchmark windows are passed to ``capture_traces`` via a temporary manifest,
which the toolbox records under its own ``src/`` artifact directory.
"""

from __future__ import annotations

import json
import logging
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from projects.cluster.library.tracing.models import (
    CaptureIdentity,
    CollectionStatus,
    TraceWindow,
    TracingSettings,
    settings_from_config,
)
from projects.cluster.toolbox.capture_traces.main import run as capture_traces
from projects.cluster.toolbox.cleanup_trace_collector.main import (
    run as cleanup_trace_collector,
)
from projects.cluster.toolbox.deploy_trace_collector.main import (
    run as deploy_trace_collector,
)

logger = logging.getLogger(__name__)

WINDOWS_FILENAME = "trace-windows.json"


class TracingLifecycleError(RuntimeError):
    """Raised when trace collection cannot complete as requested."""


@dataclass
class CaptureSession:
    """State for one deployment capture, shared across sequential workloads."""

    identity: CaptureIdentity
    settings: TracingSettings
    roles: list[str] = field(default_factory=list)
    windows: list[TraceWindow] = field(default_factory=list)
    trace_dir: Path | None = None

    def add_window(self, window: TraceWindow) -> None:
        self.windows.append(window)


def resolve_settings() -> TracingSettings:
    """Resolve tracing settings from project configuration."""
    from projects.core.library import config

    return settings_from_config(config.project.get_config)


def start_capture(
    *,
    job_id: str,
    capture_id: str,
    project: str,
    namespace: str,
    deployment_id: str,
    settings: TracingSettings | None = None,
    roles: list[str | None] | None = None,
) -> CaptureSession:
    """Deploy the collector and return a capture session.

    Returns ``None`` semantics via :class:`TracingLifecycleError` only when
    tracing is enabled but cannot start; callers must handle a disabled capture
    by not creating a session at all.
    """
    settings = settings or resolve_settings()
    if not settings.enabled:
        raise TracingLifecycleError("start_capture called with tracing disabled")

    identity = CaptureIdentity(
        job_id=job_id,
        capture_id=capture_id,
        project=project,
        namespace=namespace,
        deployment_id=deployment_id,
    )

    session = CaptureSession(
        identity=identity,
        settings=settings,
        roles=[r for r in (roles or []) if r],
    )
    try:
        _deploy_collector(identity, settings)
    except BaseException:
        # The deploy can fail after applying its resources (e.g. the readiness
        # wait times out or the run is interrupted). The caller gets no session
        # to clean up, so remove them here; the deploy error or interrupt is
        # still the one raised.
        cleanup_after_failure(session)
        raise
    return session


def cleanup_after_failure(session: CaptureSession) -> None:
    """Remove the collector while another error is being raised.

    A cleanup failure here is notified instead of raised, so it does not
    replace the error that explains why tracing failed.
    """
    try:
        cleanup(session)
    except Exception:
        from projects.core.library.ci import add_notification_file

        logger.exception("Trace collector cleanup after a tracing failure also failed")
        add_notification_file(
            "tracing-cleanup-failed",
            "Trace collector cleanup failed; its resources may remain in the namespace.",
        )


def _deploy_collector(identity: CaptureIdentity, settings: TracingSettings) -> None:
    """Deploy and verify the collector through the owning toolbox command."""
    deploy_trace_collector(
        namespace=identity.namespace,
        capture_id=identity.capture_id,
        job_id=identity.job_id,
        project=identity.project,
        deployment_id=identity.deployment_id,
        mode=settings.mode.value,
        sample_ratio=settings.sample_ratio,
        collector_image=settings.collector_image,
        storage_size=settings.storage_size,
        storage_class=settings.storage_class,
        ready_timeout_seconds=settings.ready_timeout_seconds,
    )


def record_window(
    session: CaptureSession,
    *,
    test_id: str,
    start: datetime,
    end: datetime,
    artifact_dir: Path | None = None,
) -> TraceWindow:
    """Record a benchmark window for a test, in UTC."""
    window = TraceWindow(
        test_id=test_id,
        start=_utc_iso(start),
        end=_utc_iso(end),
        artifact_dir=str(artifact_dir) if artifact_dir is not None else "",
        project=session.identity.project,
        namespace=session.identity.namespace,
        deployment_id=session.identity.deployment_id,
    )
    session.add_window(window)
    return window


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def capture(session: CaptureSession) -> CollectionStatus:
    """Snapshot, transfer, sanitize, and publish bundles for every window."""
    if not session.windows:
        logger.info("No trace windows recorded; nothing to capture")
        return CollectionStatus.EMPTY

    payload = [w.to_dict() for w in session.windows]
    with tempfile.TemporaryDirectory(prefix="forge-trace-windows-") as temp_dir:
        src_windows_file = Path(temp_dir) / WINDOWS_FILENAME
        src_windows_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        trace_dir = capture_traces(
            namespace=session.identity.namespace,
            capture_id=session.identity.capture_id,
            src_windows_file=str(src_windows_file),
            project=session.identity.project,
            job_id=session.identity.job_id,
            deployment_id=session.identity.deployment_id,
            mode=session.settings.mode.value,
            sample_ratio=session.settings.sample_ratio,
            collector_image=session.settings.collector_image,
            instrumentation_roles=",".join(session.roles),
            settle_timeout_seconds=session.settings.settle_timeout_seconds,
            max_bundle_bytes=session.settings.max_bundle_bytes,
        )

    session.trace_dir = Path(trace_dir)
    result_path = session.trace_dir / "trace-capture-result.json"
    if not result_path.is_file():
        raise TracingLifecycleError("capture did not produce a trace-capture-result.json")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    status = result.get("status", "failed")
    try:
        return CollectionStatus(status)
    except ValueError as exc:
        raise TracingLifecycleError(f"invalid capture status '{status}'") from exc


def cleanup(session: CaptureSession) -> None:
    """Remove the collector and spool."""
    cleanup_trace_collector(
        namespace=session.identity.namespace,
        capture_id=session.identity.capture_id,
        job_id=session.identity.job_id,
        project=session.identity.project,
        deployment_id=session.identity.deployment_id,
    )
