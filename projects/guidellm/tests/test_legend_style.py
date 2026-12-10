"""Tests for shared legend ordering and config colors."""

from __future__ import annotations

from projects.guidellm.postprocess.guidellm.plotting.legend_style import (
    SET1_COLORS,
    config_color_map,
    natural_sort_key,
    sorted_config_names,
)


def test_natural_sort_key_orders_unit_suffixes_numerically() -> None:
    # lexicographic order would be "10s", "15s", "1s", "5s"
    assert sorted(["15s", "1s", "10s", "5s"], key=natural_sort_key) == [
        "1s",
        "5s",
        "10s",
        "15s",
    ]


def test_natural_sort_key_orders_plain_numbers() -> None:
    assert sorted(["10", "1", "5"], key=natural_sort_key) == ["1", "5", "10"]


def test_natural_sort_key_orders_key_value_names() -> None:
    assert sorted(
        ["auth_timeout=15s", "auth_timeout=1s", "auth_timeout=10s"], key=natural_sort_key
    ) == [
        "auth_timeout=1s",
        "auth_timeout=10s",
        "auth_timeout=15s",
    ]


def test_natural_sort_key_falls_back_to_string_order() -> None:
    assert sorted(["svc", "maas/praxis", "gw"], key=natural_sort_key) == [
        "gw",
        "maas/praxis",
        "svc",
    ]


def test_natural_sort_key_milliseconds_before_seconds() -> None:
    assert sorted(["5s", "5ms"], key=natural_sort_key) == ["5ms", "5s"]


def test_sorted_config_names_deduplicates() -> None:
    assert sorted_config_names(["1s", "5s", "1s"]) == ["1s", "5s"]


def test_config_color_map_stable_and_set1() -> None:
    colors = config_color_map(["15s", "1s", "5s", "10s"])

    # assignment follows natural-sorted name order
    assert colors["1s"] == SET1_COLORS[0]
    assert colors["5s"] == SET1_COLORS[1]
    assert colors["10s"] == SET1_COLORS[2]
    assert colors["15s"] == SET1_COLORS[3]


def test_config_color_map_cycles_past_palette() -> None:
    names = [str(i) for i in range(len(SET1_COLORS) + 3)]
    colors = config_color_map(names)

    assert colors[str(len(SET1_COLORS))] == SET1_COLORS[0]
    assert len(set(colors.values())) == len(SET1_COLORS)
