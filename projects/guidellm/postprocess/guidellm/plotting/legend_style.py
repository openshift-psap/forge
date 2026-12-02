"""Shared legend ordering and configuration colors across GuideLLM plots.

Every report must render the same test configuration in the same color, with
legend entries in natural (numeric-aware) order — "1s", "5s", "10s", "15s"
instead of the lexicographic "10s", "15s", "1s", "5s" — so plots can be
compared side by side.
"""

from __future__ import annotations

import re

# Same palette as plotly's qualitative.Set1 (what the performance-analysis
# line plots already use). Hardcoded so this module stays importable without
# plotly installed.
SET1_COLORS = [
    "#E41A1C",
    "#377EB8",
    "#4DAF4A",
    "#984EA3",
    "#FF7F00",
    "#FFFF33",
    "#A65628",
    "#F781BF",
    "#999999",
]

_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")


def natural_sort_key(name: str) -> tuple:
    """Sort key that orders numbers embedded in a name numerically.

    "1s" < "5s" < "10s" < "15s" — a plain string sort would give
    "10s", "15s", "1s", "5s". Names without numbers keep string order.
    """
    key: list[tuple[int, float, str]] = []
    for part in _NUMBER_RE.split(str(name)):
        if not part:
            continue
        if part[0].isdigit():
            key.append((0, float(part), ""))
        else:
            key.append((1, 0.0, part))
    return tuple(key)


def sorted_config_names(names: list[str]) -> list[str]:
    """Deduplicate and sort configuration/legend names in natural order."""
    return sorted(set(names), key=natural_sort_key)


def config_color_map(names: list[str]) -> dict[str, str]:
    """Map each configuration name to a stable color (Set1 palette, cycled).

    Colors are assigned by natural-sorted name order, so every plot using this
    map shows the same configuration in the same color.
    """
    return {
        name: SET1_COLORS[i % len(SET1_COLORS)] for i, name in enumerate(sorted_config_names(names))
    }
