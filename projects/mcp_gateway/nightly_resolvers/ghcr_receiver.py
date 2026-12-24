"""Select the newest MCP Gateway commit with a published GHCR image."""

from projects.core.nightly.base_receiver import ResolvedImage
from projects.core.nightly.resolvers.ghcr_receiver import GHCRReceiver
from projects.core.nightly.resolvers.github_commit_receiver import github_api


class MCPGatewayReceiver(GHCRReceiver):
    def candidate_tags(self):
        for commit in github_api(self.receiver_config["github_repo"], "commits", per_page=20):
            yield f"sha-{commit['sha']}"

    def build_result(self, tag: str, digest: str) -> ResolvedImage:
        # The deployment builds its own sha- tag from infrastructure.mcp_gateway_version.
        return ResolvedImage(tag.removeprefix("sha-"))
