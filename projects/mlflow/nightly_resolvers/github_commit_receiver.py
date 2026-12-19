"""Resolve the current commit of an upstream MLflow Git branch."""

from __future__ import annotations

import json
import urllib.request

from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage


class GitHubCommitReceiver(ImageReceiver):
    """Return a GitHub branch head and pin the child test to that commit."""

    def resolve(self) -> ResolvedImage:
        repo = self.receiver_config["repo"]
        branch = self.receiver_config.get("branch", "master")
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/commits/{branch}",
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "FORGE-MLflow-nightly",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read())
        commit = result.get("sha")
        if not isinstance(commit, str) or len(commit) != 40:
            raise ValueError(f"GitHub returned an invalid commit SHA for {repo}@{branch}")
        return ResolvedImage(
            version=commit,
            overrides={"platform.upstream_ref": commit},
        )

    def get_latest_version(self) -> str:
        return self.resolve().version
