import logging
from pathlib import Path
from unittest.mock import Mock

from projects.core.library import config, env
from projects.core.nightly import handler
from projects.core.nightly.base_receiver import ResolvedImage
from projects.fournos_launcher.toolbox.submit_and_wait import main as launcher
from projects.skeleton.orchestration import test_skeleton


def test_clusterless_nightly_image_handoff(monkeypatch, tmp_path, caplog):
    orchestration = Path(test_skeleton.__file__).parent
    monkeypatch.setattr(config, "project", None)
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path / "parent")
    config.write_variables_override(["nightly-status"], {"project.name": "skeleton"})
    config.init(orchestration, apply_cluster_config=False)
    _, source = handler._get_source_config()
    digest = "sha256:" + "a" * 64
    image = f"quay.io/rhoai/rhoai-fbc-fragment@{digest}"
    resolved = ResolvedImage(
        digest,
        {
            "platform.rhoai.custom_catalog.image": image,
            "cpt.kpi.labels.product_version": "RHOAI-3.7.0-nightly.1",
        },
    )
    submit = Mock(return_value=None)
    monkeypatch.setattr(launcher, "run", submit)
    handler._create_fournos_job("skeleton", resolved, source["verifier"], None)
    job = submit.call_args.kwargs
    assert job["clusterless"] and not job["exclusive"]
    assert job["cluster_name"] is None

    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path / "child")
    config.project = None
    config.write_variables_override(job["args"], job["variables_overrides"])
    config.init(orchestration, apply_cluster_config=False)
    assert (
        config.project.get_config(config.project.get_config("nightly.forge.version_key")) == digest
    )
    monkeypatch.setattr(test_skeleton, "create_seed_data_with_completion", Mock())
    with caplog.at_level(logging.INFO):
        assert test_skeleton.do_test() == 0
    assert f"RHOAI catalog image: {image}" in caplog.text
