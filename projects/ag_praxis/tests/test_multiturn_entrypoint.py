"""Exercise Forge config overrides and the real prepare command through its task runner."""

import os
import subprocess
import sys
from pathlib import Path

import yaml


def test_prepare_reuse_stops_on_failed_service_lookup(tmp_path):
    oc = tmp_path / "oc"
    oc.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\nexit 1\n')
    oc.chmod(0o700)
    meta = tmp_path / "run/000__ci_metadata"
    meta.mkdir(parents=True)
    (meta / "variable_overrides.yaml").write_text(
        "multiturn.stack.praxis_node: worker-a\nmultiturn.stack.simulator_node: worker-b\n"
        "multiturn.stack.praxis_image: example.org/praxis:test\n"
    )
    calls = tmp_path / "calls"
    result = subprocess.run(
        [sys.executable, "-m", "projects.ag_praxis.orchestration.standalone_cli", "prepare"],
        cwd=Path(__file__).resolve().parents[3],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tmp_path}:{os.defpath}",
            "CALLS": str(calls),
            "ARTIFACT_DIR": str(meta.parent),
        },
        capture_output=True,
        text=True,
    )
    assert calls.read_text().splitlines() == ["get service postgres -n praxis-multi-turn -o json"]
    assert result.returncode != 0
    assert yaml.safe_load((meta / "exit_status.yaml").read_text())["records"][0]["return_code"] != 0


def test_render_uses_registry_port_literal_tag_and_selected_templates(tmp_path):
    import shutil

    root = Path(__file__).resolve().parents[3]
    directory = tmp_path / "site"
    shutil.copytree(root / "projects/ag_praxis/toolbox/multiturn_stack/templates", directory)
    template = directory / "simulator.yaml.j2"
    template.write_text(template.read_text().replace("--max-num-seqs=2048", "--max-num-seqs=1024"))
    meta = tmp_path / "artifacts/000__ci_metadata"
    meta.mkdir(parents=True)
    (meta / "variable_overrides.yaml").write_text(
        "multiturn.namespace: custom-praxis\n"
        "multiturn.connection.ca_configmap: custom-service-ca\n"
        "multiturn.stack.praxis_node: a\nmultiturn.stack.simulator_node: b\n"
        "multiturn.stack.praxis_image: registry.example:5000/team/ai:old@sha256:" + "a" * 64 + "\n"
    )
    cmd = [
        sys.executable,
        "-m",
        "projects.ag_praxis.orchestration.standalone_cli",
        "render",
        "--templates-dir",
        str(directory),
    ]

    def render(*flags):
        return subprocess.run(
            cmd + list(flags),
            cwd=root,
            env={"HOME": str(tmp_path), "PATH": str(tmp_path), "ARTIFACT_DIR": str(meta.parent)},
            capture_output=True,
            text=True,
        )

    for flags, expected in [
        (["--praxis-version", "0.13.0-test"], "registry.example:5000/team/ai:0.13.0-test"),
        (
            ["--praxis-image", "example.org/other@sha256:" + "b" * 64],
            "example.org/other@sha256:" + "b" * 64,
        ),
    ]:
        output = render(*flags)
        output.check_returncode()
        objects = list(yaml.safe_load_all(output.stdout))
        assert objects[0]["kind"] == "Namespace"
        assert objects[0]["metadata"]["name"] == "custom-praxis"
        assert {obj["metadata"]["namespace"] for obj in objects[1:]} == {"custom-praxis"}
        containers = {
            obj["metadata"]["name"]: obj["spec"]["template"]["spec"]["containers"][0]
            for obj in objects
            if obj["kind"] == "Deployment"
        }
        resources = {(obj["kind"], obj["metadata"]["name"]): obj for obj in objects}
        ca_name = "custom-service-ca"
        assert ("ConfigMap", ca_name) in resources
        for pod, volume_name, ca_path in (
            (resources["Pod", "postgres"], "service-ca", "service-ca.crt"),
            (resources["Deployment", "praxis"]["spec"]["template"], "ca", "ca.crt"),
        ):
            volume = next(v for v in pod["spec"]["volumes"] if v["name"] == volume_name)
            assert volume["configMap"] == {
                "name": ca_name,
                "items": [{"key": "service-ca.crt", "path": ca_path}],
            }
        assert containers["praxis"]["image"] == expected
        assert "--max-num-seqs=1024" in containers["sim-llm"]["args"]
        assert all(obj["kind"] != "Secret" for obj in objects)
    assert render("--praxis-version", "v1", "--praxis-image", "r/a:v2").returncode != 0
    assert render("--praxis-version", "not a tag").returncode != 0
    template.write_text(
        template.read_text().replace("namespace: {{ namespace | tojson }}", "namespace: other")
    )
    assert render("--praxis-version", "v1").returncode != 0
