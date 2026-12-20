import gzip
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from projects.cluster.toolbox.capture_prometheus_db import main as capture


def _make_context(tmp_path):
    return SimpleNamespace(
        output_dir=tmp_path,
        start_ms=123000,
        end_ms=124000,
        temp_dir="/prometheus/.capture-tmp-123000",
        namespace="openshift-monitoring",
        pod_name="prometheus-k8s-0",
        container="prom",
    )


def _mock_pod(monkeypatch, dumped):
    """Mock the dump, chunk staging, validation and copy pod commands."""

    def fake_oc_exec(*command, **kwargs):
        if command[:2] == ("gzip", "-t"):
            return SimpleNamespace(returncode=0, stdout="")
        if command[:2] == ("stat", "-c"):
            return SimpleNamespace(returncode=0, stdout=f"{len(dumped)}\n")
        assert command[:2] == ("sh", "-c"), command
        assert any(marker in command[2] for marker in ("| gzip >", "dd if=", "rm -f ")), command
        return SimpleNamespace(returncode=0, stdout="")

    def fake_oc_cp_from_pod(remote_path, local_path, **kwargs):
        Path(local_path).write_bytes(dumped)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(capture, "oc_exec", fake_oc_exec)
    monkeypatch.setattr(capture, "oc_cp_from_pod", fake_oc_cp_from_pod)


def test_capture_publishes_corrected_gzip(tmp_path, monkeypatch):
    original = b'metric{app.kubernetes.io/version="1.2",namespace="test"} 1 123\n# EOF\n'
    _mock_pod(monkeypatch, gzip.compress(original))

    context = _make_context(tmp_path)
    capture.dump_metrics.__wrapped__(SimpleNamespace(head_only=False), context)

    archive = tmp_path / "open_metrics.gz"
    assert gzip.decompress(archive.read_bytes()) == original.replace(
        b"app.kubernetes.io/version=", b'"app.kubernetes.io/version"='
    )
    assert context.archive_size_bytes == archive.stat().st_size
    assert list(tmp_path.iterdir()) == [archive]


def test_capture_dumps_to_pod_file_and_retries_short_transfer(tmp_path, monkeypatch):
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

    context = _make_context(tmp_path)
    capture.dump_metrics.__wrapped__(SimpleNamespace(head_only=True), context)

    assert len(copies) == 2, "the truncated transfer should have been retried once"
    assert gzip.decompress((tmp_path / "open_metrics.gz").read_bytes()) == original


def test_capture_raises_after_exhausting_transfer_retries(tmp_path, monkeypatch):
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
        capture.dump_metrics.__wrapped__(SimpleNamespace(head_only=True), _make_context(tmp_path))

    assert len(copies) == 3


def test_capture_raises_on_pod_side_truncation(tmp_path, monkeypatch):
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
        capture.dump_metrics.__wrapped__(SimpleNamespace(head_only=True), _make_context(tmp_path))


def test_capture_raises_on_corrupt_copied_file(tmp_path, monkeypatch):
    # The transfer reports the expected size but the gzip stream is broken.
    corrupt = gzip.compress(b"# EOF\n")[:-4]
    _mock_pod(monkeypatch, corrupt)

    with pytest.raises(RuntimeError, match="corrupt"):
        capture.dump_metrics.__wrapped__(SimpleNamespace(head_only=True), _make_context(tmp_path))
