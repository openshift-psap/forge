"""Validate EndpointPickerConfig structure and apply typed recipe overrides."""

from __future__ import annotations

import math
from typing import Any


def _is_number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def configure_epp(
    document: Any,
    *,
    peak_prefill_throughput: int | float | None,
    weights: dict[str, dict[str, int | float]],
) -> dict:
    """Check references before passing the document to the router's plugin registry."""
    if (
        not isinstance(document, dict)
        or document.get("kind") != "EndpointPickerConfig"
        or not isinstance(document.get("apiVersion"), str)
        or not document["apiVersion"]
    ):
        raise ValueError("Scheduler YAML must be an EndpointPickerConfig with an apiVersion")
    plugins = document.get("plugins")
    profiles = document.get("schedulingProfiles")
    if not isinstance(plugins, list) or not isinstance(profiles, list) or not profiles:
        raise ValueError("EndpointPickerConfig requires plugins and schedulingProfiles lists")

    plugin_names = set()
    for plugin in plugins:
        if not isinstance(plugin, dict) or not isinstance(plugin.get("type"), str):
            raise ValueError("Each EPP plugin requires a type")
        name = plugin.get("name", plugin["type"])
        parameters = plugin.get("parameters", {})
        if not isinstance(name, str) or not name or name in plugin_names:
            raise ValueError("EPP plugin names must be unique, non-empty strings")
        if not isinstance(parameters, dict):
            raise ValueError("EPP plugin parameters must be a mapping")
        plugin_names.add(name)
        if "peakPrefillThroughput" in parameters:
            peak = peak_prefill_throughput
            if peak is None:
                peak = parameters["peakPrefillThroughput"]
            if not _is_number(peak) or peak <= 0:
                raise ValueError("A positive runtime.router.peak_prefill_throughput is required")
            parameters["peakPrefillThroughput"] = peak

    profile_plugins = {}
    for profile in profiles:
        if not isinstance(profile, dict) or not isinstance(profile.get("plugins"), list):
            raise ValueError("Each EPP scheduling profile requires a plugins list")
        name = profile.get("name")
        if not isinstance(name, str) or not name or name in profile_plugins:
            raise ValueError("EPP scheduling profile names must be unique, non-empty strings")
        refs = {}
        for entry in profile["plugins"]:
            ref = entry.get("pluginRef") if isinstance(entry, dict) else None
            if not isinstance(ref, str) or ref not in plugin_names or ref in refs:
                raise ValueError("Each scheduling profile must reference declared EPP plugins once")
            refs[ref] = entry
        profile_plugins[name] = refs

    for profile, overrides in weights.items():
        refs = profile_plugins.get(profile)
        if refs is None or not isinstance(overrides, dict):
            raise ValueError(
                "EPP weights must reference a scheduling profile in the selected recipe"
            )
        for ref, weight in overrides.items():
            # A declared weight identifies a scorer. Filters and pickers do not take weights.
            if ref not in refs or "weight" not in refs[ref]:
                raise ValueError(
                    "EPP weights must reference a weighted scorer in the selected recipe"
                )
            if not _is_number(weight) or weight < 0:
                raise ValueError("EPP scorer weights must be finite, non-negative numbers")
            refs[ref]["weight"] = weight

    return document
