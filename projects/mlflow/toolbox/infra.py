"""Shared MLflow deployment discovery and resource ownership checks."""

import json

from projects.core.dsl.utils.k8s import condition_status, oc, oc_get_json

DSC_CRD = "datascienceclusters.datasciencecluster.opendatahub.io"
PLATFORM_OWNER = "forge.openshift.io/mlflow-platform"
APPLICATIONS = {"rhoai": "redhat-ods-applications", "standalone": "opendatahub"}
CONTROLLER = "mlflow-operator-controller-manager"
OWNER = "forge.openshift.io/mlflow-infra"
CRD = "mlflows.mlflow.opendatahub.io"
STANDALONE_BINDING = "forge-mlflow-operator-manager-rolebinding"


def assign_worker_roles(nodes):
    """Assign the three benchmark roles to schedulable workers.

    PostgreSQL gets its own worker, k6/SeaweedFS/Collector share the load worker, and the
    remaining workers run MLflow. The order is stable so the stack toolboxes and the
    replay workload independently select the same hosts.
    """
    workers = sorted(
        (node["metadata"]["labels"]["kubernetes.io/hostname"], node["metadata"]["name"])
        for node in nodes
        if condition_status(node, "Ready") == "True"
        and not node["spec"].get("unschedulable")
        and not any(
            t["effect"] in ("NoSchedule", "NoExecute") for t in node["spec"].get("taints", [])
        )
    )
    if len(workers) < 3:
        raise RuntimeError(
            "MLflow needs at least three schedulable workers: PostgreSQL, load generation, "
            "and MLflow"
        )
    return {
        "storage_host": workers[0][0],
        "load_host": workers[1][0],
        "mlflow_workers": dict(workers[2:]),
    }


def mlflow_role_binding(namespace, applications, role, name):
    """Bind the workspace service account to the installed platform's ClusterRole."""
    prefix = "forge-" if applications == APPLICATIONS["standalone"] else ""
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": name, "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": f"{prefix}mlflow-operator-mlflow-{role}",
        },
        "subjects": [{"kind": "ServiceAccount", "name": "default", "namespace": namespace}],
    }


def get_mlflow_deployment(name: str = "mlflow") -> dict:
    """Find exactly one MLflow Deployment across the supported namespaces."""
    matches = {}
    for namespace in APPLICATIONS.values():
        deployment = oc_get_json(
            "deployment", name=name, namespace=namespace, ignore_not_found=True
        )
        if deployment is not None:
            matches[namespace] = deployment
    if not matches:
        raise RuntimeError(
            f"No MLflow deployment found for {name} in {', '.join(APPLICATIONS.values())}"
        )
    if len(matches) > 1:
        raise RuntimeError(f"Multiple MLflow deployments found for {name} in {', '.join(matches)}")
    return next(iter(matches.values()))


def check_operator_access(deployment):
    """Check the standalone controller's informer permissions without changing RBAC."""
    if not oc_get_json("clusterrolebinding", name=STANDALONE_BINDING, ignore_not_found=True):
        raise RuntimeError(
            f"Missing {STANDALONE_BINDING}. Rerun standalone ci prepare before testing."
        )
    namespace = deployment["metadata"]["namespace"]
    account = deployment["spec"]["template"]["spec"]["serviceAccountName"]
    user = f"system:serviceaccount:{namespace}:{account}"
    for group, resource, scope in (
        ("mlflow.opendatahub.io", "mlflows", {}),
        ("gateway.networking.k8s.io", "httproutes", {"namespace": namespace}),
        # The operator watches only the binding named mlflow.
        ("rbac.authorization.k8s.io", "clusterrolebindings", {"name": "mlflow"}),
    ):
        for verb in ("list", "watch"):
            review = {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SubjectAccessReview",
                "spec": {
                    "user": user,
                    "groups": [
                        "system:authenticated",
                        "system:serviceaccounts",
                        f"system:serviceaccounts:{namespace}",
                    ],
                    "resourceAttributes": {
                        "group": group,
                        "resource": resource,
                        "verb": verb,
                        **scope,
                    },
                },
            }
            result = oc("create", "-f", "-", "-o", "json", input_text=json.dumps(review))
            if not json.loads(result.stdout)["status"]["allowed"]:
                raise RuntimeError(
                    f"MLflow operator RBAC denied: {user} cannot {verb} {resource}.{group} "
                    f"({scope or 'cluster scope'}). Check {STANDALONE_BINDING} "
                    "and rerun standalone ci prepare to restore the operator overlay."
                )


def owned(kind, name, owner, namespace=None, *, label=OWNER):
    resource = oc_get_json(
        kind,
        name=name,
        namespace=namespace,
        ignore_not_found=True,
        handled_secretly=kind == "secret",
    )
    if resource is None:
        return None
    if resource["metadata"].get("labels", {}).get(label) != owner:
        raise RuntimeError(f"Refusing to modify unrelated {kind}/{name}")
    return resource


def deployment_ready(name, namespace, container=None, image=None):
    deployment = oc_get_json("deployment", name=name, namespace=namespace, ignore_not_found=True)
    if not deployment:
        return False
    spec = deployment["spec"]
    status = deployment.get("status", {})
    if image and not any(
        c["name"] == container and c["image"] == image
        for c in spec["template"]["spec"]["containers"]
    ):
        return False
    replicas = spec.get("replicas", 1)
    return (
        replicas > 0
        and status.get("observedGeneration", 0) >= deployment["metadata"]["generation"]
        and status.get("updatedReplicas")
        == status.get("availableReplicas")
        == status.get("replicas")
        == replicas
    )


def existing_dsc(name):
    if not oc_get_json("crd", name=DSC_CRD, ignore_not_found=True):
        return None
    instances = oc_get_json("datasciencecluster")["items"]
    if not instances:
        return None
    if len(instances) != 1 or instances[0]["metadata"]["name"] != name:
        raise RuntimeError(
            f"Cluster already has a different DataScienceCluster. Set --dsc to its name instead of {name!r}"
        )
    return instances[0]


def set_mlflow_state(instance, state):
    component = instance["spec"].get("components", {}).get("mlflowoperator") or {}
    if component.get("managementState") != state:
        patch = {"spec": {"components": {"mlflowoperator": {"managementState": state}}}}
        oc(
            "patch",
            "datasciencecluster",
            instance["metadata"]["name"],
            "--type=merge",
            "-p",
            json.dumps(patch),
        )


def operator_removed(namespace):
    if oc_get_json("deployment", name=CONTROLLER, namespace=namespace, ignore_not_found=True):
        return False, f"Waiting for the MLflow operator Deployment in {namespace} to disappear"
    pods = oc_get_json(
        "pods", namespace=namespace, selector="app.kubernetes.io/name=mlflow-operator"
    )
    if pods["items"]:
        return False, f"Waiting for the MLflow operator pods in {namespace} to terminate"
    return f"MLflow controller is gone from {namespace}"
