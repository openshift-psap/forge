"""Read pull tokens and image manifests from OCI registries."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from projects.core.dsl.log import logger

_MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def registry_session() -> requests.Session:
    session = requests.Session()
    retries = Retry(
        total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), raise_on_status=False
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def registry_get(
    session: requests.Session, operation: str, url: str, **kwargs
) -> requests.Response:
    """Fetch a registry resource without logging credentials or redirect URLs."""
    logger.info("Registry %s: GET %s", operation, url)
    try:
        response = session.get(url, timeout=30, **kwargs)
    except requests.RequestException as exc:
        raise RuntimeError(f"Registry {operation} failed ({type(exc).__name__})") from None
    if not response.ok:
        raise RuntimeError(f"Registry {operation} failed (HTTP {response.status_code})")
    logger.info("Registry %s succeeded (HTTP %d)", operation, response.status_code)
    return response


def get_pull_token(
    session: requests.Session,
    token_url: str,
    *,
    service: str,
    repository: str,
    auth: tuple[str, str] | None = None,
) -> str:
    response = registry_get(
        session,
        "authentication",
        token_url,
        params={"service": service, "scope": f"repository:{repository}:pull"},
        auth=auth,
    )
    payload = response.json()
    token = payload.get("token") or payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError(f"{service} did not return a registry token")
    return token


def _manifest_url(repository_url: str, reference: str) -> str:
    return f"{repository_url}/manifests/{quote(reference, safe=':')}"


def get_manifest(
    session: requests.Session, repository_url: str, reference: str, *, operation: str
) -> requests.Response:
    return registry_get(
        session,
        operation,
        _manifest_url(repository_url, reference),
        headers={"Accept": _MANIFEST_TYPES},
    )


def platform_digests(manifest: dict, *, os: str, architecture: str) -> Iterator[str]:
    """Yield matching image digests in the order listed by the registry."""
    for item in manifest["manifests"]:
        platform = item.get("platform", {})
        if platform.get("os") == os and platform.get("architecture") == architecture:
            yield item["digest"]


def validate_sha256_digest(digest: str | None) -> str:
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Registry did not return a valid SHA-256 digest")
    return digest


@dataclass(frozen=True)
class Registry:
    host: str
    token_path: str

    def authenticate(self, session: requests.Session, repository: str) -> None:
        token = get_pull_token(
            session,
            f"https://{self.host}{self.token_path}",
            service=self.host,
            repository=repository,
        )
        session.headers["Authorization"] = f"Bearer {token}"

    def candidate_digest(self, session: requests.Session, repository: str, tag: str) -> str | None:
        """Only a missing candidate tag permits trying the next image."""
        url = _manifest_url(f"https://{self.host}/v2/{repository}", tag)
        headers = {"Accept": _MANIFEST_TYPES}
        try:
            response = session.head(url, headers=headers, timeout=30, allow_redirects=True)
            # Some GHCR manifest endpoints only support GET.
            if response.status_code == 405:
                response = session.get(url, headers=headers, timeout=30)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"{self.host} manifest lookup failed ({type(exc).__name__})"
            ) from None
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RuntimeError(f"{self.host} manifest lookup failed (HTTP {response.status_code})")
        return validate_sha256_digest(response.headers.get("Docker-Content-Digest"))

    def pinned_image(self, repository: str, digest: str) -> str:
        return f"{self.host}/{repository}@{digest}"


QUAY = Registry("quay.io", "/v2/auth")
GHCR = Registry("ghcr.io", "/token")
