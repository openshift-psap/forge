"""Tests for the IBM Cloud pipeline's Fournos GitOps wiring."""

import unittest
from pathlib import Path

import yaml


WORKFLOWS = Path(__file__).resolve().parents[3] / "fournos/gitops/base/workflows"


class GitOpsPipelineTests(unittest.TestCase):
    def test_pipeline_and_task_bind_internal_storage_and_destroy_in_finally(self):
        pipeline_path = WORKFLOWS / "pipeline-ibmcloud-create-destroy.yaml"
        pipeline = yaml.safe_load(pipeline_path.read_text())["spec"]
        task = yaml.safe_load((WORKFLOWS / "task-forge-step.yaml").read_text())["spec"]
        kustomization = yaml.safe_load((WORKFLOWS / "kustomization.yaml").read_text())

        self.assertIn(pipeline_path.name, kustomization["resources"])
        self.assertEqual([step["name"] for step in pipeline["tasks"]], ["create"])
        self.assertEqual([step["name"] for step in pipeline["finally"]], ["destroy"])
        # Fournos supplies its existing single volumeClaimTemplate workspace.
        self.assertEqual([w["name"] for w in pipeline["workspaces"]], ["artifacts"])
        internal = next(w for w in task["workspaces"] if w["name"] == "internal")
        self.assertTrue(internal["optional"])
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
