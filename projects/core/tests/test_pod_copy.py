import subprocess
from unittest.mock import Mock

import pytest

from projects.core.dsl import shell
from projects.core.dsl.utils import k8s

POD = dict(namespace="ns", pod="example", container="db")


def test_directory_copy_keeps_oc_cp(monkeypatch, tmp_path):
    oc = Mock()
    monkeypatch.setattr(k8s, "oc", oc)
    assert k8s.oc_cp_from_pod("/results/.", tmp_path, **POD) is oc.return_value
    oc.assert_called_once_with(
        "cp", "--retries=99", "ns/example:/results/.", str(tmp_path), "-c", "db"
    )


def test_copy_retries_only_failed_range(monkeypatch, tmp_path):
    data = b"\x00\xffabcdefg"
    skips = []

    def execute(*cmd, **kwargs):
        assert kwargs["timeout_seconds"] == 90
        if cmd[0] == "stat":
            return shell.CommandResult(str(len(data)), "", 0, "stat")
        assert kwargs["text"] is False
        index = int(cmd[3].split("=")[1])
        assert cmd[:3] == ("dd", "if=/data", "bs=4")
        skips.append(index)
        if skips == [0, 1]:
            raise subprocess.TimeoutExpired("dd", 90)
        kwargs["stdout_dest"].write_bytes(data[index * 4 : index * 4 + 4])
        return shell.CommandResult("", "", int(skips == [0, 1, 1]), "dd")

    monkeypatch.setattr(k8s, "oc_exec", execute)
    target = tmp_path / "copies" / "data"
    target.parent.mkdir()
    result = k8s.oc_cp_from_pod("/data", target, chunk_size_bytes=4, timeout_seconds=90, **POD)
    assert result.success
    assert skips == [0, 1, 1, 1, 2]
    assert target.read_bytes() == data
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("check", [True, False])
def test_short_copy_preserves_previous_file(monkeypatch, tmp_path, check):
    def execute(*cmd, **kwargs):
        if cmd[0] == "dd":
            kwargs["stdout_dest"].write_bytes(b"x")
        return shell.CommandResult("2", "", 0, cmd[0])

    run = Mock(side_effect=execute)
    monkeypatch.setattr(k8s, "oc_exec", run)
    target = tmp_path / "copies" / "data"
    target.parent.mkdir()
    target.write_bytes(b"previous")
    options = dict(chunk_size_bytes=2, attempts=2, check=check, **POD)
    if check:
        with pytest.raises(RuntimeError, match="2 attempts"):
            k8s.oc_cp_from_pod("/data", target, **options)
    else:
        assert not k8s.oc_cp_from_pod("/data", target, **options).success
    assert run.call_count == 3
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]
