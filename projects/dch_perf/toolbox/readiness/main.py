"""Create the singleton during prepare and repeat only the checks during preflight."""

import json

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils import write_json
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.dch_perf.toolbox import CRDS, DCS, GROUP, OWNER


@entrypoint
def run(*, namespace: str, create: bool):
    return execute_tasks(locals())


@task
def ensure_ready(args, ctx):
    ns = args.namespace
    if args.create:
        manifest = {
            "apiVersion": f"{GROUP}/v1alpha1",
            "kind": "DataConnectService",
            "metadata": {"name": DCS, "labels": {OWNER: ns}},
            "spec": {"restService": {}, "flightService": {}},
        }
        oc("-n", ns, "create", "-f", "-", input_text=json.dumps(manifest))
    oc(
        "-n",
        ns,
        "wait",
        f"{CRDS[0]}/{DCS}",
        "--for=condition=Ready",
        "--timeout=300s",
        timeout_seconds=320,
    )
    meta = oc_get_json(CRDS[0], name=DCS, namespace=ns)["metadata"]
    if meta.get("labels", {}).get(OWNER) != ns:
        raise RuntimeError("Unexpected DataConnectService owner")
    deployments = oc_get_json("deployments", namespace=ns)["items"]
    names = [
        item["metadata"]["name"]
        for item in deployments
        if any(ref["uid"] == meta["uid"] for ref in item["metadata"].get("ownerReferences", []))
    ]
    if not all(
        any(name.endswith(service) for name in names)
        for service in ("rest-service", "flight-service")
    ):
        raise RuntimeError("Expected both REST and Flight deployments")
    for name in names:
        oc(
            "-n",
            ns,
            "rollout",
            "status",
            f"deployment/{name}",
            "--timeout=300s",
            timeout_seconds=320,
        )
    write_json(args.artifact_dir / "readiness.json", {"namespace": ns, "ready": names})
