from unittest.mock import patch

from projects.mlflow.nightly_resolvers.github_commit_receiver import GitHubCommitReceiver


def test_github_commit_receiver_pins_source_ref():
    commit = "a" * 40

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return f'{{"sha":"{commit}"}}'.encode()

    receiver = GitHubCommitReceiver({"repo": "mlflow/mlflow", "branch": "master"})
    with patch(
        "projects.mlflow.nightly_resolvers.github_commit_receiver.urllib.request.urlopen",
        return_value=Response(),
    ) as urlopen:
        resolved = receiver.resolve()

    assert resolved.version == commit
    assert resolved.overrides == {"platform.upstream_ref": commit}
    assert urlopen.call_args.args[0].full_url.endswith("/repos/mlflow/mlflow/commits/master")
