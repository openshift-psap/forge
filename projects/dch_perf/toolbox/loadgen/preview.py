"""Preview the checked-in matrix on hosted runners without the external DCH harness."""

import argparse
import json

import yaml

from .config import ORCH


def preview(preset: str) -> dict:
    defaults = yaml.safe_load((ORCH / "config.d/workloads.yaml").read_text())["dch_perf"]["matrix"]
    presets = yaml.safe_load((ORCH / "presets.d/presets.yaml").read_text())
    override = presets[preset]["dch_perf"]["matrix"]
    spec = defaults | override
    schedule = defaults["schedule"] | override.get("schedule", {})
    spec["schedule"] = schedule
    cells, rungs, repeats = spec["cells"], spec["rungs"], spec["repeats"]
    arms = ["direct" if arm["path"] == "direct" else f"dch/{arm['sizing']}" for arm in spec["arms"]]
    if any(arm["path"] not in ("direct", "dch") for arm in spec["arms"]):
        raise ValueError("Unknown matrix arm")
    for dimension in (cells, arms, rungs):
        if (
            not isinstance(dimension, list)
            or not dimension
            or len(set(dimension)) != len(dimension)
        ):
            raise ValueError("Matrix dimensions must be non-empty lists with unique values")
    if rungs != sorted(rungs) or any(type(n) is not int or n < 1 for n in [*rungs, repeats]):
        raise ValueError("Expected increasing positive rungs and positive repeats")
    runs = len(cells) * len(arms) * len(rungs) * repeats
    seconds = (
        sum(schedule[k] for k in ("settle_s", "window_s", "drain_s")) + spec["overhead_per_run_s"]
    )
    return {
        "spec": spec,
        "expansion": {
            "cells": cells,
            "arms": arms,
            "rungs": rungs,
            "repeats": repeats,
            "runs": runs,
            "estimated_hours": round(runs * seconds / 3600, 2),
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preset")
    print(json.dumps(preview(parser.parse_args().preset), indent=2))
