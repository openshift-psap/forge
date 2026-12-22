import gzip
from types import SimpleNamespace

from projects.core.dsl.utils import k8s
from projects.mlflow.toolbox.capture_postgresql_stats import postgres


def test_statement_csv_copies_snapshot_and_removes_archive(monkeypatch, tmp_path):
    data = b"queryid,calls\n1,3\n"
    archive = gzip.compress(data)
    commands = []

    def execute(*cmd, **kwargs):
        commands.append(cmd)
        assert kwargs["pod"] == "deployment/postgresql"
        if cmd[0] == "dd":
            assert "bs=1048576" in cmd
            assert kwargs["timeout_seconds"] == 90
            kwargs["stdout_dest"].write_bytes(archive)
        return SimpleNamespace(returncode=0, stdout=str(len(archive)))

    monkeypatch.setattr(k8s, "oc_exec", execute)
    target = tmp_path / "statements.csv"
    postgres._capture_statement_csv("ns", "mlflow", "COPY ...", target)
    assert target.read_bytes() == data
    assert [cmd[0] for cmd in commands] == ["bash", "stat", "dd", "rm"]
    assert commands[-1] == ("rm", "-f", commands[0][-1])
