"""Tests for safe, namespaced cluster-install rendering."""

from __future__ import annotations

import io
import subprocess
import tarfile
import textwrap
from pathlib import Path
from unittest.mock import patch

import yaml

from projects.agentic_performance_lab.toolbox.plan_admin_foundation import gateway
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.assets import (
    OPENSHELL_WORKSPACE_CHART_ASSET,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.inventory import (
    write_install_inventory,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    INSTALLATION_LABEL,
    namespace_manifest,
    prefix_agent_sandbox_manifest,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.plan import _resource_names
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.workspace import (
    RenderedWorkspace,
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


def _render_install_inventory(
    manifest: Path,
    chart: Path,
    output_dir: Path,
    *,
    apply_requested: bool = False,
    storage_class: str | None = "local-path",
):
    installation_id = "aharush-tandem-lab01"
    namespace = "aharush-tandem-lab01-os"
    controller = prefix_agent_sandbox_manifest(
        manifest.read_text(encoding="utf-8"),
        installation_id=installation_id,
        controller_namespace="aharush-tandem-lab01-controller",
        controller_image=PLATFORM_IMAGES["agent_sandbox_controller"],
        controller_resources=CONTROLLER_RESOURCES,
    )
    rendered = gateway.render_gateway(
        chart=chart,
        output_dir=output_dir,
        installation_id=installation_id,
        namespace=namespace,
        sandbox_namespace="aharush-tandem-lab01-run",
        workspace_size="2Gi",
        storage_class=storage_class,
        resources={
            "requests": {"cpu": "250m", "memory": "512Mi"},
            "limits": {"cpu": "2", "memory": "2Gi"},
        },
        client_ca_secret_name="aharush-tandem-lab01-gateway-client-ca",
        sandbox_client_tls_secret_name="aharush-tandem-lab01-sandbox-client-tls",
        platform_images=PLATFORM_IMAGES,
    )
    workspace_chart = _create_asset(
        output_dir / OPENSHELL_WORKSPACE_CHART_ASSET, "workspace chart fixture"
    )
    workspace_values = output_dir / "workspace-values.yaml"
    workspace_values.write_text("reviewed", encoding="utf-8")
    rendered_workspace = RenderedWorkspace(
        chart=workspace_chart,
        values=workspace_values,
        documents=(),
    )
    run_namespace_path = output_dir / "run-namespace.yaml"
    run_namespace_path.write_text("reviewed", encoding="utf-8")
    return write_install_inventory(
        output_dir=output_dir,
        installation_id=installation_id,
        agent_sandbox_manifest=manifest,
        gateway_chart=chart,
        gateway=rendered,
        workspace_chart=workspace_chart,
        workspace=rendered_workspace,
        run_namespace_manifest=run_namespace_path,
        documents=[
            namespace_manifest(namespace, installation_id),
            *controller,
            *rendered.documents,
        ],
        apply_requested=apply_requested,
    )


def test_install_inventory_separates_cluster_scope_and_namespaced_objects(tmp_path: Path) -> None:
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
    ---
    apiVersion: rbac.authorization.k8s.io/v1
    kind: Role
    metadata:
      name: certgen-reader
      annotations:
        helm.sh/hook: pre-install
    rules: []
    ---
    apiVersion: rbac.authorization.k8s.io/v1
    kind: RoleBinding
    metadata:
      name: sandbox-reader
    """)
    with patch.object(
        gateway,
        "_run",
        return_value=f"{rendered_gateway}---\n{rendered_rbac}",
    ) as run:
        inventory = _render_install_inventory(
            manifest, gateway_chart, tmp_path / "review", apply_requested=True
        )

    assert run.call_count == 1
    assert "apply_allowed" not in inventory
    assert len(
        {(obj["kind"], obj.get("namespace"), obj["name"]) for obj in inventory["objects"]}
    ) == len(inventory["objects"])
    assert inventory["apply_requested"] is True
    assert inventory["counts"]["cluster_scoped"] == 6
    assert inventory["counts"]["namespaced"] == 5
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
    assert gateway_values["server"]["sandboxNamespace"] == "aharush-tandem-lab01-run"
    assert gateway_values["server"]["tls"]["enableMtls"] is False
    assert gateway_values["server"]["tls"]["clientTlsSecretName"] == (
        "aharush-tandem-lab01-sandbox-client-tls"
    )
    assert not gateway_values["gatewayConfig"]["openshell.gateway"]["mtls_auth"]["operator_enabled"]
    assert gateway_values["rbac"]["create"] is True
    assert gateway_values["rbac"]["clusterScoped"]["create"] is True
    resources = _resource_names(tmp_path / "review/namespaced.yaml")
    hooks = [item for item in resources if "helm_hook" in item]
    assert hooks == [
        {
            "kind": "Role",
            "name": "certgen-reader",
            "namespace": "aharush-tandem-lab01-os",
            "helm_hook": "pre-install",
        }
    ]
    assert Path(inventory["files"]["gateway_values"]).name == "gateway-values.yaml"
    assert (
        Path(inventory["files"]["gateway_operator_values"]).name == "gateway-operator-values.yaml"
    )
    operator_values = yaml.safe_load(
        Path(inventory["files"]["gateway_operator_values"]).read_text(encoding="utf-8")
    )
    assert operator_values["server"]["tls"] == {
        "enableMtls": True,
        "clientCaSecretName": "aharush-tandem-lab01-gateway-client-ca",
        "clientTlsSecretName": "aharush-tandem-lab01-sandbox-client-tls",
    }
    assert operator_values["gatewayConfig"]["openshell.gateway"]["mtls_auth"]["operator_enabled"]
    assert operator_values["pkiInitJob"]["enabled"] is False
    sandbox_image = gateway_values["sandbox"]["image"]
    assert (
        f"{sandbox_image['repository']}@{sandbox_image['digest']}"
        == (PLATFORM_IMAGES["openshell_default_sandbox"])
    )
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
    with patch.object(gateway, "_run", return_value=gateway_output) as run:
        inventory = _render_install_inventory(manifest, gateway_chart, tmp_path / "review")

    assert run.call_count == 1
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
    with patch.object(gateway, "_run", return_value=secret_output):
        inventory = _render_install_inventory(
            manifest, gateway_chart, tmp_path / "review", storage_class=None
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
    gateway.write_post_renderer(
        renderer,
        "aharush-tandem-lab01",
        "aharush-tandem-lab01-os",
        "aharush-tandem-lab01-run",
    )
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
    job, gateway_statefulset, role, sandbox_role, sandbox_binding = documents
    assert job["metadata"]["namespace"] == "aharush-tandem-lab01-os"
    assert job["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
    assert job["spec"]["template"]["spec"]["containers"][0]["resources"] == {
        "requests": {"cpu": "100m", "memory": "128Mi"},
        "limits": {"cpu": "500m", "memory": "512Mi"},
    }
    assert gateway_statefulset["spec"]["template"]["spec"]["hostUsers"] is False
    assert "namespace" not in role["metadata"]
    assert role["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
    assert sandbox_role["kind"] == "Role"
    assert sandbox_role["metadata"]["namespace"] == "aharush-tandem-lab01-run"
    assert sandbox_role["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
    assert sandbox_role["rules"] == [
        {
            "apiGroups": ["agents.x-k8s.io"],
            "resources": ["sandboxes"],
            "verbs": ["get", "list", "watch"],
        }
    ]
    assert sandbox_binding["kind"] == "RoleBinding"
    assert sandbox_binding["metadata"]["namespace"] == "aharush-tandem-lab01-run"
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
