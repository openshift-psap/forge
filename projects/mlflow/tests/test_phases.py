from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from projects.core.library import ci as core_ci
from projects.mlflow.orchestration import ci, cleanup_phase, prepare_phase, test_phase


@pytest.mark.parametrize("outcome", ["success", "no-op"])
def test_nightly_exits_successfully(monkeypatch, outcome):
    monkeypatch.setattr("projects.core.nightly.handler.run", Mock(return_value=outcome))
    monkeypatch.setattr(core_ci, "_is_phase_skipped", lambda name: False)
    save_status = Mock()
    monkeypatch.setattr(core_ci, "save_exit_status", save_status)

    with pytest.raises(SystemExit) as exit_info:
        ci.nightly.callback()

    assert exit_info.value.code == 0
    save_status.assert_called_once_with(0, core_ci.ExitCategory.SUCCESS, None)


def test_nightly_rejects_error_outcome(monkeypatch):
    monkeypatch.setattr("projects.core.nightly.handler.run", Mock(return_value="error"))
    with pytest.raises(RuntimeError, match="Unexpected nightly outcome"):
        unwrap(ci.nightly.callback)()


def test_nightly_propagates_child_failure(monkeypatch):
    monkeypatch.setattr(
        "projects.core.nightly.handler.run", Mock(side_effect=RuntimeError("child failed"))
    )
    with pytest.raises(RuntimeError, match="child failed"):
        unwrap(ci.nightly.callback)()


@pytest.fixture
def commands(monkeypatch):
    commands = Mock()
    prepare_backend = SimpleNamespace(prepare_platform=commands.install)
    cleanup_backend = SimpleNamespace(cleanup_platform=commands.remove_platform)
    monkeypatch.setattr(prepare_phase, "backend_for_mode", lambda *args: prepare_backend)
    monkeypatch.setattr(cleanup_phase, "backend_for_mode", lambda *args: cleanup_backend)
    monkeypatch.setattr(test_phase.apply_infra_command, "run", commands.apply)
    monkeypatch.setattr(cleanup_phase.cleanup_test_command, "run", commands.cleanup)
    monkeypatch.setattr(test_phase, "oc_get_json", lambda *a, **kw: None)
    monkeypatch.setattr(test_phase.capture_test_logs, "run", commands.capture)
    monkeypatch.setattr(test_phase.workload, "run", commands.replay)
    return commands


def test_prepare_only_installs_platform(commands):
    cfg = SimpleNamespace(
        platform={
            "namespace": "bench",
            "mode": "standalone",
            "datasciencecluster_name": "default-dsc",
        },
        images={"operator": "operator:1"},
        operator={"repo_url": "upstream", "repo_ref": "main", "overlay": "openshift"},
        rhoai={"channel": "stable-3.x", "source": "redhat-operators"},
    )
    unwrap(ci.prepare.callback)(cfg)
    assert [c[0] for c in commands.mock_calls] == ["install"]
    commands.install.assert_called_once_with(cfg)


@pytest.mark.parametrize("failure", [None, "apply", "replay", "prom"])
def test_per_test_lifecycle(commands, failure, monkeypatch):
    monkeypatch.setattr(test_phase, "capture_replay", commands.prom)
    monkeypatch.setattr(test_phase.ci, "add_notification_file", Mock())
    cfg = SimpleNamespace(
        namespace="bench",
        storage_class="fast-ssd",
        replicas=3,
        mode="standalone",
        workers=4,
        collector_replicas=2,
        collector_batch_size=64,
        collector_batch_timeout="2s",
        collector_queue_size=500,
        postgresql_shared_buffers="256MB",
        postgresql_max_wal_size="2GB",
        postgresql_max_connections=200,
        postgresql_memory_request="4Gi",
        replay=True,
        monitoring=True,
        agents=28,
        cache="/tmp/data",
        images={
            "collector": "otel",
            "k6": "k6",
            "mlflow": "server:1",
            "postgresql": "pg",
            "postgres_exporter": "exporter",
            "seaweedfs": "s3",
            "aws_cli": "cli",
        },
    )
    if failure:
        getattr(commands, failure).side_effect = RuntimeError("failed")
    if failure in ("apply", "replay"):
        with pytest.raises(RuntimeError, match="failed"):
            test_phase.run(cfg)
    else:
        test_phase.run(cfg)
    if failure == "prom":
        test_phase.ci.add_notification_file.assert_called_once()
    expected = ["apply", "capture", "cleanup"]
    if failure in (None, "replay", "prom"):
        expected[1:1] = ["replay", "prom"]
        commands.prom.assert_called_once_with(cfg, allow_missing=failure == "replay")
        commands.replay.assert_called_once_with(
            namespace="bench",
            agents=28,
            source="exgentic",
            k6_image="k6",
            cache="/tmp/data",
            monitoring=True,
            postgresql_diagnostics=True,
        )
    assert [c[0] for c in commands.mock_calls] == expected
    assert commands.apply.call_args.kwargs["replicas"] == 3
    assert commands.apply.call_args.kwargs["collector_replicas"] == 2
    assert commands.apply.call_args.kwargs["collector_batch_size"] == 64
    assert commands.apply.call_args.kwargs["collector_batch_timeout"] == "2s"
    assert commands.apply.call_args.kwargs["collector_queue_size"] == 500
    assert commands.apply.call_args.kwargs["postgresql_shared_buffers"] == "256MB"
    assert commands.apply.call_args.kwargs["postgresql_max_wal_size"] == "2GB"
    assert commands.apply.call_args.kwargs["postgresql_max_connections"] == 200
    assert commands.apply.call_args.kwargs["postgresql_memory_request"] == "4Gi"
    assert commands.apply.call_args.kwargs["mlflow_image"] == "server:1"
    commands.cleanup.assert_called_once_with(namespace="bench")
    assert commands.capture.call_args.kwargs["mode"] == "standalone"
    assert commands.capture.call_args.kwargs["namespace"] == "bench"
    assert commands.capture.call_args.kwargs["since_time"]


def test_existing_namespace_is_left_alone(commands, monkeypatch):
    monkeypatch.setattr(test_phase, "oc_get_json", lambda *a, **kw: {"kind": "Namespace"})
    with pytest.raises(RuntimeError, match="already exists"):
        test_phase.run(SimpleNamespace(namespace="bench"))
    assert not commands.mock_calls


def test_cleanup_phases(commands):
    unwrap(ci.pre_cleanup.callback)(SimpleNamespace(namespace="bench"))
    assert commands.mock_calls == [call.cleanup(namespace="bench")]
    commands.reset_mock()
    cfg = SimpleNamespace(
        platform={"namespace": "bench", "mode": "standalone", "datasciencecluster_name": "mine"}
    )
    unwrap(ci.post_cleanup.callback)(cfg)
    assert commands.mock_calls == [
        call.cleanup(namespace="bench"),
        call.remove_platform(cfg.platform),
    ]
    commands.reset_mock()
    commands.cleanup.side_effect = RuntimeError("instance still terminating")
    with pytest.raises(RuntimeError, match="terminating"):
        unwrap(ci.post_cleanup.callback)(cfg)
    commands.remove_platform.assert_not_called()


@pytest.mark.parametrize(
    "dimensions, expected_agents", [({}, [28]), ({"test.agents": [4, 8]}, [4, 8])]
)
def test_replay_names_include_fixed_settings(monkeypatch, tmp_path, dimensions, expected_agents):
    from contextlib import nullcontext

    settings = {
        "platform.mode": "standalone",
        "test.agents": 28,
        "platform.replicas": 1,
        "platform.workers": 8,
        "platform.collector_replicas": 2,
        "platform.collector_batch_size": 5,
        "platform.collector_batch_timeout": "1s",
        "platform.collector_queue_size": 1000,
        "platform.postgresql_shared_buffers": "128MB",
        "platform.postgresql_max_wal_size": "1GB",
        "platform.postgresql_max_connections": 100,
        "platform.postgresql_memory_request": "2Gi",
        "test.replay": True,
    }
    project = Mock()
    project.get_config.side_effect = lambda key, **kwargs: settings.get(key)
    project.set_config.side_effect = settings.__setitem__
    monkeypatch.setattr(test_phase.config, "project", project)
    directories = Mock(side_effect=lambda name: nullcontext())
    monkeypatch.setattr(
        test_phase, "env", SimpleNamespace(NextArtifactDir=directories, ARTIFACT_DIR=tmp_path)
    )
    monkeypatch.setattr(test_phase, "postprocess", Mock())
    monkeypatch.setattr(test_phase, "run", Mock())

    test_phase.run_cells(test_phase.compute_matrix({"dimensions": dimensions}))

    assert directories.call_args_list == [
        call(f"mlflow-replay_standalone_agents-{agents}_replicas-1_workers-8")
        for agents in expected_agents
    ]
    assert settings["test.agents"] == 28
