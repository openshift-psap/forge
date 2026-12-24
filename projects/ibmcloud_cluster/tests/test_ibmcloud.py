"""Offline wrapper regression tests; no IBM resources or credentials."""

import contextlib
import copy
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from projects.cluster.toolbox.capture_cluster_state import main as capture_cluster_state
from projects.cluster.toolbox.wait_cluster_ready import main as readiness
from projects.core.dsl import script_manager
from projects.core.dsl.runtime import TaskExecutionError
from projects.core.library import ci as ci_lib
from projects.core.library import env
from projects.ibmcloud_cluster.toolbox import common
from projects.ibmcloud_cluster.toolbox.create import main
from projects.ibmcloud_cluster.toolbox.destroy import main as destroy
from projects.ibmcloud_cluster.toolbox.public import (
    CREATE_VAULT_FILES,
    DESTROY_VAULT_FILES,
    ClusterConfig,
    validate_vault_directory,
)


def _ibmcloud_settings() -> dict:
    """The project's `ibmcloud` section: chunk merged on the component defaults."""
    from projects.core.library.config import _apply_chunk_defaults

    chunk_file = Path(__file__).parents[1] / "orchestration/config.d/ibmcloud.yaml"
    merged, _ = _apply_chunk_defaults(chunk_file, yaml.safe_load(chunk_file.read_text()))
    return merged


class WrapperTests(unittest.TestCase):
    def setUp(self):
        # Other suites reset the global DSL registry; keep these tests independent
        # of pytest collection/execution order without reloading production modules.
        manager = script_manager.ScriptManager()
        self.enterContext(patch.object(script_manager, "_script_manager", manager))
        for module in (main, destroy, capture_cluster_state, readiness):
            for function in vars(module).values():
                if getattr(function, "is_dsl_task", False):
                    info = dict(function._task_info)
                    manager.register_task(info, info["id"].rsplit(":", 1)[0])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.public = self.directory / "public"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FJOB_NAME": "ibmcloud-test-abcde",
                    "ARTIFACT_DIR": str(self.public),
                    "ARTIFACT_BASE_DIR": str(self.public),
                    "FORGE_BASE_ARTIFACT_DIR": str(self.public),
                },
            )
        )
        self.enterContext(env.TempArtifactDir(self.public))
        self.state = self.directory / "state"
        self.vault_dir = self.directory / "vault_dir"
        self.vault_dir.mkdir()
        for name in CREATE_VAULT_FILES:
            (self.vault_dir / name).write_text("test-credential")
        (self.vault_dir / "pull-secret").write_text(
            json.dumps({"auths": {"example.com": {"auth": "test-credential"}}})
        )
        (self.vault_dir / "ssh-publickey").write_text("ssh-ed25519 AAAADUMMY test\n")
        self.settings = _ibmcloud_settings()
        self.settings.update(
            base_domain="example.com",
            resource_group="test",
        )
        self.settings["ocp"]["image"] = "quay.io/test/release"
        self.settings["ocp"]["sha"] = "a" * 64
        self.calls = []
        self.capture_node_count = (
            self.settings["control_plane"]["count"] + self.settings["workers"]["count"]
        )
        for target, replacement in (
            ("prepare", self.prepare_release_scripts),
            ("release_environment_defaults", lambda source: {}),
        ):
            mock = patch.object(main.common, target, replacement)
            mock.start()
            self.addCleanup(mock.stop)
        self.enterContext(patch.object(main, "run_step_command", self.run_step_command))
        self.enterContext(patch.object(destroy, "run_step_command", self.run_step_command))
        self.enterContext(patch.object(readiness, "oc", self.run_readiness_oc))
        self.enterContext(patch.object(capture_cluster_state, "_capture", return_value="captured"))
        self.enterContext(
            patch.object(capture_cluster_state, "_capture_shell", return_value="captured")
        )

    def prepare_release_scripts(self, _commit, destination):
        destination.mkdir()
        for step in main.common.STEPS:
            for suffix in main.common.STEP_FILE_SUFFIXES:
                (destination / f"{step}-{suffix}").write_text(f"{step}-{suffix}\n")
        (destination / "lease.sh").write_text("# Mock lease helper\n")

    def run_step_command(self, step, root, runtime, step_environment):
        self.calls.append((step, dict(step_environment)))
        if step == "ibmcloud":
            (root / "shared/install-config.yaml").write_text(
                yaml.safe_dump(
                    {
                        "platform": {"ibmcloud": {}},
                        "controlPlane": {"platform": {"ibmcloud": {}}},
                        "compute": [{"platform": {"ibmcloud": {}}}],
                    }
                )
            )
        if step == "install":
            assets = runtime / "installer"
            assets.mkdir()
            auth = assets / "auth"
            auth.mkdir()
            (auth / "kubeconfig").write_text("private test kubeconfig")
            (assets / "metadata.json").write_text(
                json.dumps(
                    {
                        "clusterName": step_environment["CLUSTER_NAME"],
                        "ibmcloud": {"resourceGroupName": step_environment["RESOURCE_GROUP"]},
                    }
                )
            )
            (assets / "private-state").write_text("test-credential")

    @staticmethod
    def ready_node(name, role, *, ready=True):
        return {
            "metadata": {"name": name, "labels": {f"node-role.kubernetes.io/{role}": ""}},
            "status": {
                "conditions": [
                    {"type": "Ready", "status": "True" if ready else "False", "reason": "Kubelet"}
                ]
            },
        }

    def run_readiness_oc(self, *args, **kwargs):
        self.assertEqual(args[:2], ("get", "nodes"))
        self.assertEqual(
            os.environ["KUBECONFIG"], str(self.state / "install/installer/auth/kubeconfig")
        )
        nodes = [
            self.ready_node(f"node-{index}", "master" if index < 3 else "worker")
            for index in range(self.capture_node_count)
        ]
        return SimpleNamespace(stdout=json.dumps({"items": nodes}))

    def run_action(self, action):
        if action == "destroy":
            return destroy.run(state_dir=str(self.state), vault_dir=str(self.vault_dir))
        settings_file = self.directory / "settings.yaml"
        settings_file.write_text(yaml.safe_dump(self.settings))
        return main.run(
            state_dir=str(self.state),
            vault_dir=str(self.vault_dir),
            settings_file_path=str(settings_file),
            job_name=os.environ["FJOB_NAME"],
        )

    def create_resource_group_artifact(self):
        artifacts = list(self.public.glob("*/artifacts/ibmcloud-resource-group.json"))
        self.assertEqual(len(artifacts), 1)
        return artifacts[0]

    def test_configuration_contract_rejects_invalid_inputs_before_provisioning(self):
        original = copy.deepcopy(self.settings)
        for section, key, value in (
            (None, "region", "invalid region"),
            (None, "zones", ["us-south-1"]),
            (None, "zones", []),
            ("control_plane", "count", 0),
            ("workers", "count", True),
            ("workers", "count", -1),
            ("workers", "type", "invalid profile"),
            ("ocp", "image", "quay.io/test/release:latest"),
            ("ocp", "sha", "not-a-digest"),
            ("release", "commit", "master"),
            (None, "resource_group", "test\ninvalid"),
            (None, "unexpected", "unknown"),
        ):
            with self.subTest(section=section, key=key):
                self.settings = copy.deepcopy(original)
                target = self.settings if section is None else self.settings[section]
                target[key] = value
                with self.assertRaises(TaskExecutionError):
                    self.run_action("create")
                self.assertFalse(self.state.exists())
                self.assertEqual(self.calls, [])

    def test_payload_pullspec_prefers_sha_over_tag_and_allows_main_revision(self):
        settings = copy.deepcopy(self.settings)
        settings["release"]["commit"] = "main"  # branch tip is a valid revision
        settings["ocp"]["sha"] = "b" * 64
        cluster = ClusterConfig.model_validate(settings)
        self.assertEqual(cluster.ocp.pullspec(), "quay.io/test/release@sha256:" + "b" * 64)
        settings["ocp"]["sha"] = None
        cluster = ClusterConfig.model_validate(settings)
        self.assertEqual(cluster.ocp.pullspec(), "quay.io/test/release:4.22.28-x86_64")

    def test_configuration_errors_do_not_echo_input_contents(self):
        self.settings["ocp"]["sha"] = "dummy-private-input"
        with self.assertRaises(ValueError) as error:
            ClusterConfig.model_validate(self.settings)
        self.assertNotIn("dummy-private-input", str(error.exception))
        settings_file = self.directory / "broken.yaml"
        settings_file.write_text("value: [dummy-private-input")
        with self.assertRaisesRegex(ValueError, "Invalid cluster settings YAML") as error:
            ClusterConfig.from_yaml(settings_file)
        self.assertNotIn("dummy-private-input", str(error.exception))

    def test_create_vault_contract_matches_bundle_and_rejects_missing_or_empty_files(self):
        definition = yaml.safe_load((env.FORGE_HOME / "vaults/ibmcloud-ipi.yaml").read_text())
        self.assertEqual(set(CREATE_VAULT_FILES), set(definition["content"]))
        self.assertTrue(
            all(not item.get("optional", False) for item in definition["content"].values())
        )
        missing = self.vault_dir / "ibmcloud-machine-api-api-key"
        missing.unlink()
        with self.assertRaisesRegex(ValueError, missing.name):
            validate_vault_directory(self.vault_dir, for_create=True)
        with self.assertRaises(TaskExecutionError):
            self.run_action("create")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])
        missing.touch()
        with self.assertRaisesRegex(ValueError, "nonempty"):
            validate_vault_directory(self.vault_dir, for_create=True)

    def test_vault_read_error_is_reported_with_its_cause(self):
        with (
            patch.object(Path, "open", autospec=True, side_effect=PermissionError("read denied")),
            self.assertRaisesRegex(ValueError, "readable ibmcloud-api-key") as error,
        ):
            validate_vault_directory(self.vault_dir, for_create=False)
        self.assertIsInstance(error.exception.__cause__, PermissionError)

    def test_readiness_retries_until_expected_workers_are_ready(self):
        master = self.ready_node("master", "master")
        worker = self.ready_node("worker", "worker")
        unready_worker = self.ready_node("worker", "worker", ready=False)
        responses = (
            {"items": [master]},
            {"items": []},
            {"items": [master, unready_worker]},
            {"items": []},
            {"items": [master, worker]},
        )
        with (
            patch.object(
                readiness,
                "oc",
                side_effect=[SimpleNamespace(stdout=json.dumps(item)) for item in responses],
            ) as oc,
            patch("projects.core.dsl.task.time.sleep") as retry_delay,
        ):
            readiness.run(expected_control_plane_count=1, expected_worker_count=1)
        self.assertEqual(oc.call_count, 5)
        self.assertEqual(retry_delay.call_count, 2)

    def test_readiness_fails_immediately_for_failed_machine(self):
        responses = (
            {"items": [self.ready_node("master", "master")]},
            {"items": [{"metadata": {"name": "worker"}, "status": {"phase": "Failed"}}]},
        )
        with (
            patch.object(
                readiness,
                "oc",
                side_effect=[SimpleNamespace(stdout=json.dumps(item)) for item in responses],
            ),
            patch("projects.core.dsl.task.time.sleep") as retry_delay,
            self.assertRaisesRegex(TaskExecutionError, "Machine worker failed"),
        ):
            readiness.run(expected_control_plane_count=1, expected_worker_count=1)
        retry_delay.assert_not_called()

    def test_readiness_timeout_reports_last_progress(self):
        responses = (
            {"items": [self.ready_node("master", "master")]},
            {"items": []},
        )
        with (
            patch.object(
                readiness,
                "oc",
                side_effect=[SimpleNamespace(stdout=json.dumps(item)) for item in responses],
            ),
            patch.object(readiness, "monotonic", side_effect=[0, 0, 0, 3600]),
            patch("projects.core.dsl.task.time.sleep"),
            self.assertRaisesRegex(TaskExecutionError, "timed out: .*0/1 workers Ready"),
        ):
            readiness.run(expected_control_plane_count=1, expected_worker_count=1)

    def test_capture_toolbox_keeps_default_best_effort_mode(self):
        original_kubeconfig = os.environ.get("KUBECONFIG")
        with patch.object(capture_cluster_state, "oc", side_effect=AssertionError("unexpected oc")):
            capture_cluster_state.run()
        self.assertEqual(os.environ.get("KUBECONFIG"), original_kubeconfig)

    def test_readiness_rejects_malformed_node_list(self):
        with (
            patch.object(readiness, "oc", return_value=SimpleNamespace(stdout='{"items": {}}')),
            self.assertRaisesRegex(TaskExecutionError, "Expected a Kubernetes list"),
        ):
            readiness.run(expected_control_plane_count=1, expected_worker_count=0)

    @unittest.skipUnless(
        importlib.util.find_spec("jsonpath_ng"), "Requires Forge config dependencies"
    )
    def test_ci_verification_failure_keeps_recovery_artifact(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.config, "project", SimpleNamespace(get_config=self.get_config)),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(
                readiness, "oc", side_effect=RuntimeError("Cluster API verification failed")
            ),
            patch.object(ci, "capture_cluster_state") as capture,
            patch.dict(os.environ, {"KUBECONFIG": "forge-cluster-kubeconfig"}),
        ):
            with self.assertRaisesRegex(TaskExecutionError, "Cluster API verification failed"):
                ci.create_cluster()
            self.assertEqual(os.environ["KUBECONFIG"], "forge-cluster-kubeconfig")
            capture.assert_not_called()

        self.assertEqual(
            json.loads(self.create_resource_group_artifact().read_text()),
            {"resourceGroupName": "test"},
        )
        self.assertFalse((self.public / "ibmcloud-status.json").exists())

    def test_invalid_job_name_is_rejected_before_provisioning(self):
        with patch.dict(os.environ, {"FJOB_NAME": "invalid job/name"}):
            with self.assertRaisesRegex(TaskExecutionError, "job_name"):
                self.run_action("create")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])

    def test_cluster_name_retains_job_identity_and_unique_suffix(self):
        for job_name, job_owner, namespace in (
            ("test", "", "test"),
            ("ibmcloud-create-destroy-abcde", "", "ibmcloud-abcde"),
            ("job." + "x" * 200 + "-abcde", "", "job-xxxx-abcde"),
            ("ibmcloud-create-destroy-vj48z", "ashtarkb", "ashtarkb-vj48z"),
            ("ibmcloud-create-destroy-vj48z", " Team.Owner ", "team-own-vj48z"),
            ("ibmcloud-create-destroy-vj48z", "---", "ibmcloud-vj48z"),
        ):
            with self.subTest(job_name=job_name, job_owner=job_owner):
                first = main.prepare_install_environment(
                    self.settings, self.state, self.vault_dir, job_name, job_owner=job_owner
                )
                second = main.prepare_install_environment(
                    self.settings, self.state, self.vault_dir, job_name, job_owner=job_owner
                )
                self.assertEqual(first["JOB_NAME"], job_name)
                self.assertLessEqual(len(first["CLUSTER_NAME"]), 27)
                self.assertRegex(first["CLUSTER_NAME"], r"^[a-z0-9][a-z0-9-]*-[0-9a-f]{12}$")
                self.assertEqual(first["NAMESPACE"], namespace)
                self.assertEqual(
                    first["CLUSTER_NAME"], f"{first['NAMESPACE']}-{first['UNIQUE_HASH']}"
                )
                self.assertNotEqual(first["CLUSTER_NAME"], second["CLUSTER_NAME"])

    def get_config(self, key, default=None, **_):
        return {"ibmcloud": self.settings, "ci_job.owner": "ashtarkb"}.get(key, default)

    def test_install_environment_artifact_contains_no_vault_contents(self):
        self.run_action("create")
        artifact_path = next(self.public.rglob("install_env.txt"))
        artifact = artifact_path.read_text()
        self.assertIn("CLUSTER_NAME=", artifact)
        self.assertIn("RESOURCE_GROUP=test", artifact)
        self.assertNotIn("test-credential", artifact)
        self.assertNotIn("ssh-ed25519 AAAADUMMY", artifact)
        self.assertNotIn('"auth":"test-credential"', artifact)
        scripts_dir = artifact_path.parent.parent / "scripts"
        marker = scripts_dir / ".caliper_censoring"
        self.assertEqual(
            yaml.safe_load(marker.read_text()),
            {"safe_files": ["credentials-commands.sh", "credentials-ref.yaml"]},
        )
        self.assertEqual(
            {
                script.name: script.read_bytes()
                for script in scripts_dir.iterdir()
                if script != marker
            },
            {script.name: script.read_bytes() for script in (self.state / "release").iterdir()},
        )
        commit = self.settings["release"]["commit"]
        self.assertIn(
            f"https://github.com/openshift/release/commit/{commit}",
            (scripts_dir.parent / "task.log").read_text(),
        )

    def test_destroy_requires_only_teardown_credentials(self):
        self.run_action("create")
        for name in CREATE_VAULT_FILES:
            if name not in DESTROY_VAULT_FILES:
                (self.vault_dir / name).unlink()
        self.assertEqual(self.run_action("destroy"), {"status": "destroyed"})

    def test_ci_destroy_accepts_reduced_bundle_with_real_vault_validation(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.run_action("create")
        for name in CREATE_VAULT_FILES:
            if name not in DESTROY_VAULT_FILES:
                (self.vault_dir / name).unlink()
        with (
            patch.dict(
                os.environ, {"FOURNOS_CI": "true", "IBMCLOUD_IPI_PROFILE_PATH": str(self.vault_dir)}
            ),
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.vault, "_vault_manager", None),
            patch.object(ci.vault, "_strict_validation_enabled", True),
        ):
            self.assertEqual(
                ci.destroy_cluster(),
                (0, ci.ci_lib.ExitCategory.SUCCESS, "IBMCloud cluster successfully destroyed"),
            )
        self.assertEqual(self.calls[-1][0], "destroy")
        self.assertTrue((self.state / "destroy.succeeded").is_file())

    def test_ci_create_requires_full_bundle_with_real_vault_validation(self):
        from projects.ibmcloud_cluster.orchestration import ci

        (self.vault_dir / "ibmcloud-machine-api-api-key").unlink()
        with (
            patch.dict(
                os.environ, {"FOURNOS_CI": "true", "IBMCLOUD_IPI_PROFILE_PATH": str(self.vault_dir)}
            ),
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.config, "project", SimpleNamespace(get_config=self.get_config)),
            patch.object(ci.vault, "_vault_manager", None),
            patch.object(ci.vault, "_strict_validation_enabled", True),
        ):
            with self.assertRaisesRegex(RuntimeError, "mandatory vaults failed validation"):
                ci.create_cluster()
        self.assertFalse((self.directory / "ibmcloud").exists())
        self.assertEqual(self.calls, [])

    def test_ci_destroy_rejects_missing_teardown_files_with_real_vault_validation(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.run_action("create")
        for name in DESTROY_VAULT_FILES:
            with self.subTest(filename=name):
                credential = self.vault_dir / name
                original_content = credential.read_text()
                credential.unlink()
                with (
                    patch.dict(
                        os.environ,
                        {"FOURNOS_CI": "true", "IBMCLOUD_IPI_PROFILE_PATH": str(self.vault_dir)},
                    ),
                    patch.object(env, "FORGE_SHARED_DIR", self.directory),
                    patch.object(env, "BASE_ARTIFACT_DIR", self.public),
                    patch.object(ci.vault, "_vault_manager", None),
                    patch.object(ci.vault, "_strict_validation_enabled", True),
                ):
                    with self.assertRaisesRegex(
                        ValueError, f"Vault requires a regular {name} file"
                    ):
                        ci.destroy_cluster()
                self.assertFalse((self.state / "destroy.succeeded").exists())
                credential.write_text(original_content)
        self.assertNotIn("destroy", [step for step, _ in self.calls])

    def test_ci_missing_teardown_vault_preserves_recovery_details_and_reports_failure(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.run_action("create")
        self.vault_dir.rename(self.directory / "unavailable-vault")
        with (
            patch.dict(
                os.environ, {"FOURNOS_CI": "true", "IBMCLOUD_IPI_PROFILE_PATH": str(self.vault_dir)}
            ),
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(env, "BASE_ARTIFACT_DIR", self.public),
            patch.object(ci.vault, "_vault_manager", None),
            patch.object(ci.vault, "_strict_validation_enabled", True),
        ):
            with self.assertRaisesRegex(
                ValueError, "Vault requires a regular ibmcloud-api-key file"
            ):
                ci.destroy_cluster()
        self.assertEqual(
            json.loads(self.create_resource_group_artifact().read_text()),
            {"resourceGroupName": "test"},
        )
        notifications = list(
            (self.public / "000__ci_metadata/notifications").glob("*__ibmcloud-cleanup-failed.txt")
        )
        self.assertEqual(len(notifications), 1)
        self.assertIn("Retain the job, PipelineRun, and private PVC", notifications[0].read_text())
        self.assertTrue((self.state / "install/installer/metadata.json").is_file())
        self.assertTrue((self.state / "install/installer/private-state").is_file())
        self.assertFalse((self.state / "destroy.succeeded").exists())
        self.assertNotIn("destroy", [step for step, _ in self.calls])

    def test_create_destroy_reuses_saved_inputs_and_installer_assets(self):
        created = self.run_action("create")
        self.settings["ocp"]["sha"] = "changed-after-create"
        self.run_action("destroy")
        self.assertEqual(
            [step for step, _ in self.calls],
            ["conf", "ibmcloud", "credentials", "install", "destroy"],
        )
        teardown = self.calls[-1][1]
        self.assertEqual(teardown["SHARED_DIR"], str(self.state / "install/installer"))
        self.assertTrue(teardown["RELEASE_IMAGE_LATEST"].endswith("a" * 64))
        self.assertEqual(created["cluster_name"], teardown["CLUSTER_NAME"])
        self.assertEqual(created["job_name"], "ibmcloud-test-abcde")
        self.assertEqual(teardown["JOB_NAME"], created["job_name"])
        self.assertFalse((self.state / "install").exists())
        self.assertEqual(self.run_action("destroy"), {"status": "destroyed"})

    def test_install_failure_preserves_assets_for_finally(self):
        def fail(step, *args):
            self.run_step_command(step, *args)
            if step == "install":
                raise RuntimeError("test installation failure")

        with patch.object(main, "run_step_command", fail), self.assertRaises(TaskExecutionError):
            self.run_action("create")
        self.assertTrue((self.state / "install/installer/private-state").exists())
        self.assertEqual(self.run_action("destroy")["status"], "destroyed")

    def test_missing_metadata_is_not_successful_cleanup(self):
        self.run_action("create")
        (self.state / "install/installer/metadata.json").unlink()
        with self.assertRaisesRegex(TaskExecutionError, "metadata is missing"):
            self.run_action("destroy")
        self.assertTrue((self.state / "install/installer/private-state").exists())

    def test_destroy_failure_retains_state(self):
        self.run_action("create")
        with patch.object(
            destroy, "run_step_command", side_effect=RuntimeError("test teardown failure")
        ):
            with self.assertRaises(TaskExecutionError):
                self.run_action("destroy")
        self.assertTrue((self.state / "install/installer/private-state").exists())

    def test_finally_before_install_is_a_noop(self):
        self.assertEqual(self.run_action("destroy"), {"status": "not_started"})
        self.assertEqual(self.calls, [])

    def test_dsl_artifacts_do_not_contain_private_file_contents(self):
        self.run_action("create")
        self.run_action("destroy")
        for path in self.public.rglob("*"):
            if path.is_file():
                self.assertNotIn("test-credential", path.read_text())

    def assert_only_public_files_reach_export_backend(self):
        from projects.caliper.engine.file_export import runner

        # Keep live private files present while running the real export collector.
        self.assertTrue((self.state / "install/installer/private-state").exists())
        with patch.object(
            runner.mlflow_backend, "log_artifacts", return_value=("test", {}, [])
        ) as backend:
            result = runner.run_file_export(
                source=self.public,
                backends=["mlflow"],
                dry_run=False,
                mlflow_tracking_uri=None,
                mlflow_experiment=None,
                mlflow_run_id=None,
            )
        self.assertEqual(result[0].status, "success")
        backend.assert_called_once()
        uploaded = backend.call_args.kwargs["paths"]
        self.assertTrue(uploaded)
        for path in uploaded:
            self.assertTrue(path.resolve().is_relative_to(self.public.resolve()))
            self.assertFalse(path.resolve().is_relative_to(self.state.resolve()))
            self.assertNotIn("test-credential", path.read_text())

    def test_export_while_cluster_state_is_present_stays_public(self):
        self.state = self.directory / "internal" / "ibmcloud"
        self.run_action("create")
        self.assert_only_public_files_reach_export_backend()

    def test_export_after_install_failure_stays_public(self):
        def fail(step, *args):
            self.run_step_command(step, *args)
            if step == "install":
                raise RuntimeError("Test installation failure; private state retained")

        with patch.object(main, "run_step_command", fail), self.assertRaises(TaskExecutionError):
            self.run_action("create")
        self.assert_only_public_files_reach_export_backend()

    def test_export_after_destroy_failure_stays_public(self):
        self.run_action("create")
        with patch.object(
            destroy, "run_step_command", side_effect=RuntimeError("Test teardown failure")
        ):
            with self.assertRaises(TaskExecutionError):
                self.run_action("destroy")
        self.assert_only_public_files_reach_export_backend()

    @unittest.skipUnless(
        all(importlib.util.find_spec(name) for name in ("slack_sdk", "jwt", "jsonpath_ng")),
        "Requires Forge export dependencies",
    )
    def test_fournos_default_export_root_remains_inside_public_mount(self):
        from click.testing import CliRunner

        from projects.core.library import config, export

        self.state = self.directory / "internal" / "ibmcloud"
        self.run_action("create")
        source_config = Path(__file__).parents[1] / "orchestration/config.yaml"
        source_contents = source_config.read_bytes()
        # Config.set_config() persists updates to its input path. Exercise that
        # behavior on a temporary copy, never on the repository defaults.
        test_config = self.directory / "export-config.yaml"
        test_config.write_bytes(source_contents)
        project = config.Config(test_config)
        project.config["caliper"] = {"export": {"from": None}}

        def collect(artifact_dir, **kwargs):
            self.assertEqual(artifact_dir.resolve(), self.public.resolve())
            self.assert_only_public_files_reach_export_backend()
            return export.ExportStatus(success=True, final_status="success")

        with (
            env.TempArtifactDir(self.public / "02__export"),
            patch.dict(os.environ, {"FOURNOS_CI": "true"}),
            patch.object(config, "project", project),
            patch.object(
                export, "run_caliper_orchestration_export", side_effect=collect
            ) as collector,
            patch.object(export, "_check_job_shutdown_status", return_value=None),
            patch.object(export, "_update_fjob_export_status"),
            patch.object(export, "_update_final_artifacts"),
        ):
            result = CliRunner().invoke(
                export.caliper_export_entrypoint, ["--disable-notification"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        collector.assert_called_once()
        self.assertEqual(source_config.read_bytes(), source_contents)
        self.assertEqual(
            yaml.safe_load(test_config.read_text())["caliper"]["export"]["from"],
            str(self.public),
        )

    @unittest.skipUnless(
        importlib.util.find_spec("jsonpath_ng"), "Requires Forge config dependencies"
    )
    def test_resource_group_artifact_contains_only_selected_field_without_logging(self):
        metadata_path = self.state / "install/installer/metadata.json"
        metadata_path.parent.mkdir(parents=True)
        metadata_path.write_text(
            json.dumps(
                {
                    "clusterName": "private-cluster-name",
                    "ibmcloud": {"resourceGroupName": "recovery-group", "other": "test-credential"},
                }
            )
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            artifact_path = common.write_resource_group_artifact(
                self.state, self.public / "001__create"
            )
        self.assertEqual(
            artifact_path, self.public / "001__create/artifacts/ibmcloud-resource-group.json"
        )
        self.assertEqual(
            json.loads(artifact_path.read_text()), {"resourceGroupName": "recovery-group"}
        )
        self.assertEqual(output.getvalue(), "")
        metadata_path.unlink()
        common.write_resource_group_artifact(self.state, self.public / "001__create")
        self.assertTrue(artifact_path.is_file())

    def test_resource_group_artifact_is_saved_after_install_failure(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"

        def fail_install(step, *args):
            self.run_step_command(step, *args)
            if step == "install":
                raise RuntimeError("Test installation failure")

        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.config, "project", SimpleNamespace(get_config=self.get_config)),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(main, "run_step_command", fail_install),
        ):
            with self.assertRaisesRegex(TaskExecutionError, "Test installation failure"):
                ci.create_cluster()
        artifact_path = self.create_resource_group_artifact()
        self.assertEqual(json.loads(artifact_path.read_text()), {"resourceGroupName": "test"})
        self.assertTrue((self.state / "install/installer/metadata.json").is_file())

    def test_ci_preserves_install_error_when_recovery_artifact_write_also_fails(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        failure = RuntimeError("dummy-private-installer-output")

        def fail_install(step, *args):
            self.run_step_command(step, *args)
            if step == "install":
                raise failure

        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.config, "project", SimpleNamespace(get_config=self.get_config)),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(main, "run_step_command", fail_install),
            patch.object(
                common,
                "write_resource_group_artifact",
                side_effect=OSError("Test artifact write failure"),
            ),
        ):
            with self.assertRaises(TaskExecutionError) as raised:
                ci.create_cluster()
        self.assertIs(raised.exception.original_exception, failure)
        self.assertTrue((self.state / "install/installer/metadata.json").is_file())
        self.assertFalse((self.public / "ibmcloud-status.json").exists())

    def test_ci_reports_artifact_write_failure_after_successful_install(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.config, "project", SimpleNamespace(get_config=self.get_config)),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(ci, "capture_cluster_state", wraps=ci.capture_cluster_state) as capture,
            patch.object(
                common,
                "write_resource_group_artifact",
                side_effect=OSError("Test artifact write failure"),
            ),
        ):
            with self.assertRaises(TaskExecutionError) as raised:
                ci.create_cluster()
        self.assertIsInstance(raised.exception.original_exception, OSError)
        capture.assert_not_called()
        self.assertEqual(self.calls[-1][0], "install")
        self.assertTrue((self.state / "install/installer/metadata.json").is_file())
        self.assertFalse((self.public / "ibmcloud-status.json").exists())

    def test_vault_constant_matches_resolver_configuration(self):
        from projects.ibmcloud_cluster.orchestration import ci

        settings = yaml.safe_load((Path(ci.__file__).parent / "config.yaml").read_text())
        self.assertEqual(
            settings["vaults"]["all"],
            [ci.IBM_CLOUD_VAULT, "psap-forge-mlflow-export"],
        )

    @unittest.skipUnless(
        importlib.util.find_spec("jsonpath_ng"), "Requires Forge config dependencies"
    )
    def test_shared_workspace_is_required_only_for_lifecycle(self):
        from projects.ibmcloud_cluster.orchestration import ci

        with patch.object(env, "FORGE_SHARED_DIR", None), patch.object(ci.vault, "init") as init:
            ci.validate_spec({"pipeline": "forge-cloud-cluster", "clusterless": True})
            with self.assertRaisesRegex(ValueError, "shared pipeline workspace"):
                ci.create_cluster()
        init.assert_not_called()

    @unittest.skipUnless(
        importlib.util.find_spec("jsonpath_ng"), "Requires Forge config dependencies"
    )
    def test_ci_uses_forge_overrides_and_both_dsl_entrypoints(self):
        from projects.core.library import config
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.capture_node_count = 3
        overrides = self.public / config.VARIABLE_OVERRIDES_FILENAME
        overrides.parent.mkdir(parents=True)
        overrides.write_text(
            yaml.safe_dump(
                {
                    "ci_job.cluster": "ibmcloud",
                    "ibmcloud.base_domain": "example.com",
                    "ibmcloud.resource_group": "test",
                    "ibmcloud.ocp.sha": self.settings["ocp"]["sha"],
                    "ibmcloud.zones": ["au-syd-2"],
                    "ibmcloud.control_plane.count": 3,
                    "ibmcloud.control_plane.type": "bxf-16x64",
                    "ibmcloud.workers.count": 0,
                    "ibmcloud.workers.type": "bxf-8x32",
                }
            )
        )
        with (
            patch.object(config, "project", None),
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(ci, "capture_cluster_state", wraps=ci.capture_cluster_state) as capture,
        ):
            config.init(Path(ci.__file__).parent)
            self.assertEqual(
                ci.create_cluster(),
                (0, ci.ci_lib.ExitCategory.SUCCESS, "IBMCloud cluster successfully created"),
            )
            capture.assert_called_once_with()
            generated = yaml.safe_load((self.state / "shared/install-config.yaml").read_text())
            self.assertEqual(
                generated["controlPlane"]["platform"]["ibmcloud"]["zones"], ["au-syd-2"]
            )
            installed = self.calls[-1][1]
            self.assertEqual(installed["CONTROL_PLANE_REPLICAS"], "3")
            self.assertEqual(installed["CONTROL_PLANE_INSTANCE_TYPE"], "bxf-16x64")
            self.assertEqual(installed["WORKERS"], "0")
            self.assertEqual(installed["COMPUTE_NODE_TYPE"], "bxf-8x32")
            self.assertEqual(installed["SIZE_VARIANT"], "compact")
            artifact_path = self.create_resource_group_artifact()
            self.assertEqual(json.loads(artifact_path.read_text()), {"resourceGroupName": "test"})
            # Teardown must not depend on the current project configuration.
            config.project = None
            self.assertEqual(
                ci.destroy_cluster(),
                (0, ci.ci_lib.ExitCategory.SUCCESS, "IBMCloud cluster successfully destroyed"),
            )
            self.assertFalse((self.state / "install/installer/metadata.json").exists())
            self.assertEqual(json.loads(artifact_path.read_text()), {"resourceGroupName": "test"})
        self.assertEqual(
            json.loads((self.public / "ibmcloud-status.json").read_text()), {"status": "destroyed"}
        )

    @unittest.skipUnless(
        importlib.util.find_spec("jsonpath_ng"), "Requires Forge config dependencies"
    )
    def test_ci_teardown_failure_registers_safe_notification_and_reraises(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.run_action("create")
        failure = RuntimeError("dummy-private-release-output")
        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(env, "BASE_ARTIFACT_DIR", self.public),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(ci, "destroy_ibmcloud", side_effect=failure),
        ):
            with self.assertRaises(RuntimeError) as raised:
                ci.destroy_cluster()
        self.assertIs(raised.exception, failure)
        self.assertEqual(
            json.loads(self.create_resource_group_artifact().read_text()),
            {"resourceGroupName": "test"},
        )
        notifications = list(
            (self.public / "000__ci_metadata/notifications").glob("*__ibmcloud-cleanup-failed.txt")
        )
        self.assertEqual(len(notifications), 1)
        message = notifications[0].read_text()
        self.assertIn("cleanup failed", message)
        self.assertIn("Retain the job, PipelineRun, and private PVC state", message)
        self.assertNotIn("dummy-private-release-output", message)
        self.assertNotIn("test-credential", message)
        self.assertTrue((self.state / "install/installer/private-state").is_file())

    def test_ci_preserves_teardown_error_when_notification_directory_is_a_file(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.run_action("create")
        notifications_path = self.public / "000__ci_metadata/notifications"
        notifications_path.parent.mkdir(parents=True, exist_ok=True)
        notifications_path.write_text("Test obstruction")
        failure = RuntimeError("dummy-private-release-output")
        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(env, "BASE_ARTIFACT_DIR", self.public),
            patch.object(ci.vault, "init"),
            patch.object(
                ci.vault, "get_vault_content_path", return_value=self.vault_dir / "ibmcloud-api-key"
            ),
            patch.object(destroy, "run_step_command", side_effect=failure),
            self.assertLogs(ci_lib.__name__, level="ERROR") as logs,
        ):
            with self.assertRaises(TaskExecutionError) as raised:
                ci.destroy_cluster()
        self.assertIs(raised.exception.original_exception, failure)
        self.assertIn(
            "Failed to create notification file for ibmcloud-cleanup-failed", logs.output[0]
        )
        self.assertNotIn("dummy-private-release-output", "\n".join(logs.output))
        self.assertNotIn("test-credential", "\n".join(logs.output))
        self.assertTrue(notifications_path.is_file())
        self.assertTrue((self.state / "install/installer/private-state").is_file())
        self.assertFalse((self.state / "destroy.succeeded").exists())

    @unittest.skipUnless(
        importlib.util.find_spec("jsonpath_ng"), "Requires Forge config dependencies"
    )
    def test_ci_resumes_partial_local_cleanup_without_metadata_or_credentials(self):
        from projects.ibmcloud_cluster.orchestration import ci

        self.state = self.directory / "ibmcloud"
        self.run_action("create")
        remaining = self.state / "install/installer/private-state"
        remove_directory = destroy.shutil.rmtree

        def interrupted_cleanup(path):
            if path == self.state / "install":
                (path / "installer/metadata.json").unlink()
                raise OSError("Test interruption after installer metadata was removed")
            remove_directory(path)

        with patch.object(destroy.shutil, "rmtree", interrupted_cleanup):
            with self.assertRaises(TaskExecutionError):
                self.run_action("destroy")
        self.assertTrue((self.state / "destroy.succeeded").exists())
        self.assertFalse((self.state / "install/installer/metadata.json").exists())
        self.assertTrue(remaining.exists())

        with (
            patch.object(env, "FORGE_SHARED_DIR", self.directory),
            patch.object(
                ci.vault, "init", side_effect=AssertionError("Credentials must not be read")
            ),
            patch.object(
                destroy,
                "run_step_command",
                side_effect=AssertionError("Cloud teardown must not repeat"),
            ),
        ):
            self.assertEqual(
                ci.destroy_cluster(),
                (0, ci.ci_lib.ExitCategory.SUCCESS, "IBMCloud cluster successfully destroyed"),
            )
        self.assertEqual([name for name, _ in self.calls].count("destroy"), 1)
        self.assertFalse(remaining.exists())
        self.assertEqual({p.name for p in self.state.iterdir() if p.is_dir()}, {"release"})
        self.assertTrue((self.state / "destroy.succeeded").exists())


if __name__ == "__main__":
    unittest.main()
