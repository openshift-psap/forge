"""Install the reusable MLflow platform on OpenShift."""

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from projects.cluster.toolbox.cluster_deploy_operator import main as deploy_operator
from projects.cluster.toolbox.wait_for_crds import main as wait_for_crds
from projects.core.dsl import entrypoint, execute_tasks, retry, shell, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_get_json
from projects.mlflow.toolbox.infra import (
    APPLICATIONS,
    CONTROLLER,
    CRD,
    DSC_CRD,
    OWNER,
    PLATFORM_OWNER,
    check_operator_access,
    deployment_ready,
    existing_dsc,
    operator_removed,
    set_mlflow_state,
)
from projects.rhoai.toolbox.apply_datasciencecluster import main as apply_dsc
from projects.rhoai.toolbox.apply_datasciencecluster.utils import ensure_dsci
from projects.rhoai.toolbox.wait_datasciencecluster_ready import main as wait_dsc

DSCI_CRD = "dscinitializations.dscinitialization.opendatahub.io"
RHOAI = yaml.safe_load(Path(__file__).with_name("rhoai.yaml").read_text())
OPERATOR = yaml.safe_load(Path(__file__).with_name("operator.yaml").read_text())


@entrypoint
def run(
    *,
    mode: str = "rhoai",
    dsc: str = "default-dsc",
    rhoai_channel: str = RHOAI["channel"],
    rhoai_source: str = RHOAI["source"],
    operator_repo_url: str = OPERATOR["repo_url"],
    operator_repo_ref: str = OPERATOR["repo_ref"],
    operator_overlay: str = OPERATOR["overlay"],
    operator_image: str = "",
) -> int:
    """Install the shared MLflow platform and wait for its operator.

    Args:
        mode: rhoai or standalone.
        dsc: Name of the RHOAI DataScienceCluster to create or reuse.
        rhoai_channel: OLM channel for a new RHOAI installation.
        rhoai_source: CatalogSource for the RHOAI operator.
        operator_repo_url: Git repository containing the standalone operator manifests.
        operator_repo_ref: Branch, tag or full commit SHA to fetch.
        operator_overlay: Path to the OpenShift Kustomize overlay inside the repository.
        operator_image: Controller image required for standalone mode.
    """
    execute_tasks(locals())
    return 0


@task
def validate_parameters(args, ctx):
    """Check the selected platform before changing the cluster."""
    if args.mode not in APPLICATIONS:
        raise ValueError("Choose rhoai or standalone")
    if args.mode == "rhoai" and args.operator_image:
        raise ValueError("RHOAI manages the operator image")
    if args.mode == "standalone" and not args.operator_image.strip():
        raise ValueError("Standalone mode requires --operator-image")
    ctx.applications = APPLICATIONS[args.mode]
    ctx.src_dir = args.artifact_dir / "src"
    ctx.src_dir.mkdir(parents=True, exist_ok=True)
    if oc_get_json("crd", name=CRD, ignore_not_found=True):
        instance = oc_get_json(CRD, name="mlflow", ignore_not_found=True)
        if instance and not instance["metadata"].get("labels", {}).get(OWNER):
            raise RuntimeError("Refusing to change the operator of an unrelated MLflow instance")
    ctx.dsc = existing_dsc(args.dsc) if args.mode == "standalone" else None
    if ctx.dsc:
        return f"Preparing to release MLflow from {args.dsc}"
    other = APPLICATIONS["standalone" if args.mode == "rhoai" else "rhoai"]
    if oc_get_json("deployment", name=CONTROLLER, namespace=other, ignore_not_found=True):
        raise RuntimeError(f"Another MLflow operator is installed in {other}")
    return f"Validated {args.mode} deployment in {ctx.applications}"


def _prepare_rhoai(args, ctx):
    """Bootstrap a missing RHOAI platform without reapplying an existing DSC."""
    instance = existing_dsc(args.dsc)
    if not instance:
        deploy_operator.run(
            package_name="rhods-operator",
            target_namespace="redhat-ods-operator",
            source_name=args.rhoai_source,
            channel=args.rhoai_channel,
            display_name="Red Hat OpenShift AI",
        )
        wait_for_crds.run(crd_names=[DSCI_CRD, DSC_CRD], display_name="RHOAI pre-DSC CRDs")
        ensure_dsci()
        # The platform may have created a DSC while the operator was starting.
        instance = existing_dsc(args.dsc)

    if not instance:
        apply_dsc.run(
            datasciencecluster_name=args.dsc,
            namespace=ctx.applications,
            components=["mlflowoperator"],
        )
    else:
        set_mlflow_state(instance, "Managed")
    wait_dsc.run(datasciencecluster_name=args.dsc, namespace=ctx.applications)
    return f"RHOAI DataScienceCluster {args.dsc} is ready"


@task
def prepare_operator(args, ctx):
    """Prepare RHOAI and its MLflow component or install the standalone operator."""
    if args.mode == "rhoai":
        return _prepare_rhoai(args, ctx)

    with TemporaryDirectory(prefix="forge-mlflow-") as work:
        root = Path(work)
        repo = root / "operator"
        shell.run(["git", "init", "-q", str(repo)], shell=False)
        git = ["git", "-C", str(repo)]
        shell.run(
            [*git, "fetch", "--depth=1", "--", args.operator_repo_url, args.operator_repo_ref],
            shell=False,
        )
        shell.run([*git, "checkout", "-q", "--detach", "FETCH_HEAD"], shell=False)
        sha = shell.run([*git, "rev-parse", "HEAD"], shell=False).stdout.strip()
        (ctx.src_dir / "operator-commit.txt").write_text(sha + "\n", encoding="utf-8")

        overlay = (repo / args.operator_overlay).resolve()
        if not overlay.is_relative_to(repo.resolve()) or not overlay.is_dir():
            raise ValueError(
                f"Missing or invalid operator overlay at {sha}: {args.operator_overlay}"
            )
        rendered = render_template(
            "kustomization.yaml.j2",
            context={
                "overlay": str(overlay.relative_to(root.resolve())),
                "image": args.operator_image,
                "owner": PLATFORM_OWNER,
            },
        )
        (root / "kustomization.yaml").write_text(rendered, encoding="utf-8")
        shutil.copy(Path(__file__).with_name("rbac-references.yaml"), root)
        manifests = oc("kustomize", str(root), log_stdout=False).stdout

    documents = [doc for doc in yaml.safe_load_all(manifests) if doc]
    if any(doc.get("kind") == "Secret" for doc in documents):
        raise ValueError("The standalone operator overlay must not include Secrets")
    source = ctx.src_dir / "operator.yaml"
    source.write_text(manifests, encoding="utf-8")
    if ctx.dsc:
        crd = next(
            (
                doc
                for doc in documents
                if doc["kind"] == "CustomResourceDefinition" and doc["metadata"]["name"] == CRD
            ),
            None,
        )
        if not crd:
            raise ValueError(f"Standalone overlay must include {CRD} for RHOAI handoff")
        (ctx.src_dir / "mlflow-crd.json").write_text(json.dumps(crd), encoding="utf-8")
        set_mlflow_state(ctx.dsc, "Removed")
    return f"Rendered standalone operator manifests from {sha}"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_rhoai_release(args, ctx):
    """Wait for the RHOAI controller and its terminating pods to disappear."""
    if not ctx.dsc:
        return "No RHOAI handoff required"
    return operator_removed(APPLICATIONS["rhoai"])


@task
def apply_standalone(args, ctx):
    """Take over the MLflow schema before applying the standalone overlay."""
    if args.mode != "standalone":
        return "RHOAI manages the operator"
    if ctx.dsc:
        # RHOAI can retain ownership of spec.versions after component removal.
        oc(
            "apply",
            "--server-side",
            "--force-conflicts",
            "-f",
            str(ctx.src_dir / "mlflow-crd.json"),
        )
    if not oc_get_json("namespace", name=ctx.applications, ignore_not_found=True):
        oc("create", "namespace", ctx.applications)
    oc("apply", "--server-side", "-f", str(ctx.src_dir / "operator.yaml"))
    return f"Applied standalone operator manifests in {ctx.applications}"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_operator(args, ctx):
    """Wait for the MLflow API and the current controller rollout."""
    crd = oc_get_json("crd", name=CRD, ignore_not_found=True)
    if not crd or condition_status(crd, "Established") != "True":
        return False, "Waiting for the MLflow CRD to be established"
    if not deployment_ready(CONTROLLER, ctx.applications, "manager", args.operator_image):
        return False, "Waiting for the MLflow operator"
    if args.mode == "standalone":
        check_operator_access(
            oc_get_json("deployment", name=CONTROLLER, namespace=ctx.applications)
        )
    return "MLflow operator is available"


if __name__ == "__main__":
    run.main()
