"""Tests for the IBM Cloud pipeline's Fournos GitOps wiring."""

import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[3] / "fournos/gitops/base/workflows"


class GitOpsPipelineTests(unittest.TestCase):
    def test_pipeline_binds_private_storage_and_exports_only_public_artifacts(self):
        pipeline_path = WORKFLOWS / "pipeline-cloud-cluster.yaml"
        manifest = yaml.safe_load(pipeline_path.read_text())
        self.assertEqual(manifest["metadata"]["name"], "forge-cloud-cluster")
        pipeline = manifest["spec"]
        task = yaml.safe_load((WORKFLOWS / "task-forge-step.yaml").read_text())["spec"]
        kustomization = yaml.safe_load((WORKFLOWS / "kustomization.yaml").read_text())

        self.assertIn(pipeline_path.name, kustomization["resources"])
        self.assertEqual(
            [step["name"] for step in pipeline["tasks"]],
            ["00-ibmcloud-create", "01-prepare", "02-preflight", "03-test"],
        )
        self.assertEqual(
            [step["name"] for step in pipeline["finally"]],
            ["04-destroy-cluster", "05-export-artifacts"],
        )
        # Fournos supplies its existing single volumeClaimTemplate workspace.
        self.assertEqual([w["name"] for w in pipeline["workspaces"]], ["artifacts"])
        internal = next(w for w in task["workspaces"] if w["name"] == "internal")
        self.assertTrue(internal["optional"])
        target = next((w for w in task["workspaces"] if w["name"] == "target-kubeconfig"), None)
        workload_workspace = "internal"
        if target is not None:
            self.assertTrue(target["optional"])
            self.assertTrue(target["readOnly"])
            workload_workspace = target["name"]
        self.assertIn(
            {"name": "FORGE_SHARED_DIR", "value": "$(workspaces.internal.path)"},
            task["steps"][0]["env"],
        )

        for phase, command in (("tasks", "ibmcloud-create"), ("finally", "ibmcloud-destroy")):
            step = pipeline[phase][0]
            self.assertEqual(step["taskRef"]["name"], "forge-step")
            self.assertEqual(
                {w["name"]: (w["workspace"], w["subPath"]) for w in step["workspaces"]},
                {"artifacts": ("artifacts", "public"), "internal": ("artifacts", "internal")},
            )
            self.assertEqual(
                next(p["value"] for p in step["params"] if p["name"] == "job-step"), command
            )
            self.assertNotIn("when", step)
            self.assertNotIn("$(tasks.", str(step))

        for step in pipeline["tasks"][1:]:
            self.assertEqual(
                {w["name"]: (w["workspace"], w["subPath"]) for w in step["workspaces"]},
                {
                    "artifacts": ("artifacts", "public"),
                    workload_workspace: ("artifacts", "internal/ibmcloud/target"),
                },
            )

        export_step = pipeline["finally"][1]
        self.assertEqual(export_step["taskRef"]["name"], "forge-step")
        self.assertEqual(
            {w["name"]: (w["workspace"], w["subPath"]) for w in export_step["workspaces"]},
            {"artifacts": ("artifacts", "public")},
        )
        export_params = {param["name"]: param["value"] for param in export_step["params"]}
        self.assertEqual(export_params["job-step"], "export-artifacts")
        destroy_params = {
            param["name"]: param["value"] for param in pipeline["finally"][0]["params"]
        }
        self.assertEqual(export_params["forge-wait-for-step"], destroy_params["job-step-name"])
