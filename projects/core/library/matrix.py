import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import product
from typing import Any

logger = logging.getLogger(__name__)

_UNSAFE_DIRNAME_RE = re.compile(r"[/='\"]+")

# Reserved dimension key: instead of a config path, each value names a preset
# scenario (a preset name, a list of preset names, or an empty list for the
# baseline). It must never land in a combination's overrides as a literal
# config path: "presets" is a real top-level config key (the loaded presets
# registry), and set_config("presets", ...) would silently replace it.
PRESETS_DIMENSION = "presets"


def _sanitize_dirname(name: str) -> str:
    return _UNSAFE_DIRNAME_RE.sub("", name)


@dataclass(frozen=True)
class MatrixCombination:
    overrides: dict[str, Any] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    artifact_dirname: str = ""


@dataclass(frozen=True)
class _PresetScenario:
    names: tuple[str, ...] = field(default_factory=tuple)
    overrides: dict[str, Any] = field(default_factory=dict)


def _resolve_preset_scenario(value) -> _PresetScenario:
    """Normalize one 'presets' dimension value and resolve it to config overrides.

    A value is a preset name (str), a list of preset names (merged in order,
    later presets overriding earlier ones), or an empty list (the baseline).
    """
    from projects.core.library import config

    if isinstance(value, str):
        names = (value,)
    elif isinstance(value, list) and all(isinstance(name, str) for name in value):
        names = tuple(value)
    else:
        raise ValueError(
            f"Matrix '{PRESETS_DIMENSION}' dimension: values must be a preset name (str) "
            f"or a list of preset names, got {value!r}"
        )

    overrides: dict[str, Any] = {}
    for name in names:
        overrides.update(config.project.resolve_preset(name))

    missing = sorted(key for key in overrides if not config.project.has_config(key))
    if missing:
        raise ValueError(
            f"Matrix '{PRESETS_DIMENSION}' dimension: preset(s) {list(names)} set key(s) "
            f"{missing} which do not exist in the project config"
        )

    return _PresetScenario(names=names, overrides=overrides)


def _scenario_display(scenario: _PresetScenario) -> str:
    return "+".join(scenario.names) if scenario.names else "default"


def compute_matrix(matrix_config: dict) -> list[MatrixCombination]:
    """Compute cross-product of matrix dimensions.

    A level is enabled iff its `dimensions` are non-empty.

    Args:
        matrix_config: Dictionary with optional keys:
            dimensions: mapping of config paths to value lists
                e.g. {"test.payload": ["XS", "default", "L"]}
            labels: mapping of config paths to label names
                e.g. {"test.payload": "payload"}

    The reserved `presets` dimension maps to preset *scenarios* instead of a
    config path. Each value is a preset name (str), a list of preset names
    (one scenario with all of them applied, later ones overriding earlier
    ones), or an empty list (the no-preset baseline). CAUTION: `presets: [a, b]`
    is *two* scenarios (a alone, b alone); a single scenario applying both is
    `presets: [[a, b]]`. Scenario labels and artifact dirnames join the preset
    names with "+" ("default" for the empty list).

    Returns:
        List of MatrixCombination, one per cross-product point.
        Empty dimensions returns a single no-op combination.
    """
    dimensions = matrix_config.get("dimensions", {})
    label_map = matrix_config.get("labels", {})

    if not dimensions:
        return [MatrixCombination()]

    config_paths = list(dimensions.keys())
    value_lists = []
    for path in config_paths:
        values = dimensions[path]
        if not isinstance(values, list):
            values = [values]
        if path == PRESETS_DIMENSION:
            values = [_resolve_preset_scenario(value) for value in values]
        value_lists.append(values)

    # A dimension without an explicit label entry is labeled with the last
    # dot-segment of its config path (e.g. "platform.praxis.extproc_max_requests"
    # -> "extproc_max_requests").
    label_keys = [label_map.get(path, path.rsplit(".", 1)[-1]) for path in config_paths]

    combinations = []
    for values in product(*value_lists):
        overrides: dict[str, Any] = {}
        labels = {}
        dirname_parts = []
        for path, value, label_key in zip(config_paths, values, label_keys, strict=True):
            if isinstance(value, _PresetScenario):
                overrides.update(value.overrides)
                display = _scenario_display(value)
            else:
                overrides[path] = value
                display = str(value)

            labels[label_key] = display
            dirname_parts.append(_sanitize_dirname(display))

        combinations.append(
            MatrixCombination(
                overrides=overrides,
                labels=labels,
                artifact_dirname="_".join(dirname_parts),
            )
        )

    logger.info("Matrix: %d combinations from %d dimensions", len(combinations), len(config_paths))
    return combinations


@contextmanager
def activate_combination(combination: MatrixCombination):
    """Temporarily set config values for a matrix combination."""
    from projects.core.library import config

    if not combination.overrides:
        yield combination
        return

    saved = {}
    for key in combination.overrides:
        saved[key] = config.project.get_config(key, print=False)

    for key, value in combination.overrides.items():
        config.project.set_config(key, value)

    try:
        yield combination
    finally:
        for key, value in saved.items():
            config.project.set_config(key, value)
