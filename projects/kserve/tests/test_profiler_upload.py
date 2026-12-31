"""Tests for the shared profiler trace upload helpers."""

from __future__ import annotations

from pathlib import Path

from botocore.exceptions import ClientError

from projects.kserve.library.profiler_upload import (
    _match_profile_label,
    pytorch_profiler_artifacts,
    upload_profiler_traces_to_s3,
)


def _client_error(status_code: int, operation: str = "HeadObject") -> ClientError:
    return ClientError(
        {
            "Error": {"Code": str(status_code), "Message": "boom"},
            "ResponseMetadata": {"HTTPStatusCode": status_code},
        },
        operation,
    )


class _FakeS3:
    def __init__(self, head_error: Exception | None = None, copy_error: Exception | None = None):
        self.head_error = head_error
        self.copy_error = copy_error
        self.copied: list[dict] = []
        self.uploaded: list[tuple[str, str]] = []

    def head_object(self, **_kwargs):
        if self.head_error:
            raise self.head_error

    def copy_object(self, **kwargs):
        if self.copy_error:
            raise self.copy_error
        self.copied.append(kwargs)

    def upload_file(self, path, bucket, key, **_kwargs):
        self.uploaded.append((bucket, key))


def _upload_with_fake_s3(
    monkeypatch, fake_s3: _FakeS3, labels: list[str], trace_name: str, tmp_path: Path
) -> dict:
    trace = tmp_path / trace_name
    trace.touch()

    monkeypatch.setattr(
        "projects.caliper.cli.s3_export.get_aws_credentials", lambda *_a, **_k: "/creds"
    )
    monkeypatch.setattr(
        "projects.caliper.cli.s3_export.create_s3_client", lambda *_a, **_k: fake_s3
    )

    return upload_profiler_traces_to_s3(
        pytorch_profiler_artifacts([trace], labels),
        model_name="openai/gpt-oss-120b",
        accelerator="H100",
        tp_size=1,
        version="vLLM-0.24.0",
        s3_bucket="bucket",
        s3_prefix="pytorch-profiles/llm-d",
        vault_name="vault",
    )


def test_match_profile_label_requires_a_complete_component() -> None:
    """A label that is a prefix of a longer label must not capture its traces."""
    trace = "trace_rank0_pid1_runisl512_osl5120_range500-503.json"

    # The longer label matches regardless of the order the labels are listed in
    assert _match_profile_label(trace, ["isl512_osl512", "isl512_osl5120"]) == "isl512_osl5120"
    assert _match_profile_label(trace, ["isl512_osl5120", "isl512_osl512"]) == "isl512_osl5120"

    # The short label alone is not a complete component of this trace name
    assert _match_profile_label(trace, ["isl512_osl512"]) is None

    # Regular matching: the gate value followed by '_' or '.' (or end of name)
    assert (
        _match_profile_label("trace_rank0_runisl128_osl128.json", ["isl128_osl128"])
        == "isl128_osl128"
    )
    assert (
        _match_profile_label("trace_rank0_runisl128_osl128", ["isl128_osl128"]) == "isl128_osl128"
    )
    assert _match_profile_label("trace_rank0_pid1.json", ["isl128_osl128"]) is None


def test_upload_skips_backup_when_no_existing_object(monkeypatch, tmp_path: Path) -> None:
    """A 404 from head_object means nothing to back up; the upload proceeds."""
    fake_s3 = _FakeS3(head_error=_client_error(404))

    result = _upload_with_fake_s3(
        monkeypatch,
        fake_s3,
        ["isl128_osl128"],
        "trace_rank0_runisl128_osl128.json",
        tmp_path,
    )

    assert result["status"] == "success"
    assert result["uploaded"] == 1
    assert fake_s3.copied == []
    assert len(fake_s3.uploaded) == 1


def test_upload_fails_when_backup_copy_fails(monkeypatch, tmp_path: Path) -> None:
    """A failed backup must not be swallowed: the upload fails instead of
    overwriting the existing trace and letting the caller delete its local copy."""
    fake_s3 = _FakeS3(copy_error=_client_error(500, "CopyObject"))

    result = _upload_with_fake_s3(
        monkeypatch,
        fake_s3,
        ["isl128_osl128"],
        "trace_rank0_runisl128_osl128.json",
        tmp_path,
    )

    assert result["status"] == "failed"
    assert result["uploaded"] == 0
    assert fake_s3.uploaded == []


def test_upload_fails_on_head_lookup_error(monkeypatch, tmp_path: Path) -> None:
    """A Forbidden head_object is not absence: the upload fails loudly."""
    fake_s3 = _FakeS3(head_error=_client_error(403))

    result = _upload_with_fake_s3(
        monkeypatch,
        fake_s3,
        ["isl128_osl128"],
        "trace_rank0_runisl128_osl128.json",
        tmp_path,
    )

    assert result["status"] == "failed"
    assert result["uploaded"] == 0


def test_upload_backs_up_existing_object(monkeypatch, tmp_path: Path) -> None:
    fake_s3 = _FakeS3()

    result = _upload_with_fake_s3(
        monkeypatch,
        fake_s3,
        ["isl128_osl128"],
        "trace_rank0_runisl128_osl128.json",
        tmp_path,
    )

    assert result["status"] == "success"
    assert len(fake_s3.copied) == 1
    assert fake_s3.copied[0]["Key"].endswith(".bak")
