"""Deploy SeaweedFS and initialize the MLflow artifact bucket."""

import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_apply, oc_get_json
from projects.mlflow.toolbox.infra import deployment_ready
from projects.mlflow.toolbox.stack import IMAGES, manifest_dir


@entrypoint
def run(
    *,
    namespace: str,
    applications: str,
    load_host: str,
    image: str = IMAGES["seaweedfs"],
    aws_cli_image: str = IMAGES["aws_cli"],
    storage_class: str = "",
):
    """Deploy SeaweedFS and ensure the benchmark artifact bucket exists."""
    return execute_tasks(locals())


@task
def validate_parameters(args, ctx):
    """Validate images and the load-generation host before applying resources."""
    if not args.image.strip() or not args.aws_cli_image.strip():
        raise ValueError("SeaweedFS and bucket initialization images must be non-empty")
    if not args.load_host.strip():
        raise ValueError("load_host must be non-empty")
    ctx.src_dir = manifest_dir(args.artifact_dir)


@task
def apply_seaweedfs(args, ctx):
    """Apply SeaweedFS and restrict access to the S3 endpoint."""
    rendered = render_template(
        "seaweedfs.yaml.j2",
        context={
            "namespace": args.namespace,
            "applications": args.applications,
            "image": args.image,
            "load_host": args.load_host,
            "storage_class": args.storage_class,
        },
    )
    for manifest in yaml.safe_load_all(rendered):
        oc_apply(ctx.src_dir / f"seaweedfs-{manifest['kind']}.yaml", manifest)
    return f"Applied SeaweedFS with image {args.image}"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_seaweedfs(args, ctx):
    """Wait for the SeaweedFS Deployment to finish rolling out."""
    if not deployment_ready("seaweedfs", args.namespace):
        return False, "Waiting for seaweedfs"
    return "SeaweedFS is available"


@task
def create_bucket(args, ctx):
    """Recreate the initialization Job to ensure the artifact bucket exists."""
    manifest = yaml.safe_load(
        render_template(
            "bucket.yaml.j2",
            context={
                "namespace": args.namespace,
                "image": args.aws_cli_image,
                "load_host": args.load_host,
            },
        )
    )
    oc("delete", "job/seaweedfs-init", "-n", args.namespace, "--ignore-not-found")
    oc_apply(ctx.src_dir / "bucket.yaml", manifest)
    return "Started the SeaweedFS bucket Job"


@retry(attempts=32, delay=5, backoff=1.0)
@task
def wait_for_bucket(args, ctx):
    """Fail immediately if the bucket Job reports a terminal failure."""
    job = oc_get_json("job", name="seaweedfs-init", namespace=args.namespace)
    if condition_status(job, "Failed") == "True":
        raise RuntimeError(f"Job seaweedfs-init failed in {args.namespace}")
    if condition_status(job, "Complete") != "True":
        return False, "Waiting for the SeaweedFS bucket Job"
    return "Artifact bucket is ready"
