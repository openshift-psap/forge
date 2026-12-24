from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import projects.core.library.config as core_config
import projects.core.library.env as env
from projects.core.library.ci import CIError, ExitCategory


@pytest.fixture(autouse=True)
def _reset_project_config():
    core_config.project = None
    yield
    core_config.project = None


def _write_yaml(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def test_init_consolidates_config_chunks_into_top_level_sections(tmp_path: Path) -> None:
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.yaml",
        {
            "shared": {"source": "config-file"},
        },
    )
    _write_yaml(
        orchestration_dir / "config.d" / "runtime.yaml",
        {
            "override": "from-chunk",
            "nested": {"chunk_value": 2},
        },
    )
    _write_yaml(
        orchestration_dir / "config.d" / "platform.yaml",
        {"name": "rhoai", "channel": "stable"},
    )

    core_config.init(orchestration_dir, apply_cluster_config=False)

    assert core_config.project.get_config("runtime.override", print=False) == "from-chunk"
    assert core_config.project.get_config("runtime.nested.chunk_value", print=False) == 2
    assert core_config.project.get_config("platform.name", print=False) == "rhoai"
    assert core_config.project.get_config("shared.source", print=False) == "config-file"

    consolidated = yaml.safe_load((env.ARTIFACT_DIR / "config.yaml").read_text())
    assert consolidated["runtime"] == {
        "override": "from-chunk",
        "nested": {"chunk_value": 2},
    }
    assert consolidated["platform"] == {"name": "rhoai", "channel": "stable"}
    assert consolidated["shared"] == {"source": "config-file"}


def test_init_supports_projects_defined_only_with_config_d(tmp_path: Path) -> None:
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "runtime.yaml",
        {"default_preset": "smoke"},
    )
    _write_yaml(
        orchestration_dir / "config.d" / "platform.yaml",
        {"namespace": "test-ns"},
    )

    core_config.init(orchestration_dir, apply_cluster_config=False)

    assert core_config.project.get_config("runtime.default_preset", print=False) == "smoke"
    assert core_config.project.get_config("platform.namespace", print=False) == "test-ns"

    consolidated = yaml.safe_load((env.ARTIFACT_DIR / "config.yaml").read_text())
    assert consolidated["runtime"]["default_preset"] == "smoke"
    assert consolidated["platform"]["namespace"] == "test-ns"


def test_init_rejects_empty_config_d_when_config_yaml_is_missing(tmp_path: Path) -> None:
    orchestration_dir = tmp_path / "orchestration"
    (orchestration_dir / "config.d").mkdir(parents=True)

    with pytest.raises(ValueError, match="config YAML chunks"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_init_rejects_overlapping_sections_between_config_and_config_d(
    tmp_path: Path,
) -> None:
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.yaml",
        {"runtime": {"keep": "from-base"}},
    )
    _write_yaml(
        orchestration_dir / "config.d" / "runtime.yaml",
        {"override": "from-chunk"},
    )

    with pytest.raises(ValueError, match="defined in both"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_init_supports_yml_config_chunks(tmp_path: Path) -> None:
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "runtime.yml",
        {"default_preset": "smoke"},
    )

    core_config.init(orchestration_dir, apply_cluster_config=False)

    assert core_config.project.get_config("runtime.default_preset", print=False) == "smoke"


def test_config_chunk_starts_from_shared_defaults(tmp_path: Path, monkeypatch) -> None:
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {"mode": "off", "collector": {"image": "img:1", "storage_size": "10Gi"}},
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "tracing.yaml",
        {"__defaults": "component/defaults.yaml", "collector": {"storage_size": "20Gi"}},
    )

    core_config.init(orchestration_dir, apply_cluster_config=False)

    consolidated = yaml.safe_load((env.ARTIFACT_DIR / "config.yaml").read_text())
    assert consolidated["tracing"] == {
        "mode": "off",
        "collector": {"image": "img:1", "storage_size": "20Gi"},
    }


def test_config_chunk_rejects_missing_defaults_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(env, "FORGE_HOME", tmp_path)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "tracing.yaml",
        {"__defaults": "missing/defaults.yaml"},
    )

    with pytest.raises(ValueError, match="__defaults file not found"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_config_chunk_rejects_unknown_keys_in_closed_defaults(tmp_path: Path, monkeypatch) -> None:
    """A typo like 'sh' instead of 'sha' fails at config load, not at runtime."""
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {
            "__extra_keys_allowed": False,
            "mode": "off",
            "forge_pr": {"sha": None, "number": None},
        },
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {"__defaults": "component/defaults.yaml", "forge_pr": {"sh": "abc"}},
    )

    with pytest.raises(ValueError, match="'forge_pr.sh' is not defined by the defaults"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_config_chunk_rejects_unknown_top_level_keys_in_closed_defaults(
    tmp_path: Path, monkeypatch
) -> None:
    """With the marker at the top level, the root is closed too."""
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {"__extra_keys_allowed": False, "mode": "off"},
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {"__defaults": "component/defaults.yaml", "sourc": "quay"},  # not declared
    )

    with pytest.raises(ValueError, match="'sourc' is not defined by the defaults"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_config_chunk_closed_defaults_accept_declared_keys_and_null_placeholders(
    tmp_path: Path, monkeypatch
) -> None:
    """Declared keys override; null placeholders accept any type, including mappings."""
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {
            "__extra_keys_allowed": False,
            "source": None,
            "sources": None,
            "forge_pr": {"sha": None, "number": None},
        },
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {
            "__defaults": "component/defaults.yaml",
            "source": "quay",
            "sources": {"quay": {"receiver": {"class": "proj.R"}}},  # free-form under null
            "forge_pr": {"sha": "abc"},  # declared key: allowed
        },
    )

    core_config.init(orchestration_dir, apply_cluster_config=False)

    consolidated = yaml.safe_load((env.ARTIFACT_DIR / "config.yaml").read_text())
    assert consolidated["nightly"] == {
        "source": "quay",
        "sources": {"quay": {"receiver": {"class": "proj.R"}}},
        # the structural marker never reaches the consolidated config
        "forge_pr": {"sha": "abc", "number": None},
    }


def test_config_chunk_cannot_replace_a_closed_mapping_with_a_scalar(
    tmp_path: Path, monkeypatch
) -> None:
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {"__extra_keys_allowed": False, "forge_pr": {"sha": None}},
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {"__defaults": "component/defaults.yaml", "forge_pr": None},
    )

    with pytest.raises(ValueError, match="'forge_pr' is a closed mapping"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_config_chunk_cannot_override_a_closed_scalar_with_a_mapping(
    tmp_path: Path, monkeypatch
) -> None:
    """null placeholders accept mappings; non-null scalars do not."""
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {
            "__extra_keys_allowed": False,
            "forge_pr": {"sha": None, "sha_env_var": "PULL_PULL_SHA"},
        },
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {"__defaults": "component/defaults.yaml", "forge_pr": {"sha_env_var": {"value": "abc"}}},
    )

    with pytest.raises(ValueError, match="'forge_pr.sha_env_var' is a str in the defaults"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_config_chunk_cannot_declare_the_extra_keys_marker(tmp_path: Path, monkeypatch) -> None:
    """The marker is the defaults owner's contract, not a chunk-side knob."""
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {"mode": "off"},
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {"__defaults": "component/defaults.yaml", "__extra_keys_allowed": False},
    )

    with pytest.raises(ValueError, match="belongs in the defaults file"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_closed_defaults_mapping_can_be_reopened(tmp_path: Path, monkeypatch) -> None:
    """A nested `__extra_keys_allowed: true` opts a subtree back out of closure."""
    forge_home = tmp_path / "forge"
    _write_yaml(
        forge_home / "component" / "defaults.yaml",
        {
            "__extra_keys_allowed": False,
            "sources": {
                "__extra_keys_allowed": True,
                "quay": {"tag": "nightly"},
            },
        },
    )
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(
        orchestration_dir / "config.d" / "nightly.yaml",
        {
            "__defaults": "component/defaults.yaml",
            "sources": {"ghcr": {"repo": "org/image"}},  # new source bundle: allowed
        },
    )

    core_config.init(orchestration_dir, apply_cluster_config=False)

    consolidated = yaml.safe_load((env.ARTIFACT_DIR / "config.yaml").read_text())
    assert consolidated["nightly"]["sources"] == {
        "quay": {"tag": "nightly"},
        "ghcr": {"repo": "org/image"},
    }


def _init_with_presets(tmp_path: Path, config: dict, presets: dict):
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(orchestration_dir / "config.yaml", config)
    _write_yaml(orchestration_dir / "presets.d" / "presets.yaml", {"__multiple": True, **presets})

    core_config.init(orchestration_dir, apply_cluster_config=False)


def _setup_component_presets(
    tmp_path: Path,
    monkeypatch,
    *,
    chunk_name: str,
    chunk: dict,
    component_presets: dict | None = None,
    project_presets: dict | None = None,
) -> Path:
    """Lay out a project pulling a component's defaults, with optional presets.

    The component ships `defaults.yaml` (a single `enabled: false` key) and may
    ship `presets.yaml` next to it; the project chunk is merged on the defaults.
    Returns the orchestration dir, for the caller to init.
    """
    forge_home = tmp_path / "forge"
    _write_yaml(forge_home / "component" / "defaults.yaml", {"enabled": False})
    if component_presets is not None:
        _write_yaml(forge_home / "component" / "presets.yaml", component_presets)
    monkeypatch.setattr(env, "FORGE_HOME", forge_home)

    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(orchestration_dir / "config.yaml", {})
    _write_yaml(orchestration_dir / "config.d" / f"{chunk_name}.yaml", chunk)
    if project_presets is not None:
        _write_yaml(
            orchestration_dir / "presets.d" / "presets.yaml",
            {"__multiple": True, **project_presets},
        )

    return orchestration_dir


def _init_with_component_presets(
    tmp_path: Path,
    monkeypatch,
    *,
    chunk_name: str,
    chunk: dict,
    component_presets: dict | None = None,
    project_presets: dict | None = None,
):
    orchestration_dir = _setup_component_presets(
        tmp_path,
        monkeypatch,
        chunk_name=chunk_name,
        chunk=chunk,
        component_presets=component_presets,
        project_presets=project_presets,
    )
    core_config.init(orchestration_dir, apply_cluster_config=False)


def test_resolve_preset_returns_flat_overrides(tmp_path: Path) -> None:
    _init_with_presets(
        tmp_path,
        config={"platform": {"praxis": {"auth_cache_ttl": None}}},
        presets={"auth_caching": {"platform.praxis.auth_cache_ttl": 3600}},
    )

    assert core_config.project.resolve_preset("auth_caching") == {
        "platform.praxis.auth_cache_ttl": 3600
    }


def test_resolve_preset_unknown_name_raises(tmp_path: Path) -> None:
    _init_with_presets(tmp_path, config={"platform": {}}, presets={})

    with pytest.raises(CIError, match="unknown_preset") as exc_info:
        core_config.project.resolve_preset("unknown_preset")

    # A missing preset is a configuration error, not an internal one
    assert exc_info.value.category is ExitCategory.CONFIG_ERROR


def test_resolve_preset_follows_extends_chain(tmp_path: Path) -> None:
    _init_with_presets(
        tmp_path,
        config={"platform": {"praxis": {"auth_cache_ttl": None, "auth_timeout": "5s"}}},
        presets={
            "base": {"platform.praxis.auth_cache_ttl": 3600},
            "child": {
                "extends": ["base"],
                "platform.praxis.auth_cache_ttl": 60,
                "platform.praxis.auth_timeout": "10s",
            },
            "grandchild": {"extends": ["child"], "platform.praxis.identity_metrics": False},
        },
    )

    assert core_config.project.resolve_preset("child") == {
        "platform.praxis.auth_cache_ttl": 60,  # own key overrides the extended one
        "platform.praxis.auth_timeout": "10s",
    }
    assert core_config.project.resolve_preset("grandchild") == {
        "platform.praxis.auth_cache_ttl": 60,
        "platform.praxis.auth_timeout": "10s",
        "platform.praxis.identity_metrics": False,
    }


def test_resolve_preset_matches_apply_preset_values(tmp_path: Path) -> None:
    """resolve_preset + set_config must yield the same values as apply_preset."""
    _init_with_presets(
        tmp_path,
        config={
            "platform": {"praxis": {"auth_cache_ttl": None, "auth_timeout": "5s"}},
            "test": {"sweep": "smoke"},
        },
        presets={
            "base": {"platform.praxis.auth_cache_ttl": 3600, "test.sweep": "large"},
            "child": {"extends": ["base"], "platform.praxis.auth_timeout": "10s"},
        },
    )

    applied = {}
    core_config.project.apply_preset("child")
    for key in core_config.project.resolve_preset("child"):
        applied[key] = core_config.project.get_config(key, print=False)

    assert applied == core_config.project.resolve_preset("child")
    assert applied == {
        "platform.praxis.auth_cache_ttl": 3600,
        "platform.praxis.auth_timeout": "10s",
        "test.sweep": "large",
    }


def test_defaults_chunk_loads_component_presets(tmp_path: Path, monkeypatch) -> None:
    """Presets shipped next to a component's defaults file land in the project registry."""
    _init_with_component_presets(
        tmp_path,
        monkeypatch,
        chunk_name="tracing",
        chunk={"__defaults": "component/defaults.yaml"},
        component_presets={"__multiple": True, "tracing-on": {"tracing.enabled": True}},
    )

    assert core_config.project.resolve_preset("tracing-on") == {"tracing.enabled": True}

    core_config.project.apply_preset("tracing-on")
    assert core_config.project.get_config("tracing.enabled", print=False) is True


def test_preset_can_select_the_job_pipeline(tmp_path: Path) -> None:
    """ci_job.pipeline is a core field: a preset can set it, and the FournosJob
    resolver turns it into spec.pipeline before the pipeline is launched."""
    _init_with_presets(
        tmp_path,
        config={},
        presets={"nightly-status": {"ci_job.pipeline": "nightly"}},
    )

    core_config.project.apply_preset("nightly-status")

    assert core_config.project.get_config("ci_job.pipeline", print=False) == "nightly"


def test_project_presets_override_component_presets(tmp_path: Path, monkeypatch) -> None:
    """The project's own presets.d/ wins when both define the same name."""
    _init_with_component_presets(
        tmp_path,
        monkeypatch,
        chunk_name="tracing",
        chunk={"__defaults": "component/defaults.yaml"},
        component_presets={"__multiple": True, "tracing-on": {"tracing.enabled": True}},
        project_presets={"tracing-on": {"tracing.enabled": False}},
    )

    assert core_config.project.resolve_preset("tracing-on") == {"tracing.enabled": False}


def test_include_presets_false_skips_component_presets(tmp_path: Path, monkeypatch) -> None:
    """A chunk can decline the presets of the component its defaults come from."""
    _init_with_component_presets(
        tmp_path,
        monkeypatch,
        chunk_name="tracing",
        chunk={"__defaults": "component/defaults.yaml", "__include_presets": False},
        component_presets={"__multiple": True, "tracing-on": {"tracing.enabled": True}},
    )

    with pytest.raises(CIError, match="No preset found"):
        core_config.project.resolve_preset("tracing-on")


def test_include_presets_is_only_valid_with_defaults(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(env, "FORGE_HOME", tmp_path)
    orchestration_dir = tmp_path / "orchestration"
    _write_yaml(orchestration_dir / "config.yaml", {})
    _write_yaml(orchestration_dir / "config.d" / "tracing.yaml", {"__include_presets": False})

    with pytest.raises(ValueError, match="only valid in a chunk with '__defaults'"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_include_presets_must_be_a_boolean(tmp_path: Path, monkeypatch) -> None:
    orchestration_dir = _setup_component_presets(
        tmp_path,
        monkeypatch,
        chunk_name="tracing",
        chunk={"__defaults": "component/defaults.yaml", "__include_presets": "nope"},
    )

    with pytest.raises(ValueError, match="must be a boolean"):
        core_config.init(orchestration_dir, apply_cluster_config=False)


def test_component_presets_file_must_declare_multiple(tmp_path: Path, monkeypatch) -> None:
    """Without `__multiple: true`, the fixed file name would become the preset name."""
    orchestration_dir = _setup_component_presets(
        tmp_path,
        monkeypatch,
        chunk_name="tracing",
        chunk={"__defaults": "component/defaults.yaml"},
        component_presets={"tracing-on": {"tracing.enabled": True}},
    )

    with pytest.raises(ValueError, match="__multiple"):
        core_config.init(orchestration_dir, apply_cluster_config=False)
