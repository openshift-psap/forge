from unittest.mock import patch

from projects.core.nightly.resolvers.github_commit_receiver import GitHubCommitReceiver


def test_github_commit_receiver_pins_source_ref():
    commit = "a" * 40
    receiver = GitHubCommitReceiver(
        {"github_repo": "mlflow/mlflow", "branch": "master", "ref_key": "platform.upstream_ref"}
    )
    with patch("requests.Session.get") as get:
        get.return_value.json.return_value = {"sha": commit}
        resolved = receiver.resolve()

    assert resolved.version == commit
    assert resolved.overrides == {"platform.upstream_ref": commit}
    assert get.call_args.args[0].endswith("/repos/mlflow/mlflow/commits/master")
