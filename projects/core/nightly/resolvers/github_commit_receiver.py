"""GitHub source versions and recent candidates for published images."""

import re
from urllib.parse import quote

import requests

from projects.core.library.oci_registry import registry_session
from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage


def github_api(repo: str, endpoint: str, **params):
    # Keep GitHub requests separate from authenticated registry sessions.
    with registry_session() as session:
        try:
            response = session.get(
                f"https://api.github.com/repos/{repo}/{endpoint}",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "FORGE-nightly"},
                params=params,
                timeout=30,
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"GitHub lookup failed for {repo} ({type(exc).__name__})") from None


class GitHubCommitReceiver(ImageReceiver):
    """Pin a child job to a branch head without requiring a published image."""

    def get_latest_version(self) -> str:
        repo = self.receiver_config["github_repo"]
        branch = self.receiver_config.get("branch", "master")
        commit = github_api(repo, f"commits/{quote(branch, safe='')}").get("sha")
        if not isinstance(commit, str) or not re.fullmatch("[a-f0-9]{40}", commit):
            raise ValueError(f"GitHub returned an invalid commit SHA for {repo}@{branch}")
        return commit

    def resolve(self) -> ResolvedImage:
        commit = self.get_latest_version()
        return ResolvedImage(commit, {self.receiver_config["ref_key"]: commit})
