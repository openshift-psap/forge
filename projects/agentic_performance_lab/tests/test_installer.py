"""Tests for safe, namespaced cluster-install rendering."""

from __future__ import annotations

import io
import subprocess
import tarfile
import textwrap
from pathlib import Path
from unittest.mock import patch

import yaml

from projects.agentic_performance_lab.toolbox.installer import (
    _write_post_renderer,
    prefix_agent_sandbox_manifest,
    render_install_diff,
)

PLATFORM_IMAGES = {
    "agent_sandbox_controller": "registry.k8s.io/agent-sandbox/agent-sandbox-controller@sha256:"
    "dc700a37ecf4e680a146098a30996f420507e76e83a27dbd293f2b8114b14daa",
    "openshell_gateway": "ghcr.io/nvidia/openshell/gateway@sha256:"
    "d66352a54c680b652e5ddd7d19b9c1189568d18016f360b9b8c64014f13d89c4",
    "openshell_supervisor": "ghcr.io/nvidia/openshell/supervisor@sha256:"
    "deadeacfdba6d12ca27e538d0002696369d4de5a4fcad075ab503495503af9d1",
    "openshell_sandbox_runtime": "ghcr.io/nvidia/openshell/sandbox@sha256:"
    "f0fe7dbf18d833acb5da99c405231124718f23b524aa8e3c0108e6f37530033b",
    "openshell_default_sandbox": "nvcr.io/nvidia/base/ubuntu@sha256:"
    "83f1b064a50512287718d82b40a56aa22f8bf79d3031aa966cc82ae863bfa01d",
}
CONTROLLER_RESOURCES = {
    "requests": {"cpu": "250m", "memory": "512Mi"},
    "limits": {"cpu": "1", "memory": "2Gi"},
}

AGENT_SANDBOX_MANIFEST = """
apiVersion: v1
kind: Namespace
metadata:
  name: agent-sandbox-system
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: agent-sandbox-controller
  namespace: agent-sandbox-system
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agent-sandbox-controller
  namespace: agent-sandbox-system
spec:
  template:
    spec:
      containers:
      - name: controller
        image: registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.2
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: agent-sandbox-controller
roleRef:
  kind: ClusterRole
  name: agent-sandbox-controller
  apiGroup: rbac.authorization.k8s.io
subjects:
- kind: ServiceAccount
  name: agent-sandbox-controller
  namespace: agent-sandbox-system
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: sandboxes.agents.x-k8s.io
spec: {}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: agent-sandbox-controller
rules: []
"""


def test_prefixes_agent_sandbox_controller_but_preserves_global_crd() -> None:
    documents = prefix_agent_sandbox_manifest(
        AGENT_SANDBOX_MANIFEST,
        installation_id="aharush-tandem-lab01",
        controller_namespace="aharush-tandem-lab01-controller",
        controller_image=PLATFORM_IMAGES["agent_sandbox_controller"],
        controller_resources=CONTROLLER_RESOURCES,
    )

    names = [(item["kind"], item["metadata"]["name"]) for item in documents]
    assert ("Namespace", "aharush-tandem-lab01-controller") in names
    assert ("ServiceAccount", "aharush-tandem-lab01-agent-sandbox-controller") in names
    assert ("CustomResourceDefinition", "sandboxes.agents.x-k8s.io") in names
    binding = next(item for item in documents if item["kind"] == "ClusterRoleBinding")
    assert binding["roleRef"]["name"] == "aharush-tandem-lab01-agent-sandbox-controller"
    assert binding["subjects"][0]["namespace"] == "aharush-tandem-lab01-controller"
    controller = next(item for item in documents if item["kind"] == "Deployment")
    container = controller["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == PLATFORM_IMAGES["agent_sandbox_controller"]
    assert container["resources"] == CONTROLLER_RESOURCES
    crd = next(item for item in documents if item["kind"] == "CustomResourceDefinition")
    assert INSTALLATION_LABEL not in crd["metadata"].get("labels", {})


INSTALLATION_LABEL = "forge.openshift.io/installation"


def _create_asset(path: Path, contents: str) -> Path:
    path.write_text(contents, encoding="utf-8")
    return path


def _create_gateway_chart(path: Path) -> Path:
    template = textwrap.dedent(
        """
        apiVersion: v1
        kind: ServiceAccount
        metadata:
          name: certgen
          labels:
            {{- include "openshell.labels" . | nindent 4 }}
        ---
        apiVersion: batch/v1
        kind: Job
        metadata:
          name: certgen
          labels:
            {{- include "openshell.labels" . | nindent 4 }}
        spec:
          template:
            spec:
              containers:
                - name: certgen
                  image: ghcr.io/nvidia/openshell/gateway
                  imagePullPolicy: {{ .Values.gateway.image.pullPolicy | default .Values.global.image.pullPolicy }}
        ---
        apiVersion: batch/v1
        kind: Job
        metadata:
          name: certgen-post
          labels:
            {{- include "openshell.labels" . | nindent 4 }}
        spec:
          template:
            spec:
              containers:
                - name: certgen
                  image: ghcr.io/nvidia/openshell/gateway
                  imagePullPolicy: {{ .Values.gateway.image.pullPolicy | default .Values.global.image.pullPolicy }}
        """
    )
    with tarfile.open(path, "w:gz") as archive:
        for name, contents in (
            ("helm-chart/Chart.yaml", "apiVersion: v2\nname: helm-chart\nversion: 0.1.8\n"),
            ("helm-chart/templates/certgen.yaml", template),
        ):
            encoded = contents.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(encoded)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(encoded))
    return path


def test_render_install_diff_separates_cluster_scope_and_namespaced_objects(tmp_path: Path) -> None:
    manifest = _create_asset(tmp_path / "sandbox.yaml", AGENT_SANDBOX_MANIFEST)
    gateway_chart = _create_gateway_chart(tmp_path / "helm-chart-0.1.8.tgz")
    rendered_gateway = textwrap.dedent("""
    apiVersion: apps/v1
    kind: StatefulSet
    metadata:
      name: aharush-tandem-lab01-os
      namespace: aharush-tandem-lab01-os
    spec: {}
    """)
    rendered_rbac = textwrap.dedent("""
    apiVersion: rbac.authorization.k8s.io/v1
    kind: ClusterRole
    metadata:
      name: aharush-tandem-lab01-node-reader
    rules: []
    """)
    with patch(
        "projects.agentic_performance_lab.toolbox.installer.subprocess.run",
        side_effect=[
            subprocess.CompletedProcess([], 0, rendered_gateway, ""),
            subprocess.CompletedProcess([], 0, rendered_rbac, ""),
        ],
    ) as run:
        inventory = render_install_diff(
            agent_sandbox_manifest=manifest,
            gateway_chart=gateway_chart,
            output_dir=tmp_path / "review",
            installation_id="aharush-tandem-lab01",
            run_namespace="aharush-tandem-lab01-run",
            gateway_namespace="aharush-tandem-lab01-os",
            controller_namespace="aharush-tandem-lab01-controller",
            workspace_size="2Gi",
            storage_class="local-path",
            gateway_requests={"cpu": "250m", "memory": "512Mi"},
            gateway_limits={"cpu": "2", "memory": "2Gi"},
            gateway_auth={"mode": "mtls"},
            platform_images=PLATFORM_IMAGES,
            controller_resources=CONTROLLER_RESOURCES,
            apply_requested=True,
        )

    assert run.call_count == 2
    assert "apply_allowed" not in inventory
    assert inventory["apply_requested"] is True
    assert inventory["counts"]["cluster_scoped"] == 6
    assert inventory["counts"]["namespaced"] == 3
    cluster_docs = list(yaml.safe_load_all((tmp_path / "review/cluster-scoped.yaml").read_text()))
    namespaced_docs = list(yaml.safe_load_all((tmp_path / "review/namespaced.yaml").read_text()))
    assert {item["kind"] for item in cluster_docs} == {
        "Namespace",
        "CustomResourceDefinition",
        "ClusterRole",
        "ClusterRoleBinding",
    }
    assert all(item["kind"] != "Secret" for item in cluster_docs + namespaced_docs)
    assert all(
        item["metadata"].get("labels", {}).get(INSTALLATION_LABEL) == "aharush-tandem-lab01"
        for item in namespaced_docs
        if item["kind"] != "Namespace"
    )
    statefulset = next(item for item in namespaced_docs if item["kind"] == "StatefulSet")
    assert statefulset["metadata"]["namespace"] == "aharush-tandem-lab01-os"
    gateway_values = yaml.safe_load(
        (tmp_path / "review/values/gateway-values.yaml").read_text(encoding="utf-8")
    )
    assert gateway_values["server"]["sandboxNamespace"] == "aharush-tandem-lab01-os"
    assert "openshell.gateway" in gateway_values["gatewayConfig"]
    assert "gateway" not in gateway_values["gatewayConfig"].get("openshell", {})
    post_renderer = Path(inventory["files"]["gateway_post_renderer"])
    assert post_renderer.is_file()


def test_admin_diff_does_not_create_workload_namespace(tmp_path: Path) -> None:
    manifest = _create_asset(tmp_path / "sandbox.yaml", AGENT_SANDBOX_MANIFEST)
    gateway_chart = _create_gateway_chart(tmp_path / "helm-chart-0.1.8.tgz")
    gateway_output = textwrap.dedent("""
    apiVersion: apps/v1
    kind: StatefulSet
    metadata:
      name: aharush-tandem-lab01-os
      namespace: aharush-tandem-lab01-os
    spec: {}
    """)
    with patch(
        "projects.agentic_performance_lab.toolbox.installer.subprocess.run",
        side_effect=[
            subprocess.CompletedProcess([], 0, gateway_output, ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ],
    ) as run:
        inventory = render_install_diff(
            agent_sandbox_manifest=manifest,
            gateway_chart=gateway_chart,
            output_dir=tmp_path / "review",
            installation_id="aharush-tandem-lab01",
            run_namespace="aharush-tandem-lab01-run",
            gateway_namespace="aharush-tandem-lab01-os",
            controller_namespace="aharush-tandem-lab01-controller",
            workspace_size="2Gi",
            storage_class="local-path",
            gateway_requests={"cpu": "250m", "memory": "512Mi"},
            gateway_limits={"cpu": "2", "memory": "2Gi"},
            gateway_auth={"mode": "mtls"},
            platform_images=PLATFORM_IMAGES,
            controller_resources=CONTROLLER_RESOURCES,
        )

    assert run.call_count == 2
    namespaced_docs = list(yaml.safe_load_all((tmp_path / "review/namespaced.yaml").read_text()))
    assert not any(
        item.get("metadata", {}).get("namespace") == "aharush-tandem-lab01-run"
        for item in namespaced_docs
    )
    assert not any(
        item.get("kind") == "ServiceAccount"
        and item.get("metadata", {}).get("namespace") == "aharush-tandem-lab01-run"
        for item in namespaced_docs
    )
    assert inventory["counts"]["namespaced"] == 3


def test_renderer_redacts_secret_payloads_and_records_secret_names(tmp_path: Path) -> None:
    manifest = _create_asset(tmp_path / "sandbox.yaml", AGENT_SANDBOX_MANIFEST)
    gateway_chart = _create_gateway_chart(tmp_path / "helm-chart-0.1.8.tgz")
    secret_output = (
        "apiVersion: v1\nkind: Secret\nmetadata:\n  name: rendered-secret\n"
        "  namespace: aharush-tandem-lab01-os\ndata:\n  key: never-write-this\n"
    )
    with patch(
        "projects.agentic_performance_lab.toolbox.installer.subprocess.run",
        side_effect=[
            subprocess.CompletedProcess([], 0, secret_output, ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ],
    ):
        inventory = render_install_diff(
            agent_sandbox_manifest=manifest,
            gateway_chart=gateway_chart,
            output_dir=tmp_path / "review",
            installation_id="aharush-tandem-lab01",
            run_namespace="aharush-tandem-lab01-run",
            gateway_namespace="aharush-tandem-lab01-os",
            controller_namespace="aharush-tandem-lab01-controller",
            workspace_size="2Gi",
            storage_class=None,
            gateway_requests={"cpu": "250m", "memory": "512Mi"},
            gateway_limits={"cpu": "2", "memory": "2Gi"},
            gateway_auth={"mode": "mtls"},
            platform_images=PLATFORM_IMAGES,
            controller_resources=CONTROLLER_RESOURCES,
        )
    cluster_manifest = (tmp_path / "review/cluster-scoped.yaml").read_text(encoding="utf-8")
    namespaced_manifest = (tmp_path / "review/namespaced.yaml").read_text(encoding="utf-8")
    inventory_text = (tmp_path / "review/install-inventory.json").read_text(encoding="utf-8")
    assert "never-write-this" not in cluster_manifest + namespaced_manifest + inventory_text
    assert inventory["secrets_created_by_helm"] == [
        {
            "namespace": "aharush-tandem-lab01-os",
            "name": "rendered-secret",
            "created_by": "pinned Helm release",
        }
    ]


def test_post_renderer_labels_resources_sets_namespace_and_budgets_certgen(tmp_path: Path) -> None:
    renderer = tmp_path / "post-renderer.py"
    _write_post_renderer(renderer, "aharush-tandem-lab01", "aharush-tandem-lab01-os")
    rendered = subprocess.run(
        [str(renderer)],
        input=textwrap.dedent(
            """
            apiVersion: batch/v1
            kind: Job
            metadata:
              name: certs
            spec:
              template:
                spec:
                  containers:
                  - name: certgen
                    image: quay.io/example/certgen@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
            ---
            apiVersion: apps/v1
            kind: StatefulSet
            metadata:
              name: aharush-tandem-lab01-os-openshell
            spec:
              template:
                spec:
                  containers:
                  - name: gateway
                    image: quay.io/example/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
            ---
            apiVersion: rbac.authorization.k8s.io/v1
            kind: ClusterRole
            metadata:
              name: reader
            rules: []
            """
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    documents = list(yaml.safe_load_all(rendered.stdout))
    job, gateway, role, sandbox_role, sandbox_binding = documents
    assert job["metadata"]["namespace"] == "aharush-tandem-lab01-os"
    assert job["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
    assert job["spec"]["template"]["spec"]["containers"][0]["resources"] == {
        "requests": {"cpu": "100m", "memory": "128Mi"},
        "limits": {"cpu": "500m", "memory": "512Mi"},
    }
    assert gateway["spec"]["template"]["spec"]["hostUsers"] is False
    assert "namespace" not in role["metadata"]
    assert role["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
    assert sandbox_role["kind"] == "Role"
    assert sandbox_role["metadata"]["namespace"] == "aharush-tandem-lab01-os"
    assert sandbox_role["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
    assert sandbox_role["rules"] == [
        {
            "apiGroups": ["agents.x-k8s.io"],
            "resources": ["sandboxes"],
            "verbs": ["get", "list", "watch"],
        }
    ]
    assert sandbox_binding["kind"] == "RoleBinding"
    assert sandbox_binding["metadata"]["namespace"] == "aharush-tandem-lab01-os"
    assert sandbox_binding["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "aharush-tandem-lab01-gateway",
            "namespace": "aharush-tandem-lab01-os",
        }
    ]
    assert sandbox_binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "aharush-tandem-lab01-gateway-sandbox-reader",
    }
