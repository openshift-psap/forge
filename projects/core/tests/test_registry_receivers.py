"""Exercise the actual nightly class paths with fixture registry responses."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
import yaml

from projects.core.nightly.base_receiver import ResolvedImage
from projects.core.nightly.handler import _resolve_class
from projects.core.nightly.resolvers.ghcr_receiver import GHCRReceiver
from projects.core.nightly.resolvers.quay_receiver import QuayReceiver

DIGEST = "sha256:" + "a" * 64


def configured_receiver(project, source):
    path = Path(__file__).parents[2] / project / "orchestration/config.d/nightly.yaml"
    receiver = yaml.safe_load(path.read_text())["sources"][source]["receiver"]
    return _resolve_class(receiver["class"])(receiver)


def response(payload=None, status=200):
    result = Mock(status_code=status, ok=status < 400, headers={"Docker-Content-Digest": DIGEST})
    result.json.return_value = payload
    return result


@pytest.fixture
def registry():
    with (
        patch("requests.Session.get", autospec=True) as get,
        patch("requests.Session.head", autospec=True) as head,
    ):
        get.return_value = response({"token": "fixture-token"})
        head.return_value = response()
        yield get, head


@pytest.mark.parametrize(
    ("receiver", "host", "token_path"),
    [
        (GHCRReceiver, "ghcr.io", "/token"),
        (QuayReceiver, "quay.io", "/v2/auth"),
    ],
)
def test_default_tag_and_pinned_image(registry, receiver, host, token_path):
    get, head = registry
    resolved = receiver({"repository": "org/server", "image_key": "images.server"}).resolve()
    assert get.call_args.args[1] == f"https://{host}{token_path}"
    assert get.call_args.kwargs["params"] == {
        "service": host,
        "scope": "repository:org/server:pull",
    }
    session, url = head.call_args.args
    assert url == f"https://{host}/v2/org/server/manifests/latest"
    assert session.headers["Authorization"] == "Bearer fixture-token"
    assert resolved == ResolvedImage(DIGEST, {"images.server": f"{host}/org/server@{DIGEST}"})


def test_mlflow_midstream(registry):
    _, head = registry
    result = configured_receiver("mlflow", "midstream").resolve()
    assert head.call_args.args[1].endswith("/manifests/odh-stable")
    assert result == ResolvedImage(
        DIGEST, {"images.mlflow": f"quay.io/opendatahub/mlflow@{DIGEST}"}
    )


def test_mlflow_upstream(registry):
    get, head = registry
    sha = "b" * 40
    get.return_value = response({"sha": sha})
    assert configured_receiver("mlflow", "upstream").resolve() == ResolvedImage(
        sha, {"platform.upstream_ref": sha}
    )
    head.assert_not_called()


def test_gateway_skips_unpublished_commit(registry):
    get, head = registry
    recent, published = "b" * 40, "c" * 40
    get.side_effect = [
        response({"access_token": "fixture-token"}),
        response([{"sha": recent}, {"sha": published}]),
    ]
    head.side_effect = [response(status=404), response()]
    assert configured_receiver("mcp_gateway", "ghcr").resolve() == ResolvedImage(published)
    assert [call.args[1] for call in head.call_args_list] == [
        f"https://ghcr.io/v2/kuadrant/mcp-gateway/manifests/sha-{sha}"
        for sha in (recent, published)
    ]
    assert "Authorization" not in get.call_args.args[0].headers


@pytest.mark.parametrize("project", ["ag_praxis", "llm_d", "skeleton"])
def test_catalog_config(project):
    receiver = configured_receiver(project, "quay")
    with (
        patch("projects.rhoai.nightly_resolvers.catalog_receiver.resolve_catalog_image") as resolve,
        patch("projects.rhoai.nightly_resolvers.catalog_receiver.custom_catalog_pull_secret_path"),
        patch("projects.rhoai.nightly_resolvers.catalog_receiver.config"),
    ):
        resolve.return_value = Mock(
            digest=DIGEST, image=f"quay.io/org/catalog@{DIGEST}", product_version="RHOAI.123"
        )
        result = receiver.resolve()
    assert resolve.call_args.kwargs["tag"] == "rhoai-3.7-nightly"
    assert result == ResolvedImage(
        DIGEST,
        {
            "platform.rhoai.custom_catalog.image": resolve.return_value.image,
            "cpt.kpi.labels.product_version": "RHOAI.123",
        },
    )


@pytest.mark.parametrize("status", [401, 403, 500])
def test_registry_errors_do_not_select_older_images(registry, status):
    get, head = registry
    get.side_effect = [
        response({"token": "fixture-token"}),
        response([{"sha": "a" * 40}, {"sha": "b" * 40}]),
    ]
    head.return_value = response(status=status)
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        configured_receiver("mcp_gateway", "ghcr").resolve()
    assert head.call_count == 1


def test_no_matching_image(registry):
    _, head = registry
    head.return_value = response(status=404)
    with pytest.raises(RuntimeError, match="No matching image"):
        configured_receiver("mlflow", "midstream").resolve()


@pytest.mark.parametrize("headers", [{}, {"Docker-Content-Digest": "sha256:bad"}])
def test_invalid_digest(registry, headers):
    _, head = registry
    head.return_value.headers = headers
    with pytest.raises(ValueError, match="valid SHA-256 digest"):
        configured_receiver("mlflow", "midstream").resolve()


def test_transport_error(registry):
    _, head = registry
    head.side_effect = requests.ConnectionError("private-redirect")
    with pytest.raises(RuntimeError, match="ConnectionError") as error:
        configured_receiver("mlflow", "midstream").resolve()
    assert "private-redirect" not in str(error.value)


def test_ghcr_retries_unsupported_head_with_get(registry):
    get, head = registry
    head.return_value = response(status=405)
    get.side_effect = [response({"token": "fixture-token"}), response()]
    receiver = GHCRReceiver({"repository": "org/server", "image_key": "images.server"})
    assert receiver.resolve().version == DIGEST
    assert get.call_args.args == head.call_args.args
    assert get.call_args.kwargs["headers"] == head.call_args.kwargs["headers"]


def test_get_fallback_skips_missing_candidate(registry):
    get, head = registry
    head.return_value = response(status=405)
    get.side_effect = [response({"token": "fixture-token"}), response(status=404)]
    with pytest.raises(RuntimeError, match="No matching image"):
        configured_receiver("mlflow", "midstream").resolve()


def test_missing_token_stops_before_manifest_lookup(registry):
    get, head = registry
    get.return_value = response({})
    with pytest.raises(ValueError, match="did not return a registry token"):
        configured_receiver("mlflow", "midstream").resolve()
    head.assert_not_called()
