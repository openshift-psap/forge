"""Resolve a Quay catalog tag without deploying RHOAI or contacting a cluster."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

import requests

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.log import logger
from projects.core.dsl.utils import write_yaml
from projects.core.library.oci_registry import (
    get_manifest,
    get_pull_token,
    platform_digests,
    registry_get,
    registry_session,
    validate_sha256_digest,
)

# A session belongs to one invocation. Keep its bearer token out of DSL args,
# task context, restart scripts and generated artifacts.
_session: ContextVar[requests.Session] = ContextVar("quay_session")

QUAY = "https://quay.io"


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


@task
def write_query(args, ctx):
    """Record the resolve query; the credentials never leave their file."""
    query_file = args.artifact_dir / "src" / "query.yaml"
    write_yaml(
        query_file,
        {
            "query": {
                "registry": QUAY,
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

    scope = f"repository:{args.repository}:pull"
    logger.info("Using HTTP Basic authentication with service=quay.io and scope=%s", scope)
    session = _session.get()
    token = get_pull_token(
        session,
        f"{QUAY}/v2/auth",
        service="quay.io",
        repository=args.repository,
        auth=(username, password),
    )
    session.headers["Authorization"] = f"Bearer {token}"


@task
def resolve_tag(args, ctx):
    """Pin the catalog tag to the top-level image or index digest."""
    ctx.base_url = f"{QUAY}/v2/{args.repository}"
    manifest = get_manifest(_session.get(), ctx.base_url, args.tag, operation="tag manifest")
    ctx.digest = validate_sha256_digest(manifest.headers.get("Docker-Content-Digest"))
    ctx.image = f"quay.io/{args.repository}@{ctx.digest}"
    descriptor = manifest.json()
    if "manifests" not in descriptor:
        ctx.config_digest = validate_sha256_digest(descriptor["config"]["digest"])
        ctx.platform_digest = None
        return ctx.image

    try:
        digest = next(platform_digests(descriptor, os="linux", architecture="amd64"))
    except StopIteration:
        raise ValueError("The Quay catalog index has no linux/amd64 manifest") from None
    ctx.platform_digest = validate_sha256_digest(digest)
    return ctx.image


@task
def resolve_platform_manifest(args, ctx):
    """Read the linux/amd64 manifest for a multi-architecture catalog."""
    if ctx.platform_digest is None:
        return "Single-platform image, using the tag manifest directly"

    manifest = get_manifest(
        _session.get(), ctx.base_url, ctx.platform_digest, operation="platform manifest"
    )
    ctx.config_digest = validate_sha256_digest(manifest.json()["config"]["digest"])


@task
def resolve_product_version(args, ctx):
    """Read the product version label or use the image creation time in UTC."""
    image_config = registry_get(
        _session.get(), "image configuration download", f"{ctx.base_url}/blobs/{ctx.config_digest}"
    )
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
