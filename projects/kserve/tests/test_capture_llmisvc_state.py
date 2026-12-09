"""Sitemap registration of the capture_llmisvc_state command artifacts."""

from types import SimpleNamespace

import pytest
import yaml

import projects.core.library.env as env
from projects.core import sitemap
from projects.kserve.toolbox.capture_llmisvc_state import main as capture_state


@pytest.fixture()
def artifact_dir(tmp_path, monkeypatch):
    """A per-test ARTIFACT_DIR, initialized like projects/core/tests/conftest.py does."""
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    monkeypatch.setenv("ARTIFACT_DIR", str(artifact))
    env.init()
    return artifact


def _fake_shell(monkeypatch):
    """A shell.run that serves one pod with one container, and writes its logs."""

    def fake_run(command, stdout_dest=None, check=False, log_stdout=False, **kwargs):
        if stdout_dest is None:
            if "get pods -l" in command:
                return SimpleNamespace(stdout="pod-a\n", returncode=0)
            return SimpleNamespace(stdout="llmisvc-container\n", returncode=0)
        stdout_dest.parent.mkdir(parents=True, exist_ok=True)
        stdout_dest.write_text("log line\n" * 20)  # above the too-small threshold
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(
        capture_state, "shell", SimpleNamespace(run=fake_run, mkdir=lambda *args: None)
    )


def test_pod_log_capture_registers_the_log_files(monkeypatch, artifact_dir):
    _fake_shell(monkeypatch)
    args = SimpleNamespace(llmisvc_name="test-llmisvc", artifact_dir=artifact_dir)
    context = SimpleNamespace(target_namespace="test-namespace")

    captured, files = capture_state._capture_pod_container_logs(
        args,
        context,
        artifact_dir / "artifacts/logs",
        namespace="test-namespace",
        selector="app.kubernetes.io/name=test-llmisvc",
        component="llmisvc",
    )
    assert (captured, files) == (1, 1)

    captured, files = capture_state._capture_pod_container_logs(
        args,
        context,
        artifact_dir / "artifacts/logs/previous",
        namespace="test-namespace",
        selector="app.kubernetes.io/name=test-llmisvc",
        component="llmisvc",
        file_suffix=".previous",
        oc_flags="--previous",
    )
    assert (captured, files) == (1, 1)

    document = yaml.safe_load(sitemap.flush().read_text())

    entry = document["entries"]["artifacts/logs/pod-a-llmisvc-container.log"]
    assert entry["type"] == "log_file"
    assert entry["level"] == "info"
    assert entry["category"] == "diagnostic"
    assert entry["metadata"] == {"component": "llmisvc"}
    assert entry["description"] == "current logs of pod pod-a, container llmisvc-container"
    assert entry["producer"].startswith("projects/kserve/toolbox/capture_llmisvc_state/main.py:")

    previous = document["entries"]["artifacts/logs/previous/pod-a-llmisvc-container.previous.log"]
    assert previous["type"] == "log_file"
    assert previous["metadata"] == {"component": "llmisvc", "previous": True}
    assert previous["description"] == ("previous logs of pod pod-a, container llmisvc-container")
