from pathlib import Path
from unittest.mock import Mock

import pytest

from projects.core.library import vault
from projects.core.notifications import send as notifications


@pytest.fixture
def notification_vault(tmp_path, monkeypatch):
    mount = tmp_path / "notification-vault"
    mount.mkdir()
    (mount / "topsail-bot.private-key.pem").write_text("synthetic-key-placeholder")
    (mount / "topsail-bot.clientid").write_text("synthetic-client-id\n")
    (mount / "topsail-bot.slack-token").write_text("synthetic-slack-placeholder")
    monkeypatch.setenv("PSAP_FORGE_NOTIFICATIONS_SECRET_PATH", str(mount))
    monkeypatch.setattr(vault.env, "FORGE_HOME", Path(__file__).resolve().parents[3])
    monkeypatch.setattr(vault.env, "running_inside_fournos", lambda: True)
    monkeypatch.setattr(vault, "_vault_manager", None)
    monkeypatch.setattr(vault, "_strict_validation_enabled", True)
    vault.init(optional_vaults=["psap-forge-notifications"])
    return vault.get_vault_manager().get_vault("psap-forge-notifications")


@pytest.fixture
def github_operations(monkeypatch):
    def authenticate(pem_file, client_id, org, repo):
        # Exercise the file read without signing a JWT or contacting GitHub.
        assert pem_file.read_text() == "synthetic-key-placeholder"
        assert client_id == "synthetic-client-id"
        return "synthetic-token"

    authenticate_mock = Mock(side_effect=authenticate)
    send_mock = Mock(return_value=Mock(ok=True))
    monkeypatch.setattr(notifications.github_api, "get_user_token", authenticate_mock)
    monkeypatch.setattr(notifications.github_api, "send_notification", send_mock)
    monkeypatch.setenv("JOB_TYPE", "presubmit")
    monkeypatch.setenv("PULL_NUMBER", "151")
    monkeypatch.setenv("REPO_OWNER", "openshift-psap")
    monkeypatch.setenv("REPO_NAME", "inference-playbooks")
    return authenticate_mock, send_mock


def test_notification_uses_canonical_vault_key(notification_vault, github_operations):
    assert vault.get_vault_manager().validate_vault(notification_vault.name)
    pem_file, client_id = notifications.get_github_secrets(notification_vault)
    assert pem_file == notification_vault.secret_dir / "topsail-bot.private-key.pem"
    assert client_id == "synthetic-client-id"
    assert not (notification_vault.secret_dir / "topsail-bot.2024-09-18.private-key.pem").exists()

    assert notifications.send_notification(
        "completion message", notification_vault=notification_vault.name
    )
    authenticate_mock, send_mock = github_operations
    authenticate_mock.assert_called_once_with(
        pem_file, client_id, "openshift-psap", "inference-playbooks"
    )
    send_mock.assert_called_once_with(
        "openshift-psap", "inference-playbooks", "synthetic-token", "151", "completion message"
    )


@pytest.mark.parametrize("missing_file", ["topsail-bot.private-key.pem", "topsail-bot.clientid"])
def test_notification_missing_credentials_still_fail(
    notification_vault, github_operations, missing_file, caplog
):
    missing_path = notification_vault.secret_dir / missing_file
    missing_path.unlink()
    assert not vault.get_vault_manager().validate_vault(notification_vault.name)
    assert f"missing content '{missing_file}'" in caplog.text

    with pytest.raises(FileNotFoundError) as exc_info:
        notifications.send_notification(
            "completion message", notification_vault=notification_vault.name
        )
    assert exc_info.value.filename == str(missing_path)
    _, send_mock = github_operations
    send_mock.assert_not_called()


def test_send_notification_skips_github_without_pull_number(monkeypatch):
    monkeypatch.delenv("PULL_NUMBER", raising=False)
    monkeypatch.setattr(
        notifications.vault_lib,
        "get_vault_manager",
        lambda: pytest.fail("non-PR notifications should not load the vault"),
    )

    assert (
        notifications.send_notification(
            "completion message",
            github=True,
            notification_vault="notifications",
        )
        is True
    )
