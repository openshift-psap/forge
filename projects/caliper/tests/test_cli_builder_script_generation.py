"""Tests for the debug step-script generation of Caliper CLI commands.

The generated ``step_scripts/NNN__STEP.sh.txt`` files promise to reproduce the
step manually, so every formatted command must parse back into the exact argv
that the orchestration passed to subprocess — including arguments containing
quotes, spaces, and JSON.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from projects.caliper.orchestration.cli_builder import (
    _format_command_for_script,
    save_command_script,
)


def _round_trip(command: list[str]) -> list[str]:
    formatted = _format_command_for_script(command)
    single_line = formatted.replace("\\\n", " ")
    return shlex.split(single_line)


def test_command_round_trips_through_shell_parsing():
    command = [
        "caliper",
        "visualize",
        "artifact_tree",
        "--tree-root",
        "artifact_tree",
        "--use-cache",
    ]

    assert _round_trip(command) == command


def test_json_argument_is_escaped():
    plugin_settings = (
        '{"group_keys": ["guidellm_loadshape"], "legend_keys": ["endpoint"], '
        '"test_status_thresholds": {"error_rate_warn": null}}'
    )
    command = [
        "caliper",
        "visualize",
        "artifact_tree",
        "--plugin-settings-json",
        plugin_settings,
    ]

    assert _round_trip(command) == command


def test_argument_with_spaces_and_specials_is_escaped():
    command = [
        "caliper",
        "parse",
        "tree",
        "--status-file",
        "/tmp/artifact dir/001__parse.yaml",
        "--extra",
        "a'b$c`d\"e",
    ]

    assert _round_trip(command) == command


def test_empty_argument_survives():
    command = ["caliper", "parse", "tree", "--note", ""]

    assert _round_trip(command) == command


def test_saved_script_is_executable_and_parses(tmp_path: Path):
    plugin_settings = '{"legend_keys": ["endpoint"]}'
    command = ["caliper", "visualize", "tree", "--plugin-settings-json", plugin_settings]
    script_path = tmp_path / "001__caliper_visualize.sh.txt"

    save_command_script(command, script_path)

    assert script_path.exists()
    text = script_path.read_text()
    # The line continuations must not smuggle a stray backslash into the
    # argument itself when the script is read as a single logical line.
    argv = shlex.split(
        "\n".join(line for line in text.splitlines() if not line.startswith("#")).replace(
            "\\\n", " "
        )
    )
    assert argv == command
