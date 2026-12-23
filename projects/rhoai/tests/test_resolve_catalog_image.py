import importlib
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
import yaml

from projects.core.dsl import get_script_manager
from projects.core.dsl.runtime import TaskExecutionError
from projects.core.library import env
from projects.rhoai.toolbox.resolve_catalog_image import main

DIGEST = "sha256:" + "a" * 64
PLATFORM = "sha256:" + "b" * 64
CONFIG = "sha256:" + "c" * 64


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    # Core tests reset the DSL registry after module collection.
    source = str(Path(main.__file__).relative_to(env.FORGE_HOME))
    if not get_script_manager().get_tasks_from_file(source):
        importlib.reload(main)
    path = tmp_path / "rhoai_rc.secret"
    path.write_text("fixture+robot:fixture-password:with-colon\n")
    artifacts = tmp_path / "artifacts"
    get = Mock()
    monkeypatch.setattr(requests.Session, "get", get)
    with patch.dict(os.environ, {}, clear=True), env.TempArtifactDir(artifacts):
        yield (
            get,
            dict(
                repository="org/catalog",
                tag="nightly",
                product_version_prefix="RHOAI",
                pull_secret_path=str(path),
            ),
        )
    output = b"".join(file.read_bytes() for file in artifacts.rglob("*") if file.is_file())
    for marker in (b"fixture+robot", b"fixture-password", b"fixture-bearer", b"private-redirect"):
        assert marker not in output
    assert str(path).encode() in output
    assert b"first colon" in output
    assert b"GET https://quay.io/v2/auth" in output


def response(payload):
    result = Mock(ok=True, status_code=200, headers={"Docker-Content-Digest": DIGEST})
    result.json.return_value = payload
    return result


def test_multiarch_catalog(catalog):
    get, args = catalog
    get.side_effect = [
        response({"token": "fixture-bearer"}),
        response(
            {
                "manifests": [
                    {"platform": {"os": "linux", "architecture": "amd64"}, "digest": PLATFORM}
                ]
            }
        ),
        response({"config": {"digest": CONFIG}}),
        response({"created": "2026-12-01T02:00:00+02:00"}),
    ]
    result = main.run(**args)
    assert get.call_args_list[0].kwargs["auth"] == ("fixture+robot", "fixture-password:with-colon")
    task_log = (result.artifact_dir / "task.log").read_text()
    for name in (
        "write_query",
        "authenticate",
        "resolve_tag",
        "resolve_platform_manifest",
        "resolve_product_version",
        "write_status",
    ):
        assert f"TASK: {name} :" in task_log
    assert result.image == f"quay.io/org/catalog@{DIGEST}"
    assert result.digest == DIGEST
    assert result.product_version == "RHOAI.2026-12-01T00:00:00"
    assert get.call_args_list[2].args[0].endswith(PLATFORM)
    assert get.call_args_list[3].args[0].endswith(CONFIG)

    query = yaml.safe_load((result.artifact_dir / "src" / "query.yaml").read_text())["query"]
    assert query["registry"] == "https://quay.io"
    assert query["repository"] == "org/catalog"
    assert query["tag"] == "nightly"
    assert query["product_version_prefix"] == "RHOAI"
    assert query["pull_secret_path"] == args["pull_secret_path"]

    status = yaml.safe_load((result.artifact_dir / "artifacts" / "status.yaml").read_text())[
        "status"
    ]
    assert status["base_url"] == "https://quay.io/v2/org/catalog"
    assert status["digest"] == DIGEST
    assert status["image"] == f"quay.io/org/catalog@{DIGEST}"
    assert status["platform_digest"] == PLATFORM
    assert status["config_digest"] == CONFIG
    assert status["product_version"] == "RHOAI.2026-12-01T00:00:00"


def test_unauthorized(catalog):
    get, args = catalog
    get.return_value = Mock(ok=False, status_code=401, text="private-redirect")
    with pytest.raises(TaskExecutionError, match="authentication failed .*401") as error:
        main.run(**args)
    assert error.value.task_name == "authenticate"
    assert get.call_count == 1
    # The query is recorded before authentication, so it survives the failure.
    query_files = list(env.ARTIFACT_DIR.glob("*/src/query.yaml"))
    assert len(query_files) == 1
    assert "org/catalog" in query_files[0].read_text()


def test_single_platform_status(catalog):
    get, args = catalog
    get.side_effect = [
        response({"token": "fixture-bearer"}),
        response({"config": {"digest": CONFIG}}),
        response({"config": {"Labels": {"org.opencontainers.image.version": "RHOAI.123"}}}),
    ]
    result = main.run(**args)
    status = yaml.safe_load((result.artifact_dir / "artifacts" / "status.yaml").read_text())[
        "status"
    ]
    assert status["platform_digest"] is None
    assert status["product_version"] == "RHOAI.123"


def test_transport_error_redacts_redirect(catalog):
    get, args = catalog
    get.side_effect = requests.ConnectionError("https://example.invalid/?private-redirect")
    with pytest.raises(TaskExecutionError, match="ConnectionError"):
        main.run(**args)


def test_nightly_receiver_preserves_catalog_overrides(catalog, monkeypatch):
    from projects.rhoai.nightly_resolvers import catalog_receiver

    get, args = catalog
    path = Path(args.pop("pull_secret_path"))
    monkeypatch.setattr(catalog_receiver.config, "project", Mock())
    monkeypatch.setattr(catalog_receiver, "custom_catalog_pull_secret_path", lambda _: path)
    get.side_effect = [
        response({"token": "fixture-bearer"}),
        response({"config": {"digest": CONFIG}}),
        response({"config": {"Labels": {"org.opencontainers.image.version": "RHOAI.123"}}}),
    ]
    result = catalog_receiver.QuayCatalogReceiver(args).resolve()
    assert result.version == DIGEST
    assert result.overrides == {
        "platform.rhoai.custom_catalog.image": f"quay.io/org/catalog@{DIGEST}",
        "cpt.kpi.labels.product_version": "RHOAI.123",
    }
