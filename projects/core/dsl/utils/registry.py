"""OCI registry operations shared by nightly receivers and catalog toolbox tasks."""

import re
from dataclasses import dataclass
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def validated_digest(digest: str) -> str:
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Registry did not return a valid SHA-256 manifest digest")
    return digest


def registry_session() -> requests.Session:
    session = requests.Session()
    retries = Retry(
        total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), raise_on_status=False
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


@dataclass(frozen=True)
class Registry:
    host: str
    token_path: str

    def authenticate(
        self, session: requests.Session, repository: str, auth: tuple[str, str] | None = None
    ) -> None:
        try:
            response = session.get(
                f"https://{self.host}{self.token_path}",
                params={"service": self.host, "scope": f"repository:{repository}:pull"},
                auth=auth,
                timeout=30,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"{self.host} authentication failed ({type(exc).__name__})"
            ) from None
        if not response.ok:
            raise RuntimeError(f"{self.host} authentication failed (HTTP {response.status_code})")
        payload = response.json()
        token = payload.get("token") or payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise ValueError(f"{self.host} did not return a registry token")
        session.headers["Authorization"] = f"Bearer {token}"

    def manifest(
        self, session: requests.Session, repository: str, reference: str, *, head_only: bool = False
    ) -> requests.Response | None:
        """A missing tag is skippable only during a HEAD candidate lookup."""
        url = f"https://{self.host}/v2/{repository}/manifests/{quote(reference, safe=':')}"
        headers = {"Accept": MANIFEST_TYPES}
        try:
            request = session.head if head_only else session.get
            response = request(url, headers=headers, timeout=30, allow_redirects=True)
            # Some GHCR manifest endpoints only support GET.
            if head_only and response.status_code == 405:
                response = session.get(url, headers=headers, timeout=30)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"{self.host} manifest lookup failed ({type(exc).__name__})"
            ) from None
        if head_only and response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RuntimeError(f"{self.host} manifest lookup failed (HTTP {response.status_code})")
        return response

    def pinned_image(self, repository: str, digest: str) -> str:
        return f"{self.host}/{repository}@{digest}"


QUAY = Registry("quay.io", "/v2/auth")
GHCR = Registry("ghcr.io", "/token")
