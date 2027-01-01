"""Tests for nightly Fournos job setup."""

import json
import pathlib

import pytest
import yaml

import projects.core.nightly.handler as nightly_handler
from projects.core.nightly.handler import _get_fjob_env

BASE_CONFIG = pathlib.Path(nightly_handler.__file__).parent / "base_config.yaml"


def _job_env(env_cfg, extra_env=None):
    return _get_fjob_env(env_cfg, extra_env)


def test_first_configured_value_wins(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _job_env({"PULL_PULL_SHA": "configured-sha", "PULL_NUMBER": 456}) == {
        "PULL_PULL_SHA": "configured-sha"
    }


def test_configured_value_beats_inherited_earlier_key(monkeypatch):
    """A configured value wins even when an earlier-listed key is inherited."""
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")

    assert _job_env({"PULL_PULL_SHA": None, "PULL_NUMBER": 456}) == {"PULL_NUMBER": "456"}


def test_forwards_every_key_set_in_the_parent(monkeypatch):
    """With nothing configured, the child keeps the parent's resolved commit
    AND its PR identity: the Fournos bootstrap pins the checkout on the SHA,
    while PULL_NUMBER makes the child report its result on the PR."""
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _job_env({"PULL_PULL_SHA": None, "PULL_NUMBER": None}) == {
        "PULL_PULL_SHA": "parent-sha",
        "PULL_NUMBER": "123",
    }


def test_inherits_parent_value_of_a_later_key(monkeypatch):
    monkeypatch.delenv("PULL_PULL_SHA", raising=False)
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _job_env({"PULL_PULL_SHA": None, "PULL_NUMBER": None}) == {"PULL_NUMBER": "123"}


def test_no_env_when_nothing_is_configured_or_inherited(monkeypatch):
    monkeypatch.delenv("PULL_PULL_SHA", raising=False)
    monkeypatch.delenv("PULL_NUMBER", raising=False)

    assert _job_env({"PULL_PULL_SHA": None, "PULL_NUMBER": None}) == {}


def test_env_keys_are_generic(monkeypatch):
    """Any env key works: the list carries no sha/number semantics."""
    monkeypatch.setenv("CUSTOM_SHA", "parent-sha")
    monkeypatch.delenv("CUSTOM_NUMBER", raising=False)

    assert _job_env({"CUSTOM_NUMBER": 456, "CUSTOM_SHA": None}) == {"CUSTOM_NUMBER": "456"}
    assert _job_env({"CUSTOM_NUMBER": None, "CUSTOM_SHA": None}) == {"CUSTOM_SHA": "parent-sha"}


@pytest.mark.parametrize(
    "env_cfg",
    [
        {},
        None,
        "PULL_PULL_SHA",
        {"": None},
        {"  ": None},
        {"PULL_PULL_SHA": True},
        {"PULL_PULL_SHA": {"value": "abc"}},
        {"PULL_PULL_SHA": ["abc"]},
    ],
)
def test_invalid_fjob_env_is_rejected(env_cfg):
    with pytest.raises(ValueError, match="nightly.fjob.env"):
        _job_env(env_cfg)


def test_base_config_defines_the_nightly_schema():
    """The handler fetches these keys: the defaults file must always provide them,
    and the section schema must stay closed."""
    from projects.core.library.config import EXTRA_KEYS_ALLOWED_KEY

    base = yaml.safe_load(BASE_CONFIG.read_text())

    assert base.pop(EXTRA_KEYS_ALLOWED_KEY) is False, "the nightly section schema must be closed"
    assert base["fjob"].pop("exclusive") is None
    # every key the project chunks may set must be declared here — exactly these
    assert set(base) == {"source", "sources", "forge", "fjob", "force"}
    assert set(base["forge"]) == {"args", "configOverrides", "version_key"}
    assert set(base["fjob"]) == {
        "cluster",
        "priority",
        "pipeline",
        "owner",
        "env",
        "capture_pod_logs",
        "extraEnv",
    }
    for key in ("source", "sources"):
        assert base[key] is None, key
    for key in ("args", "configOverrides", "version_key"):
        assert base["forge"][key] is None, key
    assert base["fjob"]["cluster"] is None
    assert base["fjob"]["priority"] is None
    assert base["fjob"]["env"] == {"PULL_PULL_SHA": None, "PULL_NUMBER": None}
    assert base["fjob"]["extraEnv"] is None
    assert base["fjob"]["capture_pod_logs"] is True, "pod log capture defaults to on"
    assert base["force"] is False, "the nightly run must stay version-gated by default"
    # non-null defaults: any non-empty string is a valid value
    assert isinstance(base["fjob"]["pipeline"], str) and base["fjob"]["pipeline"]
    assert isinstance(base["fjob"]["owner"], str) and base["fjob"]["owner"]


@pytest.mark.parametrize("override", [588, "new", 0, ""])
def test_extra_env_overrides_configured_value(override):
    assert _job_env({"CUSTOM": "old"}, {"CUSTOM": override}) == {"CUSTOM": str(override)}


def test_extra_env_overrides_inherited_value(monkeypatch):
    monkeypatch.setenv("PULL_NUMBER", "582")
    assert _job_env({"PULL_NUMBER": None}, {"PULL_NUMBER": 588}) == {"PULL_NUMBER": "588"}


def test_null_extra_env_overrides_only_when_parent_has_value(monkeypatch):
    monkeypatch.setenv("CUSTOM", "parent")
    assert _job_env({"CUSTOM": "configured"}, {"CUSTOM": None}) == {"CUSTOM": "parent"}
    monkeypatch.delenv("CUSTOM")
    assert _job_env({"CUSTOM": "configured"}, {"CUSTOM": None}) == {"CUSTOM": "configured"}


def test_extra_child_environment_is_forwarded_alongside_both_pull_identifiers(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "582")

    assert _job_env(
        {"PULL_PULL_SHA": None, "PULL_NUMBER": None},
        {"PSAP_FORGE_WAIT_DURATION": "1200"},
    ) == {"PULL_PULL_SHA": "parent-sha", "PULL_NUMBER": "582", "PSAP_FORGE_WAIT_DURATION": "1200"}


def test_noop_nightly_exits_skipped():
    """A no-op night (no new version, no child job) reports the skipped category."""
    from projects.core.library.ci import ExitCategory
    from projects.core.nightly.entrypoint import _exit_status

    exit_code, category, reason = _exit_status("no-op")

    assert exit_code == 0
    assert category == ExitCategory.SKIPPED
    assert "no new image version" in reason


def test_successful_nightly_exits_success():
    """A night that launched the child job reports the success category."""
    from projects.core.nightly.entrypoint import _exit_status

    assert _exit_status("success") is None


def test_unknown_nightly_outcome_is_rejected():
    """An outcome that escaped the handler's contract raises instead of
    silently reporting success."""
    import pytest

    from projects.core.nightly.entrypoint import _exit_status

    with pytest.raises(ValueError, match="Unknown nightly outcome"):
        _exit_status("error")


def test_nightly_status_parameters_include_child_mlflow_parent_url(monkeypatch, tmp_path):
    monkeypatch.setattr(nightly_handler.env, "ARTIFACT_DIR", tmp_path)
    (tmp_path / "nightly_outcome.txt").write_text("success")

    nightly_handler._create_test_metadata(
        "0123456789abcdef",
        "mcp_gateway_version",
        {
            "run_url": "https://mlflow.example/#/experiments/17/runs/parent-run/artifacts",
            "test_experiment": "mcp-gw-cpt-ghcr",
        },
    )

    metadata_dirs = list(tmp_path.glob("*__nightly_metadata"))
    assert len(metadata_dirs) == 1
    parameters = json.loads((metadata_dirs[0] / "parameters.json").read_text())
    metadata = yaml.safe_load((metadata_dirs[0] / "__caliper_test_metadata__.yaml").read_text())
    assert parameters["outcome"] == "success"
    assert metadata["completion"] == {
        "success": True,
        "message": "The nightly child job completed successfully.",
    }
    assert parameters["mcp_gateway_version"] == "0123456789abcdef"
    assert (
        parameters["child_mlflow_run_url"]
        == "https://mlflow.example/#/experiments/17/runs/parent-run/artifacts"
    )
    assert parameters["test_experiment"] == "mcp-gw-cpt-ghcr"


class _FakeVerifier:
    """Verifier stub with a fixed last-tested version."""

    last_tested: str | None = "digest-abc"

    def __init__(self, cfg):
        pass

    def get_last_tested_version(self):
        return self.last_tested


def _run_confirm_nightly(monkeypatch, tmp_path, *, force, last_tested="digest-abc"):
    """Run _confirm_nightly against stubs; returns (metadata, job_submitted)."""
    from projects.core.nightly.base_receiver import ResolvedImage

    _FakeVerifier.last_tested = last_tested
    submitted = []

    def fake_create(*args, **kwargs):
        submitted.append(args)
        return {"run_url": "https://mlflow.example/child"}

    monkeypatch.setattr(nightly_handler, "_resolve_class", lambda path: _FakeVerifier)
    monkeypatch.setattr(nightly_handler, "_create_fournos_job", fake_create)
    monkeypatch.setattr(nightly_handler.env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(nightly_handler.ci_lib, "add_notification_file", lambda *a, **k: None)

    class _Cfg:
        def get_config(self, key, *args, **kwargs):
            assert key == "nightly.force", f"unexpected config fetch: {key}"
            return force

    monkeypatch.setattr(nightly_handler.config, "project", _Cfg())

    metadata = nightly_handler._confirm_nightly(
        "proj", ResolvedImage(version="digest-abc", overrides={}), "src", {"class": "fake"}
    )
    return metadata, bool(submitted)


def test_force_retriggers_despite_matching_version(monkeypatch, tmp_path):
    """nightly.force ignores the verifier verdict and submits the child job."""
    metadata, submitted = _run_confirm_nightly(monkeypatch, tmp_path, force=True)

    assert submitted
    assert metadata == {"run_url": "https://mlflow.example/child"}
    assert (tmp_path / "nightly_outcome.txt").read_text() == "success"


def test_matching_version_noops_without_force(monkeypatch, tmp_path):
    """Without force, an already-tested version is a no-op."""
    metadata, submitted = _run_confirm_nightly(monkeypatch, tmp_path, force=False)

    assert not submitted
    assert metadata is None
    assert (tmp_path / "nightly_outcome.txt").read_text() == "no-op"


def test_new_version_triggers_without_force(monkeypatch, tmp_path):
    """Without force, a version difference still triggers the child job."""
    metadata, submitted = _run_confirm_nightly(
        monkeypatch, tmp_path, force=False, last_tested="digest-old"
    )

    assert submitted
    assert (tmp_path / "nightly_outcome.txt").read_text() == "success"


def test_child_job_notification_reports_name_and_mlflow_link(monkeypatch, tmp_path):
    """The spawned child job is reported as a markdown notification carrying
    its name and MLflow link, overriding the plain-text nightly-triggered one."""
    from projects.core.nightly.base_receiver import ResolvedImage

    class _FakeVerifier:
        def __init__(self, cfg):
            pass

        def get_last_tested_version(self):
            return "digest-old"

    notifications = []

    def fake_add_notification_file(name, message, **kwargs):
        notifications.append((name, message, kwargs))

    monkeypatch.setattr(nightly_handler, "_resolve_class", lambda path: _FakeVerifier)
    monkeypatch.setattr(
        nightly_handler,
        "_create_fournos_job",
        lambda *a, **k: {
            "run_url": "https://mlflow.example/#/experiments/17/runs/child",
            "test_experiment": "nightly-rhoai-ag-praxis",
            "fjob_name": "forge-ag-praxis-20261221-000000",
        },
    )
    monkeypatch.setattr(nightly_handler.env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(nightly_handler.ci_lib, "add_notification_file", fake_add_notification_file)

    class _Cfg:
        def get_config(self, key, *args, **kwargs):
            assert key == "nightly.force", f"unexpected config fetch: {key}"
            return False

    monkeypatch.setattr(nightly_handler.config, "project", _Cfg())

    nightly_handler._confirm_nightly(
        "proj", ResolvedImage(version="digest-abc", overrides={}), "src", {"class": "fake"}
    )

    markdown_notifications = [n for n in notifications if n[2].get("markdown")]
    assert len(markdown_notifications) == 1
    name, message, _kwargs = markdown_notifications[0]

    assert name == "nightly-triggered"
    assert "forge-ag-praxis-20261221-000000" in message
    assert "https://mlflow.example/#/experiments/17/runs/child" in message

    # the plain-text notification is still written first, with its own summary
    plain = [n for n in notifications if not n[2].get("markdown")]
    assert [n[0] for n in plain] == ["nightly-triggered"]


def _fake_notifications(monkeypatch):
    notifications = []

    def fake_add_notification_file(name, message, **kwargs):
        notifications.append((name, message, kwargs))

    monkeypatch.setattr(nightly_handler.ci_lib, "add_notification_file", fake_add_notification_file)
    return notifications


class _LinkVerifier:
    """Verifier stub resolving a fixed child run URL."""

    def get_job_run_metadata(self, job_name):
        return {"run_url": f"https://mlflow.example/#/experiments/17/runs/{job_name}"}


def test_child_pipeline_failure_reports_test_failure(monkeypatch):
    """A child pipeline failure is the test verdict: the exit category is
    test_failure, not the generic internal_error. The reported error stays
    short — the FournosJob-level details are not carried in the message."""
    from projects.core.library.ci import ExitCategory
    from projects.fournos_launcher.toolbox.submit_and_wait.main import FournosJobFailureError

    _fake_notifications(monkeypatch)

    job_error = FournosJobFailureError(
        "forge-ag-praxis-20261221-191919", "Tasks Completed: 6 (Failed: 1)", "psap-automation"
    )
    error = nightly_handler._child_job_failed(_LinkVerifier(), job_error)

    assert error.category == ExitCategory.TEST_FAILURE
    assert str(error) == "The nightly child job `forge-ag-praxis-20261221-191919` failed."
    assert "Tasks Completed" not in str(error)
    assert "https://" not in str(error)


def test_child_failure_notification_links_child_run(monkeypatch):
    """The failure notification is markdown and carries the child MLflow link."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import FournosJobFailureError

    notifications = _fake_notifications(monkeypatch)

    job_error = FournosJobFailureError(
        "forge-ag-praxis-20261221-191919", "Tasks Completed: 6 (Failed: 1)", "psap-automation"
    )
    error = nightly_handler._child_job_failed(_LinkVerifier(), job_error)

    name, message, kwargs = notifications[-1]
    assert name == "nightly-child-failed"
    assert kwargs.get("markdown")
    assert "forge-ag-praxis-20261221-191919" in message
    assert "https://mlflow.example/#/experiments/17/runs/forge-ag-praxis-20261221-191919" in message
    # the exit reason stays short: the job name only, the link is not carried
    assert str(error) == "The nightly child job `forge-ag-praxis-20261221-191919` failed."


def test_child_failure_notification_without_run_url(monkeypatch):
    """When the child MLflow run cannot be resolved, a plain-text notification
    still reports the failure, and the job name is the only pointer left."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import FournosJobFailureError

    notifications = _fake_notifications(monkeypatch)

    class _NoLinkVerifier:
        pass

    job_error = FournosJobFailureError(
        "forge-ag-praxis-20261221-191919", "Tasks Completed: 6 (Failed: 1)", "psap-automation"
    )
    error = nightly_handler._child_job_failed(_NoLinkVerifier(), job_error)

    name, message, kwargs = notifications[-1]
    assert name == "nightly-child-failed"
    assert not kwargs.get("markdown")
    assert message == "The child job `forge-ag-praxis-20261221-191919` failed."
    assert str(error) == "The nightly child job `forge-ag-praxis-20261221-191919` failed."


@pytest.mark.parametrize("error_type", ["resolve", "not_found", "shutdown"])
def test_child_early_failures_report_infra_failure(monkeypatch, error_type):
    """Failures before the child produced a test verdict (resolver, missing
    job, shutdown) are infra failures."""
    from projects.core.library.ci import ExitCategory
    from projects.fournos_launcher.toolbox.submit_and_wait.main import FournosJobFailureError

    _fake_notifications(monkeypatch)

    job_error = FournosJobFailureError(
        "forge-ag-praxis-20261221-191919", "early failure", "psap-automation", error_type
    )
    error = nightly_handler._child_job_failed(_LinkVerifier(), job_error)

    assert error.category == ExitCategory.INFRA_FAILURE


def test_child_run_url_resolution_failure_stays_visible(monkeypatch):
    """A broken verifier does not mask the job failure: the URL resolution
    error is swallowed but the failure is still reported."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import FournosJobFailureError

    notifications = _fake_notifications(monkeypatch)

    class _BrokenVerifier:
        def get_job_run_metadata(self, job_name):
            raise RuntimeError("mlflow down")

    job_error = FournosJobFailureError("job", "Tasks Completed: 6 (Failed: 1)", "ns")
    error = nightly_handler._child_job_failed(_BrokenVerifier(), job_error)

    assert str(error) == "The nightly child job `job` failed."
    name, message, kwargs = notifications[-1]
    assert not kwargs.get("markdown")


def test_confirm_nightly_delegates_to_custom_launcher(monkeypatch, tmp_path):
    """When a source defines a launcher plugin, _confirm_nightly invokes it
    instead of the default single-job _create_fournos_job."""
    from projects.core.nightly.base_receiver import ResolvedImage

    class _Verifier:
        def __init__(self, cfg):
            pass

        def get_last_tested_version(self):
            return "vLLM-0.34.0"

    launched = []

    class _Launcher:
        def __init__(self, cfg):
            self.cfg = cfg

        def launch(self, *, project, image, last_version, verifier_cfg, verifier):
            launched.append((project, image.version, last_version, self.cfg))
            return {"test_experiment": "rhaiis-vllm-nightly"}

    class_map = {
        "fake.Verifier": _Verifier,
        "fake.Launcher": _Launcher,
    }
    monkeypatch.setattr(nightly_handler, "_resolve_class", lambda path: class_map[path])
    monkeypatch.setattr(
        nightly_handler,
        "_create_fournos_job",
        lambda *a, **k: pytest.fail("_create_fournos_job must not be called when launcher is set"),
    )
    monkeypatch.setattr(nightly_handler.env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(nightly_handler.ci_lib, "add_notification_file", lambda *a, **k: None)

    class _Cfg:
        def get_config(self, key, *args, **kwargs):
            assert key == "nightly.force"
            return False

    monkeypatch.setattr(nightly_handler.config, "project", _Cfg())

    metadata = nightly_handler._confirm_nightly(
        "rhaiis",
        ResolvedImage(version="vLLM-0.35.0", overrides={}),
        "vllm_dockerhub",
        {"class": "fake.Verifier"},
        {"class": "fake.Launcher", "cpt_pipeline": "cpt-rhaiis-3.6-h200"},
    )

    assert metadata == {"test_experiment": "rhaiis-vllm-nightly"}
    assert launched == [
        (
            "rhaiis",
            "vLLM-0.35.0",
            "vLLM-0.34.0",
            {"class": "fake.Launcher", "cpt_pipeline": "cpt-rhaiis-3.6-h200"},
        )
    ]
    assert (tmp_path / "nightly_outcome.txt").read_text() == "success"
