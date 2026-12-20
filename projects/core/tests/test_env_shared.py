"""Initialization of Forge's optional private workspace shared across steps."""

from pathlib import Path

import pytest

from projects.core.library import env


def test_shared_workspace_is_optional_and_does_not_reuse_previous_value(monkeypatch, tmp_path):
    monkeypatch.delenv("FORGE_SHARED_DIR", raising=False)
    monkeypatch.setattr(env, "FORGE_SHARED_DIR", tmp_path / "previous-job")

    env.init()

    assert env.FORGE_SHARED_DIR is None
    assert not (tmp_path / "previous-job").exists()


def test_shared_workspace_is_created_once_and_survives_artifact_directory_changes(
    monkeypatch, tmp_path
):
    shared = tmp_path / "private" / "shared"
    monkeypatch.setenv("FORGE_SHARED_DIR", str(shared))
    monkeypatch.setattr(env, "FORGE_SHARED_DIR", None)

    env.init()

    assert isinstance(env.FORGE_SHARED_DIR, Path)
    assert env.FORGE_SHARED_DIR == shared.resolve()
    assert shared.is_dir()
    assert shared.stat().st_mode & 0o777 == 0o700
    marker = shared / "saved-state"
    marker.write_text("test-state")
    with env.TempArtifactDir(env.ARTIFACT_DIR / "next-task"):
        assert env.FORGE_SHARED_DIR == shared.resolve()
    env.init()
    assert marker.read_text() == "test-state"


# --- ARTIFACT_DIR module attribute ---


@pytest.fixture
def _restore_tls_artifact_dir():
    """Keep the thread-local ARTIFACT_DIR intact across these tests."""
    previous = env.get_tls_artifact_dir()
    yield
    if previous is None:
        try:
            del env._tls_artifact_dir.val
        except AttributeError:
            pass
    else:
        env._set_tls_artifact_dir(previous)


def test_artifact_dir_assignment_routes_to_thread_local(_restore_tls_artifact_dir, tmp_path):
    env.ARTIFACT_DIR = tmp_path

    assert env.ARTIFACT_DIR == tmp_path
    # must not create a real module attribute shadowing the dynamic resolution
    assert "ARTIFACT_DIR" not in vars(env)


def test_artifact_dir_rejects_values_that_are_not_paths(_restore_tls_artifact_dir, tmp_path):
    """Coercion would make a read give back something else than was assigned."""
    for value in (str(tmp_path), 42):
        with pytest.raises(TypeError, match="must be a pathlib.Path"):
            env.ARTIFACT_DIR = value

    assert "ARTIFACT_DIR" not in vars(env)
    assert env.ARTIFACT_DIR == env._GLOBAL_ARTIFACT_DIR


def test_init_does_not_create_a_module_attribute(_restore_tls_artifact_dir):
    """A `global ARTIFACT_DIR` assignment in init() would bypass __setattr__."""
    env.init()

    assert "ARTIFACT_DIR" not in vars(env)


def test_artifact_dir_none_assignment_clears_the_override(_restore_tls_artifact_dir, tmp_path):
    env.ARTIFACT_DIR = tmp_path / "some-override"

    env.ARTIFACT_DIR = None

    assert "ARTIFACT_DIR" not in vars(env)
    # falls back to the global copy set by the autouse env.init(): neither
    # the override, nor None read back from a module attribute
    assert env.ARTIFACT_DIR == env._GLOBAL_ARTIFACT_DIR


def test_monkeypatch_artifact_dir_survives_teardown(
    _restore_tls_artifact_dir, monkeypatch, tmp_path
):
    """Regression: monkeypatch.setattr used to poison the module permanently.

    The teardown restored the "old" value read through __getattr__ (None) as a
    real module attribute, shadowing every later env.ARTIFACT_DIR read in the
    process — breaking unrelated test suites (caliper, ibmcloud_cluster).
    """
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)

    assert env.ARTIFACT_DIR == tmp_path
    monkeypatch.undo()
    assert "ARTIFACT_DIR" not in vars(env)
    assert env.ARTIFACT_DIR == env._GLOBAL_ARTIFACT_DIR
