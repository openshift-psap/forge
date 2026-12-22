import logging

import pytest

from projects.core.ci_entrypoint import prepare_ci
from projects.core.library import ci as ci_lib


@pytest.mark.parametrize(("duration", "expected_timeout"), [("25", 25), (None, 600)])
def test_wait_for_step_uses_configured_duration_or_default(
    tmp_path, monkeypatch, caplog, duration, expected_timeout
):
    artifact_dir = tmp_path / "02__export-artifacts"
    artifact_dir.mkdir()
    completion_dir = tmp_path / "01__ibmcloud-destroy" / "000__ci_metadata"
    completion_dir.mkdir(parents=True)

    monkeypatch.setenv("ARTIFACT_DIR", str(artifact_dir))
    monkeypatch.setenv("PSAP_FORGE_WAIT_FOR_STEP", "01__ibmcloud-destroy")
    if duration is None:
        monkeypatch.delenv("PSAP_FORGE_WAIT_DURATION", raising=False)
    else:
        monkeypatch.setenv("PSAP_FORGE_WAIT_DURATION", duration)

    elapsed = [0]
    monkeypatch.setattr(prepare_ci.time, "time", lambda: elapsed[0])
    monkeypatch.setattr(
        prepare_ci.time,
        "sleep",
        lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
    )

    monkeypatch.setattr(ci_lib, "add_notification_file", lambda *_args, **_kwargs: None)
    with caplog.at_level(logging.ERROR):
        prepare_ci.wait_for_step_completion()

    assert f"did not appear within {expected_timeout}s" in caplog.text


@pytest.mark.parametrize("duration", ["invalid", "0", "-1"])
def test_wait_for_step_rejects_invalid_duration(tmp_path, monkeypatch, duration):
    artifact_dir = tmp_path / "02__export-artifacts"
    artifact_dir.mkdir()
    monkeypatch.setenv("ARTIFACT_DIR", str(artifact_dir))
    monkeypatch.setenv("PSAP_FORGE_WAIT_FOR_STEP", "01__ibmcloud-destroy")
    monkeypatch.setenv("PSAP_FORGE_WAIT_DURATION", duration)

    with pytest.raises(
        ValueError,
        match="PSAP_FORGE_WAIT_DURATION must be a positive number of seconds",
    ):
        prepare_ci.wait_for_step_completion()
