import json
from unittest.mock import patch

import pytest

from projects.mlflow.nightly_resolvers.quay_image_receiver import QuayImageDigestReceiver


class Response:
    def __init__(self, *, body=b"", headers=None):
        self.body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.body


def test_quay_receiver_resolves_tag_to_digest_and_pins_only_mlflow_image():
    digest = "sha256:" + "a" * 64
    receiver = QuayImageDigestReceiver({"repository": "opendatahub/mlflow", "tag": "odh-stable"})
    responses = [
        Response(body=json.dumps({"token": "registry-token"}).encode()),
        Response(headers={"Docker-Content-Digest": digest}),
    ]

    with patch(
        "projects.mlflow.nightly_resolvers.quay_image_receiver.urllib.request.urlopen",
        side_effect=responses,
    ) as urlopen:
        resolved = receiver.resolve()

    assert resolved.version == digest
    assert resolved.overrides == {"images.mlflow": f"quay.io/opendatahub/mlflow@{digest}"}
    manifest_request = urlopen.call_args_list[1].args[0]
    assert manifest_request.method == "HEAD"
    assert manifest_request.full_url.endswith("/manifests/odh-stable")
    assert manifest_request.get_header("Authorization") == "Bearer registry-token"


def test_quay_receiver_rejects_missing_or_invalid_manifest_digest():
    receiver = QuayImageDigestReceiver({"repository": "opendatahub/mlflow", "tag": "odh-stable"})
    responses = [
        Response(body=b'{"token":"registry-token"}'),
        Response(headers={"Docker-Content-Digest": "sha256:bad"}),
    ]
    with (
        patch(
            "projects.mlflow.nightly_resolvers.quay_image_receiver.urllib.request.urlopen",
            side_effect=responses,
        ),
        pytest.raises(ValueError, match="valid SHA-256 manifest digest"),
    ):
        receiver.resolve()
