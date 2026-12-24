from __future__ import annotations

from types import SimpleNamespace

import pytest

from projects.rhoai.library import deploy as rhoai_deploy


def _oc_result(stdout: str = "", stderr: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        success=returncode == 0,
    )


def _rhoai_config(*, custom_catalog_overrides: dict | None = None) -> dict:
    custom_catalog = {
        "enabled": True,
        "name": "rhoai-catalog-dev",
        "namespace": "openshift-marketplace",
        "image": "quay.io/rhoai/rhoai-fbc-fragment@sha256:deadbeef",
        "pull_secret": {
            "vault": {"name": "psap-rhoai-rc", "content": "rhoai_rc.secret"},
        },
    }
    if custom_catalog_overrides:
        custom_catalog.update(custom_catalog_overrides)

    return {
        "custom_catalog": custom_catalog,
        "namespace": "redhat-ods-applications",
        "datasciencecluster_name": "default-dsc",
    }


def test_cleanup_deletes_forge_managed_catalog_sources_by_label(monkeypatch) -> None:
    oc_calls: list[tuple[tuple, dict]] = []

    def fake_oc(*args, **kwargs):
        oc_calls.append((args, kwargs))
        return _oc_result(stdout="catalogsource.operators.coreos.com/rhoai-catalog-dev deleted\n")

    monkeypatch.setattr(rhoai_deploy, "oc", fake_oc)

    rhoai_deploy.cleanup_rhoai_custom_catalog(rhoai=_rhoai_config())

    assert len(oc_calls) == 1
    args, kwargs = oc_calls[0]
    assert args[:2] == ("delete", "catalogsource")
    assert "app.kubernetes.io/managed-by=forge" in args
    assert "openshift-marketplace" in args
    assert "--ignore-not-found=true" in args
    assert kwargs["check"] is False


def test_cleanup_runs_even_when_custom_catalog_disabled(monkeypatch) -> None:
    oc_calls: list[tuple[tuple, dict]] = []

    def fake_oc(*args, **kwargs):
        oc_calls.append((args, kwargs))
        return _oc_result(stdout="No resources found in openshift-marketplace namespace.\n")

    monkeypatch.setattr(rhoai_deploy, "oc", fake_oc)

    rhoai_deploy.cleanup_rhoai_custom_catalog(
        rhoai=_rhoai_config(custom_catalog_overrides={"enabled": False})
    )

    assert len(oc_calls) == 1


def test_cleanup_noop_when_nothing_labeled(monkeypatch) -> None:
    def fake_oc(*args, **kwargs):
        return _oc_result(stdout="No resources found in openshift-marketplace namespace.\n")

    monkeypatch.setattr(rhoai_deploy, "oc", fake_oc)

    # Must not raise: nothing forge-managed is a valid, non-error outcome
    rhoai_deploy.cleanup_rhoai_custom_catalog(rhoai=_rhoai_config())


def test_cleanup_raises_on_oc_failure(monkeypatch) -> None:
    def fake_oc(*args, **kwargs):
        return _oc_result(stderr="forbidden: catalogsources delete is denied", returncode=1)

    monkeypatch.setattr(rhoai_deploy, "oc", fake_oc)

    with pytest.raises(RuntimeError, match="Failed to delete the forge-managed CatalogSource"):
        rhoai_deploy.cleanup_rhoai_custom_catalog(rhoai=_rhoai_config())


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _full_pull_secret() -> dict:
    return {
        "auths": {
            registry: {"auth": "dummy"}
            for registry in (*rhoai_deploy.RHOAI_CATALOG_REGISTRIES, *rhoai_deploy.RHOAI_REGISTRIES)
        }
    }


def _mcp_items(*, master: str, worker: str, updated: str) -> dict:
    def _pool(name: str, config: str) -> dict:
        return {
            "metadata": {"name": name},
            "status": {
                "configuration": {"name": config},
                "conditions": [{"type": "Updated", "status": updated}],
            },
        }

    return {"items": [_pool("master", master), _pool("worker", worker)]}


def test_wait_does_not_return_on_stale_mcp_state(monkeypatch) -> None:
    """A pull secret update with unchanged machine configs must not pass the wait.

    Regression test: reading Updated=True right after `oc set data` used to return
    immediately, before the MCO noticed the change, so pods created next pulled
    with the old credentials (ErrImagePull).
    """
    clock = _FakeClock()
    monkeypatch.setattr(rhoai_deploy, "time", clock)
    monkeypatch.setattr(rhoai_deploy, "_current_pull_secret_json", _full_pull_secret)
    monkeypatch.setattr(
        rhoai_deploy,
        "oc_get_json",
        lambda kind: _mcp_items(
            master="rendered-master-0001", worker="rendered-worker-0001", updated="True"
        ),
    )

    with pytest.raises(RuntimeError, match="has not rendered"):
        rhoai_deploy.wait_for_rhoai_pull_secret_ready(
            mcp_config_before={"master": "rendered-master-0001", "worker": "rendered-worker-0001"},
            timeout_seconds=100,
            poll_interval_seconds=15,
        )

    # it polled for the whole timeout instead of returning on the first check
    assert clock.now >= 1_100


def test_wait_returns_after_render_and_rollout(monkeypatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(rhoai_deploy, "time", clock)
    monkeypatch.setattr(rhoai_deploy, "_current_pull_secret_json", _full_pull_secret)

    # each entry is consumed by one oc_get_json("mcp") call
    states = [
        # poll 1: MCO has not rendered yet
        _mcp_items(master="rendered-master-0001", worker="rendered-worker-0001", updated="True"),
        # poll 2: new configs rendered, pools still rolling out
        _mcp_items(master="rendered-master-0002", worker="rendered-worker-0002", updated="False"),
        _mcp_items(master="rendered-master-0002", worker="rendered-worker-0002", updated="False"),
        # poll 3: rollout complete
        _mcp_items(master="rendered-master-0002", worker="rendered-worker-0002", updated="True"),
    ]
    states_iter = iter(states)
    monkeypatch.setattr(rhoai_deploy, "oc_get_json", lambda kind: next(states_iter))

    rhoai_deploy.wait_for_rhoai_pull_secret_ready(
        mcp_config_before={"master": "rendered-master-0001", "worker": "rendered-worker-0001"},
        timeout_seconds=600,
        poll_interval_seconds=15,
    )

    assert list(states_iter) == []
    assert clock.now == 1_045  # four polls, three sleeps


def test_wait_does_not_return_when_only_one_pool_rendered(monkeypatch) -> None:
    """A render on the master pool alone must not satisfy the wait.

    Regression test: a pool still on the previous machine config reports
    Updated=True, so gating on "any pool changed + all pools Updated" returned
    while worker nodes still held the old pull secret — the CatalogSource pod
    then failed with ErrImagePull (401 unauthorized from quay.io/rhoai).
    """
    clock = _FakeClock()
    monkeypatch.setattr(rhoai_deploy, "time", clock)
    monkeypatch.setattr(rhoai_deploy, "_current_pull_secret_json", _full_pull_secret)

    # master rendered the new config, worker is still on the old one — and the
    # stale worker pool reports Updated=True
    states = [
        _mcp_items(master="rendered-master-0002", worker="rendered-worker-0001", updated="True"),
        _mcp_items(master="rendered-master-0002", worker="rendered-worker-0001", updated="True"),
    ]
    states_iter = iter(states)
    monkeypatch.setattr(rhoai_deploy, "oc_get_json", lambda kind: next(states_iter))

    with pytest.raises(RuntimeError, match="Timed out") as exc_info:
        rhoai_deploy.wait_for_rhoai_pull_secret_ready(
            mcp_config_before={"master": "rendered-master-0001", "worker": "rendered-worker-0001"},
            timeout_seconds=30,
            poll_interval_seconds=15,
        )

    assert "for pools: worker" in str(exc_info.value)
    assert list(states_iter) == []


def test_wait_falls_back_when_no_render_happens(monkeypatch, caplog) -> None:
    """Identical pull secret content renders no new machine config: give up waiting for one."""
    clock = _FakeClock()
    monkeypatch.setattr(rhoai_deploy, "time", clock)
    monkeypatch.setattr(rhoai_deploy, "_current_pull_secret_json", _full_pull_secret)
    monkeypatch.setattr(
        rhoai_deploy,
        "oc_get_json",
        lambda kind: _mcp_items(
            master="rendered-master-0001", worker="rendered-worker-0001", updated="True"
        ),
    )

    with caplog.at_level("WARNING", logger="projects.rhoai.library.deploy"):
        rhoai_deploy.wait_for_rhoai_pull_secret_ready(
            mcp_config_before={"master": "rendered-master-0001", "worker": "rendered-worker-0001"},
            timeout_seconds=600,
            poll_interval_seconds=15,
        )

    # it waited the full render-observation grace period before continuing
    assert clock.now >= 1_000 + rhoai_deploy.MCP_RENDER_OBSERVATION_SECONDS
    assert "No machine config change observed" in caplog.text


def test_wait_without_snapshot_checks_current_state_only(monkeypatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(rhoai_deploy, "time", clock)
    monkeypatch.setattr(rhoai_deploy, "_current_pull_secret_json", _full_pull_secret)
    monkeypatch.setattr(
        rhoai_deploy,
        "oc_get_json",
        lambda kind: _mcp_items(
            master="rendered-master-0001", worker="rendered-worker-0001", updated="True"
        ),
    )

    rhoai_deploy.wait_for_rhoai_pull_secret_ready(
        mcp_config_before=None, timeout_seconds=60, poll_interval_seconds=15
    )

    assert clock.now == 1_000  # returned on the first poll, no sleep


def test_wait_times_out_when_pools_never_update(monkeypatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(rhoai_deploy, "time", clock)
    monkeypatch.setattr(rhoai_deploy, "_current_pull_secret_json", _full_pull_secret)
    monkeypatch.setattr(
        rhoai_deploy,
        "oc_get_json",
        lambda kind: _mcp_items(
            master="rendered-master-0002", worker="rendered-worker-0002", updated="False"
        ),
    )

    with pytest.raises(RuntimeError, match="Timed out"):
        rhoai_deploy.wait_for_rhoai_pull_secret_ready(
            mcp_config_before={"master": "rendered-master-0001", "worker": "rendered-worker-0001"},
            timeout_seconds=60,
            poll_interval_seconds=15,
        )
