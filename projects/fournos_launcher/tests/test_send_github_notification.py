"""Tests for the fournos_launcher completion notification message."""

import types
from pathlib import Path

from projects.core.library import ci as ci_lib
from projects.core.library import config, env
from projects.fournos_launcher.orchestration import submit as submit_module
from projects.fournos_launcher.orchestration.submit import (
    _format_operational_notifications,
    _notification_warning_exit_status,
    send_github_notification,
)


def _make_notifications_dir(base: Path) -> Path:
    notifications_dir = base / "000__ci_metadata" / "notifications"
    notifications_dir.mkdir(parents=True)
    return notifications_dir


def test_no_notifications_dir_returns_empty(tmp_path):
    assert _format_operational_notifications(tmp_path / "000__ci_metadata") == ""


def test_empty_notifications_dir_returns_empty(tmp_path):
    _make_notifications_dir(tmp_path)

    assert _format_operational_notifications(tmp_path / "000__ci_metadata") == ""


def test_notification_files_are_included(tmp_path):
    notifications_dir = _make_notifications_dir(tmp_path)
    (notifications_dir / "000__vault_deprecated_filename_vault.pem.txt").write_text(
        "Deprecated vault filename in use: vault/old-name.pem\n\nRename it."
    )
    (notifications_dir / "001__other.txt").write_text("Something else happened.")

    section = _format_operational_notifications(tmp_path / "000__ci_metadata")

    assert "**Operational notifications:**" in section

    # files are rendered in sorted order, with a titled header and quoted content
    assert "##### Vault Deprecated Filename Vault.Pem" in section
    assert "> Deprecated vault filename in use: vault/old-name.pem" in section
    assert "> Rename it." in section
    assert "##### Other" in section
    assert "> Something else happened." in section

    # the deprecated-file notice comes first (sorted by filename)
    assert section.index("Vault Deprecated Filename") < section.index("##### Other")


def test_empty_notification_file_is_skipped(tmp_path):
    notifications_dir = _make_notifications_dir(tmp_path)
    (notifications_dir / "000__empty.txt").write_text("   \n")

    assert _format_operational_notifications(tmp_path / "000__ci_metadata") == ""


def test_notification_warning_exit_status_shape():
    exit_code, category, reason = _notification_warning_exit_status()

    assert exit_code == 0
    assert category == ci_lib.ExitCategory.WARNING
    assert "notification" in reason


# --- job names in the notification ---

_CONFIG_VALUES = {
    "ci_job.project": "praxis",
    "ci_job.args": ["nightly"],
    "notifications.vault.name": "dummy-vault",
}


def _run_notification(monkeypatch, *, detach=False, job_names=None):
    """Send a completion notification in an isolated environment.

    Stubs the config lookups and the notification sender, and pins the CI
    metadata dir to this test's artifact dir: env.init() freezes
    BASE_ARTIFACT_DIR to the first value seen in the pytest session, which
    would otherwise resolve the metadata dir to an unrelated test's
    artifact dir and leak its files into the notification.

    Returns the message passed to send_notification.
    """
    values = dict(_CONFIG_VALUES, **{"fournos.job.detach": detach})

    def fake_get_config(key, *args, **kwargs):
        if key not in values:
            raise AssertionError(f"unexpected config lookup: {key}")
        return values[key]

    monkeypatch.setattr(config, "project", types.SimpleNamespace(get_config=fake_get_config))
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", Path(env.ARTIFACT_DIR))

    sent = []
    monkeypatch.setattr(
        submit_module,
        "send_notification",
        lambda message, **kwargs: sent.append(message) or True,
    )

    # send_github_notification swallows internal errors into a bare False,
    # the underlying exception only shows up in the captured log
    ok = send_github_notification(success=True, job_names=job_names)
    assert ok, "notification should have been sent (check the captured log)"

    assert len(sent) == 1, "exactly one notification should have been sent"
    return sent[0]


def test_job_name_in_notification_summary(monkeypatch):
    job_name = "forge-praxis-20261211-201432"

    message = _run_notification(monkeypatch, job_names=[job_name])

    assert f"Submission of <code>praxis nightly</code> (<code>{job_name}</code>)" in message


def test_notification_file_matches_sent_message(monkeypatch):
    message = _run_notification(monkeypatch, job_names=["forge-praxis-20261211-201432"])

    notification_file = Path(env.ARTIFACT_DIR) / "COMPLETION-NOTIFICATION.md"

    assert notification_file.read_text() == message


def test_detached_note_names_the_job(monkeypatch):
    job_name = "forge-praxis-20261211-201432"

    message = _run_notification(monkeypatch, detach=True, job_names=[job_name])

    assert f"FournosJob is `{job_name}` left running on the cluster" in message
    assert "does not report its test results" in message


def test_detached_note_names_all_parallel_jobs(monkeypatch):
    job_names = [
        "forge-praxis-20261211-201432-0",
        "forge-praxis-20261211-201432-1",
    ]

    message = _run_notification(monkeypatch, detach=True, job_names=job_names)

    names_str = ", ".join(f"`{name}`" for name in job_names)
    assert f"FournosJobs are {names_str} left running on the cluster" in message
    assert "does not report their test results" in message
    assert f"(<code>{', '.join(job_names)}</code>)" in message


def test_no_detached_note_by_default(monkeypatch):
    message = _run_notification(monkeypatch, job_names=["forge-praxis-20261211-201432"])

    assert "Detached submission" not in message


def test_notification_without_job_names(monkeypatch):
    message = _run_notification(monkeypatch, detach=True)

    assert "(<code>" not in message
    assert "**Detached submission**: the job is left running on the cluster" in message
