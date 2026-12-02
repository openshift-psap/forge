import gzip
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import projects.core.library.env as env
from projects.cluster.toolbox.capture_prometheus_db import main as capture
from projects.core import sitemap

OPENMETRICS = b'metric{app.kubernetes.io/version="1.2",namespace="test"} 1 123\n# EOF\n'
CORRECTED = OPENMETRICS.replace(b"app.kubernetes.io/version=", b'"app.kubernetes.io/version"=')


@pytest.fixture()
def artifact_dir(tmp_path, monkeypatch):
    """A per-test ARTIFACT_DIR, initialized like projects/core/tests/conftest.py does."""
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    monkeypatch.setenv("ARTIFACT_DIR", str(artifact))
    env.init()
    return artifact


def _context(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)  # validate_parameters does this in the real flow
    return SimpleNamespace(
        output_dir=output_dir,
        start_time=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 1, 10, 20, tzinfo=UTC),
        start_ms=123000,
        end_ms=124000,
        temp_dir="/prometheus/.capture-tmp-123000",
        namespace="openshift-monitoring",
        pod_name="prometheus-k8s-0",
        container="prom",
    )


def _mock_pod(monkeypatch, dumped):
    """Mock oc_exec (dump, gzip -t, stat) and oc_cp_from_pod."""

    def fake_oc_exec(*command, **kwargs):
        if command[:2] == ("gzip", "-t"):
            return SimpleNamespace(returncode=0, stdout="")
        if command[:2] == ("stat", "-c"):
            return SimpleNamespace(returncode=0, stdout=f"{len(dumped)}\n")
        assert command[:2] == ("sh", "-c"), command
        assert "| gzip >" in command[2], command
        return SimpleNamespace(returncode=0, stdout="")

    def fake_oc_cp_from_pod(remote_path, local_path, **kwargs):
        Path(local_path).write_bytes(dumped)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(capture, "oc_exec", fake_oc_exec)
    monkeypatch.setattr(capture, "oc_cp_from_pod", fake_oc_cp_from_pod)


def test_capture_publishes_corrected_gzip(tmp_path, monkeypatch, artifact_dir):
    _mock_pod(monkeypatch, gzip.compress(OPENMETRICS))
    # output_dir outside the artifact dir, as a standalone caller would pass
    context = _context(tmp_path / "elsewhere")

    capture.dump_metrics.__wrapped__(
        SimpleNamespace(head_only=False, artifact_dir=artifact_dir), context
    )

    archive = tmp_path / "elsewhere" / "open_metrics.gz"
    assert gzip.decompress(archive.read_bytes()) == CORRECTED
    assert context.archive_size_bytes == archive.stat().st_size
    assert list((tmp_path / "elsewhere").iterdir()) == [archive]

    # the output is outside the artifact dir: nothing to declare in the sitemap
    assert artifact_dir.resolve() not in sitemap.writer._BUFFER


def test_capture_registers_the_dump_in_the_sitemap(monkeypatch, artifact_dir):
    _mock_pod(monkeypatch, gzip.compress(OPENMETRICS))
    context = _context(artifact_dir / "prom_db")

    capture.dump_metrics.__wrapped__(
        SimpleNamespace(head_only=False, artifact_dir=artifact_dir), context
    )

    document = yaml.safe_load(sitemap.flush().read_text())

    entry = document["entries"]["prom_db/open_metrics.gz"]
    assert entry["type"] == "prometheus_database"
    assert entry["format"] == "openmetrics+gzip"
    assert entry["level"] == "info"
    assert entry["category"] == "telemetry"
    assert entry["metadata"] == {
        "time_range": ["2026-12-01T10:00:00+00:00", "2026-12-01T10:20:00+00:00"]
    }
    assert entry["description"]
    assert entry["producer"].startswith("projects/cluster/toolbox/capture_prometheus_db/main.py:")


def test_capture_dumps_to_pod_file_and_retries_short_transfer(tmp_path, monkeypatch, artifact_dir):
    original = b"# EOF\n"
    dumped = gzip.compress(original)
    # First transfer comes up 5 bytes short, second one succeeds.
    copies = []

    def fake_oc_exec(*command, **kwargs):
        if command[:2] == ("stat", "-c"):
            return SimpleNamespace(returncode=0, stdout=f"{len(dumped)}\n")
        return SimpleNamespace(returncode=0, stdout="")

    def fake_oc_cp_from_pod(remote_path, local_path, **kwargs):
        copies.append(remote_path)
        Path(local_path).write_bytes(dumped[: len(dumped) - 5] if len(copies) == 1 else dumped)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(capture, "oc_exec", fake_oc_exec)
    monkeypatch.setattr(capture, "oc_cp_from_pod", fake_oc_cp_from_pod)

    context = _context(tmp_path)
    capture.dump_metrics.__wrapped__(
        SimpleNamespace(head_only=True, artifact_dir=artifact_dir), context
    )

    assert len(copies) == 2, "the truncated transfer should have been retried once"
    assert gzip.decompress((tmp_path / "open_metrics.gz").read_bytes()) == original


def test_capture_raises_after_exhausting_transfer_retries(tmp_path, monkeypatch, artifact_dir):
    original = b"# EOF\n"
    dumped = gzip.compress(original)
    copies = []

    def fake_oc_exec(*command, **kwargs):
        if command[:2] == ("stat", "-c"):
            return SimpleNamespace(returncode=0, stdout=f"{len(dumped)}\n")
        return SimpleNamespace(returncode=0, stdout="")

    def fake_oc_cp_from_pod(remote_path, local_path, **kwargs):
        copies.append(remote_path)
        Path(local_path).write_bytes(dumped[:-1])  # always one byte short
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(capture, "oc_exec", fake_oc_exec)
    monkeypatch.setattr(capture, "oc_cp_from_pod", fake_oc_cp_from_pod)

    with pytest.raises(RuntimeError, match="3 attempts"):
        capture.dump_metrics.__wrapped__(
            SimpleNamespace(head_only=True, artifact_dir=artifact_dir), _context(tmp_path)
        )

    assert len(copies) == 3


def test_capture_raises_on_pod_side_truncation(tmp_path, monkeypatch, artifact_dir):
    # gzip -t fails in the pod: the dump was cut before it could be verified.
    def fake_oc_exec(*command, **kwargs):
        if command[:2] == ("gzip", "-t"):
            raise subprocess.CalledProcessError(1, "gzip -t")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(capture, "oc_exec", fake_oc_exec)
    monkeypatch.setattr(
        capture, "oc_cp_from_pod", lambda *a, **k: pytest.fail("must not be reached")
    )

    with pytest.raises(subprocess.CalledProcessError):
        capture.dump_metrics.__wrapped__(
            SimpleNamespace(head_only=True, artifact_dir=artifact_dir), _context(tmp_path)
        )


def test_capture_raises_on_corrupt_copied_file(tmp_path, monkeypatch, artifact_dir):
    # The transfer reports the expected size but the gzip stream is broken.
    corrupt = gzip.compress(b"# EOF\n")[:-4]
    _mock_pod(monkeypatch, corrupt)

    with pytest.raises(RuntimeError, match="corrupt"):
        capture.dump_metrics.__wrapped__(
            SimpleNamespace(head_only=True, artifact_dir=artifact_dir), _context(tmp_path)
        )
