from unittest.mock import Mock, patch

from projects.mlflow.nightly_resolvers.ghcr_release_receiver import GHCRReleaseReceiver


def test_newest_published_stable_release():
    receiver = GHCRReleaseReceiver(
        {"github_repo": "mlflow/mlflow", "repository": "mlflow/mlflow", "tag_suffix": "-full"}
    )
    digest = "sha256:" + "d" * 64
    releases = [
        {"tag_name": "v5", "draft": True},
        {"tag_name": "v4", "prerelease": True},
        {"tag_name": "v3"},
        {"tag_name": "v2"},
        {"tag_name": "v1"},
    ]
    with patch("requests.Session.get") as get, patch("requests.Session.head") as head:
        get.return_value.json.side_effect = [{"token": "fixture-token"}, releases]
        head.side_effect = [
            Mock(status_code=404),
            Mock(status_code=200, headers={"Docker-Content-Digest": digest}),
        ]
        result = receiver.resolve()
    assert [call.args[0].split("/")[-1] for call in head.call_args_list] == ["v3-full", "v2-full"]
    assert result.version == "v2"
    assert result.overrides == {"images.mlflow": f"ghcr.io/mlflow/mlflow@{digest}"}
