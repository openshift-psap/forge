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
        "multiturn.stack.praxis.image: example.org/praxis:test\nmultiturn.lifecycle: reuse\n"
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


def test_render_uses_registry_port_literal_tag_and_packaged_templates(tmp_path):
    root = Path(__file__).resolve().parents[3]
    meta = tmp_path / "artifacts/000__ci_metadata"
    meta.mkdir(parents=True)
    (meta / "variable_overrides.yaml").write_text(
        "multiturn.namespace: custom-praxis\n"
        "multiturn.connection.ca_configmap: custom-service-ca\n"
        "multiturn.stack.postgres.storage.class: local-pg\n"
        "multiturn.stack.postgres.storage.size: 24Gi\n"
        "multiturn.stack.results.storage.class: local-results\n"
        "multiturn.stack.results.storage.size: 32Gi\n"
        "platform.sim.name: alt-sim\n"
        "platform.sim.image: example.org/simulator:shared\n"
        "platform.sim.inter_token_latency: 15ms\n"
        "multiturn.stack.praxis.image: registry.example:5000/team/ai:old@sha256:" + "a" * 64 + "\n"
    )
    cmd = [
        sys.executable,
        "-m",
        "projects.ag_praxis.orchestration.standalone_cli",
        "render",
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
        for name, storage_class, size in (
            ("postgres-data", "local-pg", "24Gi"),
            ("benchmark-results", "local-results", "32Gi"),
        ):
            spec = resources["PersistentVolumeClaim", name]["spec"]
            assert spec["storageClassName"] == storage_class
            assert spec["resources"]["requests"]["storage"] == size
        pg_spec = resources["Deployment", "postgres"]["spec"]["template"]["spec"]
        defaults = yaml.safe_load(
            (root / "projects/ag_praxis/orchestration/config.d/multiturn.yaml").read_text()
        )
        assert pg_spec["containers"][0]["image"] == defaults["stack"]["postgres"]["image"]
        assert pg_spec["initContainers"][0]["image"] == pg_spec["containers"][0]["image"]
        ca_name = "custom-service-ca"
        assert ("ConfigMap", ca_name) in resources
        for pod, volume_name, ca_path in (
            (
                resources["Deployment", "postgres"]["spec"]["template"],
                "service-ca",
                "service-ca.crt",
            ),
            (resources["Deployment", "praxis"]["spec"]["template"], "ca", "ca.crt"),
        ):
            volume = next(v for v in pod["spec"]["volumes"] if v["name"] == volume_name)
            assert volume["configMap"] == {
                "name": ca_name,
                "items": [{"key": "service-ca.crt", "path": ca_path}],
            }
        gateway = resources["ConfigMap", "praxis-file-config"]["data"]["praxis.yaml"]
        assert 'endpoints: ["alt-sim.custom-praxis.svc:8000"]' in gateway
        assert 'trusted_private_endpoints: ["alt-sim.custom-praxis.svc"]' in gateway
        assert resources["Service", "alt-sim"]["spec"]["selector"] == {"app": "alt-sim"}
        assert containers["praxis"]["image"] == expected
        assert containers["alt-sim"]["image"] == "example.org/simulator:shared"
        assert "--inter-token-latency=15ms" in containers["alt-sim"]["args"]
        assert "--time-to-first-token=800ms" in containers["alt-sim"]["args"]
        assert "--max-num-seqs=2048" in containers["alt-sim"]["args"]
        for obj in objects:
            assert obj["kind"] != "Secret"
            if obj["kind"] in ("Pod", "Deployment"):
                pod = obj if obj["kind"] == "Pod" else obj["spec"]["template"]
                assert {"nodeSelector", "nodeName", "imagePullSecrets"}.isdisjoint(pod["spec"])
    assert render("--praxis-version", "v1", "--praxis-image", "r/a:v2").returncode != 0
    assert render("--praxis-version", "not a tag").returncode != 0
    removed = render("--templates-dir", str(tmp_path))
    assert removed.returncode == 2 and "--templates-dir" in removed.stderr
    (meta / "variable_overrides.yaml").write_text("multiturn.stack.simulator_itl_ms: 15\n")
    stale = render("--praxis-image", "example.org/praxis:test")
    assert (
        stale.returncode != 0
        and "Unknown multiturn.stack settings: simulator_itl_ms" in stale.stderr
    )


def test_standalone_toolbox_commands_are_discoverable():
    root = Path(__file__).resolve().parents[3]
    for command in ("multiturn-stack", "prepare-praxis", "verify-praxis"):
        result = subprocess.run(
            [sys.executable, "bin/run_toolbox", "ag_praxis", command, "--help"],
            cwd=root,
            env={
                "HOME": os.environ["HOME"],
                "PATH": os.defpath,
                "PYTHONPATH": str(root),
                "KUBECONFIG": os.devnull,
            },
            capture_output=True,
            text=True,
            check=True,
        )
        for flag in ("--namespace", "--connection", "--stack"):
            assert flag in result.stdout
