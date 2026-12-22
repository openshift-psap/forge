"""Resolve a Quay catalog tag without deploying RHOAI or contacting a cluster."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

import requests

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.log import logger
from projects.core.dsl.utils import write_yaml
from projects.core.dsl.utils.registry import QUAY, registry_session, validated_digest

# A session belongs to one invocation. Keep its bearer token out of DSL args,
# task context, restart scripts and generated artifacts.
_session: ContextVar[requests.Session] = ContextVar("quay_session")


@entrypoint
def run(*, repository: str, tag: str, product_version_prefix: str, pull_secret_path: str):
    """Resolve a catalog image and its product version.

    Usage: ./bin/run_toolbox rhoai resolve-catalog-image --help

    Args:
        repository: Repository path on quay.io, without the registry hostname.
        tag: Catalog tag to resolve.
        product_version_prefix: Expected version prefix for labels and timestamp fallback.
        pull_secret_path: Path to the mounted RHOAI catalog basic auth file.
    """
    with _quay_session():
        return execute_tasks(locals())


@contextmanager
def _quay_session():
    with registry_session() as session:
        token = _session.set(session)
        try:
            yield
        finally:
            _session.reset(token)


def _get(operation: str, url: str, **kwargs) -> requests.Response:
    # Log the original registry URL only. Redirects can contain signed URLs.
    logger.info("Quay %s: GET %s", operation, url)
    try:
        response = _session.get().get(url, timeout=30, **kwargs)
    except requests.RequestException as exc:
        raise RuntimeError(f"Quay {operation} failed ({type(exc).__name__})") from None
    if not response.ok:
        raise RuntimeError(f"Quay {operation} failed (HTTP {response.status_code})")
    logger.info("Quay %s succeeded (HTTP %d)", operation, response.status_code)
    return response


@task
def write_query(args, ctx):
    """Record the resolve query; the credentials never leave their file."""
    query_file = args.artifact_dir / "src" / "query.yaml"
    write_yaml(
        query_file,
        {
            "query": {
                "registry": f"https://{QUAY.host}",
                "repository": args.repository,
                "tag": args.tag,
                "product_version_prefix": args.product_version_prefix,
                "pull_secret_path": args.pull_secret_path,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        },
    )
    return f"Resolve query recorded in {query_file}"


@task
def authenticate(args, ctx):
    """Authenticate to Quay with the mounted catalog pull secret."""
    path = args.pull_secret_path
    logger.info("Reading Quay credentials from %s", path)
    logger.info("Strip surrounding whitespace and split username:password at the first colon")
    username, _, password = Path(path).read_text(encoding="utf-8").strip().partition(":")
    if not username or not password:
        raise ValueError("Expected non-empty username and password in the catalog pull secret")

    logger.info("Quay authentication: GET https://%s%s", QUAY.host, QUAY.token_path)
    QUAY.authenticate(_session.get(), args.repository, auth=(username, password))


@task
def resolve_tag(args, ctx):
    """Pin the catalog tag to the top-level image or index digest."""
    ctx.base_url = f"https://{QUAY.host}/v2/{args.repository}"
    manifest = QUAY.manifest(_session.get(), args.repository, args.tag)
    ctx.digest = validated_digest(manifest.headers.get("Docker-Content-Digest", ""))
    ctx.image = QUAY.pinned_image(args.repository, ctx.digest)
    descriptor = manifest.json()
    if "manifests" not in descriptor:
        ctx.config_digest = validated_digest(descriptor["config"]["digest"])
        ctx.platform_digest = None
        return ctx.image

    for item in descriptor["manifests"]:
        platform = item.get("platform", {})
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            ctx.platform_digest = validated_digest(item["digest"])
            return ctx.image
    raise ValueError("The Quay catalog index has no linux/amd64 manifest")


@task
def resolve_platform_manifest(args, ctx):
    """Read the linux/amd64 manifest for a multi-architecture catalog."""
    if ctx.platform_digest is None:
        return "Single-platform image, using the tag manifest directly"

    manifest = QUAY.manifest(_session.get(), args.repository, ctx.platform_digest)
    ctx.config_digest = validated_digest(manifest.json()["config"]["digest"])


@task
def resolve_product_version(args, ctx):
    """Read the product version label or use the image creation time in UTC."""
    image_config = _get("image configuration download", f"{ctx.base_url}/blobs/{ctx.config_digest}")
    ctx.product_version = _product_version(image_config.json(), args.product_version_prefix)
    return f"Resolved catalog image {ctx.image} ({ctx.product_version})"


@task
def write_status(args, ctx):
    """Record the resolve answer, so it is readable without the logs."""
    status_file = args.artifact_dir / "artifacts" / "status.yaml"
    write_yaml(
        status_file,
        {
            "status": {
                "base_url": ctx.base_url,
                "digest": ctx.digest,
                "image": ctx.image,
                "platform_digest": ctx.platform_digest,
                "config_digest": ctx.config_digest,
                "product_version": ctx.product_version,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        },
    )
    return f"Resolve status recorded in {status_file}"


def _product_version(image_config: dict, prefix: str) -> str:
    labels = (image_config.get("config") or {}).get("Labels") or {}
    for key in ("org.opencontainers.image.version", "version"):
        value = labels.get(key)
        if isinstance(value, str) and value.startswith(f"{prefix}."):
            return value

    created = datetime.fromisoformat(image_config["created"])
    if created.tzinfo is None:
        raise ValueError("Quay catalog image creation timestamp has no timezone")
    timestamp = created.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds")
    return f"{prefix}.{timestamp}"


if __name__ == "__main__":
    run.main()
