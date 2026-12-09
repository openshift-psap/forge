"""Sitemap registration of the deploy_llmisvc command artifacts."""

from types import SimpleNamespace

import pytest
import yaml

import projects.core.library.env as env
from projects.core import sitemap
from projects.kserve.toolbox.deploy_llmisvc import main as deploy


@pytest.fixture()
def artifact_dir(tmp_path, monkeypatch):
    """A per-test ARTIFACT_DIR, initialized like projects/core/tests/conftest.py does."""
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    monkeypatch.setenv("ARTIFACT_DIR", str(artifact))
    env.init()
    return artifact


def test_copy_manifest_registers_the_source_manifest(tmp_path, monkeypatch, artifact_dir):
    manifest = tmp_path / "llmisvc.yaml"
    manifest.write_text("metadata:\n  name: test-llmisvc\n")

    args = SimpleNamespace(inference_service_manifest_path=str(manifest), artifact_dir=artifact_dir)
    ctx = SimpleNamespace()

    deploy.copy_manifest_to_src.__wrapped__(args, ctx)

    assert ctx.inference_service_name == "test-llmisvc"
    assert (artifact_dir / "src" / "llmisvc.yaml").exists()

    document = yaml.safe_load(sitemap.flush().read_text())

    entry = document["entries"]["src/llmisvc.yaml"]
    assert entry["type"] == "manifest_bundle"
    assert entry["format"] == "yaml"
    assert entry["level"] == "debug"
    assert entry["category"] == "record"
    assert entry["metadata"] == {"resource": "llminferenceservice", "origin": "source"}
    assert entry["description"] == "LLMInferenceService manifest of test-llmisvc, as deployed"
    assert entry["producer"].startswith("projects/kserve/toolbox/deploy_llmisvc/main.py:")
