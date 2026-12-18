"""Tests for the matrix library: cross-product dimensions and preset scenarios."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import projects.core.library.config as core_config
import projects.core.library.env as core_env
from projects.core.ci_entrypoint.prepare_ci import CI_METADATA_DIRNAME
from projects.core.library.matrix import MatrixCombination, activate_combination, compute_matrix

PRESETS = {
    "auth_caching": {
        "platform.praxis.auth_cache_ttl": 3600,
        "platform.praxis.auth_evaluator_cache_size": 3,
    },
    "no_identity_metrics": {
        "platform.praxis.identity_metrics": False,
        "platform.praxis.auth_cache_ttl": 60,
    },
    "parent": {"extends": ["auth_caching"], "platform.praxis.auth_timeout": "10s"},
}

KNOWN_KEYS = {
    "platform.praxis.auth_cache_ttl",
    "platform.praxis.auth_evaluator_cache_size",
    "platform.praxis.identity_metrics",
    "platform.praxis.auth_timeout",
    "test.payload",
}


class _FakeProject:
    """Minimal config.project stand-in covering the surface matrix.py uses."""

    def __init__(self, presets=None, values=None):
        self.presets = presets if presets is not None else PRESETS
        self.values = values if values is not None else dict.fromkeys(KNOWN_KEYS)

    def resolve_preset(self, name):
        preset = self.presets.get(name)
        if preset is None:
            raise ValueError(f"No preset found with name '{name}'")

        resolved = {}
        for extend_name in preset.get("extends") or []:
            resolved.update(self.resolve_preset(extend_name))

        resolved.update({k: v for k, v in preset.items() if k != "extends"})
        return resolved

    def has_config(self, key):
        return key in self.values

    def get_config(self, key, print=True):
        if key not in self.values:
            raise KeyError(key)
        return self.values[key]

    def set_config(self, key, value, print=True):
        if key not in self.values:
            raise KeyError(key)
        self.values[key] = value


@pytest.fixture()
def fake_project(monkeypatch):
    project = _FakeProject()
    monkeypatch.setattr(core_config, "project", project)
    return project


def test_preset_scenario_single(fake_project):
    combos = compute_matrix(
        {
            "dimensions": {"presets": ["auth_caching"]},
            "labels": {"presets": "scenario"},
        }
    )

    assert len(combos) == 1
    assert combos[0].overrides == PRESETS["auth_caching"]
    assert combos[0].labels == {"scenario": "auth_caching"}
    assert combos[0].artifact_dirname == "auth_caching"
    assert combos[0].presets == ("auth_caching",)


def test_preset_scenario_empty_list_is_baseline(fake_project):
    combos = compute_matrix({"dimensions": {"presets": [[]]}, "labels": {"presets": "scenario"}})

    assert len(combos) == 1
    assert combos[0].overrides == {}
    assert combos[0].labels == {"scenario": "default"}
    assert combos[0].artifact_dirname == "default"
    assert combos[0].presets == ()


def test_preset_scenario_list_merges_in_order_later_wins(fake_project):
    combos = compute_matrix(
        {
            "dimensions": {"presets": [["auth_caching", "no_identity_metrics"]]},
            "labels": {"presets": "scenario"},
        }
    )

    assert len(combos) == 1
    assert combos[0].overrides == {
        "platform.praxis.auth_cache_ttl": 60,  # no_identity_metrics runs last, wins
        "platform.praxis.auth_evaluator_cache_size": 3,
        "platform.praxis.identity_metrics": False,
    }
    assert combos[0].labels == {"scenario": "auth_caching+no_identity_metrics"}
    assert combos[0].artifact_dirname == "auth_caching+no_identity_metrics"
    assert combos[0].presets == ("auth_caching", "no_identity_metrics")


def test_preset_scenario_resolves_extends(fake_project):
    combos = compute_matrix({"dimensions": {"presets": ["parent"]}, "labels": {}})

    assert combos[0].overrides == {
        "platform.praxis.auth_cache_ttl": 3600,
        "platform.praxis.auth_evaluator_cache_size": 3,
        "platform.praxis.auth_timeout": "10s",
    }


def test_preset_dimension_cross_products_with_plain_dimension(fake_project):
    combos = compute_matrix(
        {
            "dimensions": {
                "test.payload": ["XS", "L"],
                "presets": [[], ["auth_caching"]],
            },
            "labels": {"presets": "scenario"},
        }
    )

    assert len(combos) == 4
    by_labels = {tuple(sorted(c.labels.items())): c for c in combos}

    xs = by_labels[("payload", "XS"), ("scenario", "default")]
    assert xs.overrides == {"test.payload": "XS"}
    assert xs.artifact_dirname == "XS_default"

    l_cached = by_labels[("payload", "L"), ("scenario", "auth_caching")]
    assert l_cached.overrides == {
        "test.payload": "L",
        **PRESETS["auth_caching"],
    }
    assert l_cached.artifact_dirname == "L_auth_caching"


def test_preset_dimension_never_leaks_reserved_key(fake_project):
    """The literal path 'presets' must not appear in overrides (registry hazard)."""
    combos = compute_matrix({"dimensions": {"presets": ["auth_caching"]}, "labels": {}})

    assert "presets" not in combos[0].overrides


def test_preset_scenario_unlabeled_defaults_to_presets_label_key(fake_project):
    combos = compute_matrix({"dimensions": {"presets": ["auth_caching"]}, "labels": {}})

    assert combos[0].labels == {"presets": "auth_caching"}


def test_unknown_preset_raises(fake_project):
    fake_project.presets = {}

    with pytest.raises(ValueError, match="unknown_preset"):
        compute_matrix({"dimensions": {"presets": ["unknown_preset"]}, "labels": {}})


def test_non_string_preset_element_raises(fake_project):
    with pytest.raises(ValueError, match="preset name"):
        compute_matrix({"dimensions": {"presets": [["auth_caching", 42]]}, "labels": {}})

    with pytest.raises(ValueError, match="preset name"):
        compute_matrix({"dimensions": {"presets": [None]}, "labels": {}})


def test_preset_key_missing_from_config_raises(fake_project):
    fake_project.values = {"test.payload": None}  # none of the preset keys exist

    with pytest.raises(ValueError, match="auth_cache_ttl"):
        compute_matrix({"dimensions": {"presets": ["auth_caching"]}, "labels": {}})


def test_no_presets_dimension_does_not_touch_config(monkeypatch):
    """compute_matrix without a presets dimension must not need config.project."""
    monkeypatch.setattr(core_config, "project", None)

    combos = compute_matrix({"dimensions": {"test.payload": ["XS", "L"]}, "labels": {}})

    assert [c.overrides for c in combos] == [
        {"test.payload": "XS"},
        {"test.payload": "L"},
    ]


def test_activate_combination_round_trips_preset_overrides(fake_project):
    fake_project.values = {
        "platform.praxis.auth_cache_ttl": None,
        "platform.praxis.auth_evaluator_cache_size": None,
    }
    combination = MatrixCombination(
        overrides=dict(PRESETS["auth_caching"]),
        labels={},
        artifact_dirname="auth_caching",
    )

    with activate_combination(combination):
        assert fake_project.values["platform.praxis.auth_cache_ttl"] == 3600
        assert fake_project.values["platform.praxis.auth_evaluator_cache_size"] == 3

    assert fake_project.values["platform.praxis.auth_cache_ttl"] is None
    assert fake_project.values["platform.praxis.auth_evaluator_cache_size"] is None


def test_activate_combination_records_applied_presets(fake_project, monkeypatch, tmp_path):
    """Presets from the matrix 'presets' dimension are saved to presets_applied.txt."""
    monkeypatch.setattr(core_env, "_tls_artifact_dir", SimpleNamespace(val=tmp_path))

    combos = compute_matrix({"dimensions": {"presets": ["auth_caching"]}, "labels": {}})

    recorded = tmp_path / CI_METADATA_DIRNAME / "presets_applied.txt"
    assert not recorded.exists()

    with activate_combination(combos[0]):
        assert recorded.exists()

    content = recorded.read_text()
    assert "preset[auth_caching] platform.praxis.auth_cache_ttl --> 3600" in content
    assert "preset[auth_caching] platform.praxis.auth_evaluator_cache_size --> 3" in content


def test_activate_combination_without_presets_writes_nothing(fake_project, monkeypatch, tmp_path):
    monkeypatch.setattr(core_env, "_tls_artifact_dir", SimpleNamespace(val=tmp_path))

    combination = MatrixCombination(
        overrides={"test.payload": "XS"},
        labels={},
        artifact_dirname="XS",
    )

    with activate_combination(combination):
        pass

    assert not (tmp_path / CI_METADATA_DIRNAME / "presets_applied.txt").exists()


def test_plain_dimensions_still_work_without_config(monkeypatch):
    monkeypatch.setattr(
        core_config,
        "project",
        SimpleNamespace(get_config=lambda key, print=True: "old", set_config=lambda *a: None),
    )

    combos = compute_matrix({"dimensions": {"test.payload": "XS"}, "labels": {}})

    assert len(combos) == 1
    assert combos[0].overrides == {"test.payload": "XS"}
