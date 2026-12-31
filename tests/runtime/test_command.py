"""Timeout must not wait on unrelated writers or stop independent services."""

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from envweaver.runtime import _command


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux command sessions")
@pytest.mark.parametrize("parent_exits", [True, False])
def test_timeout_cleans_nested_group_but_preserves_detached_writer(tmp_path, parent_exits):
    # Both children hold the pipes. Only one belongs to the timed-out session.
    child = """
import os, time
from pathlib import Path
name = 'service' if os.getpid() == os.getsid(0) else 'worker'
Path(name).write_text(str(os.getpid()))
for _ in range(600):
    if Path('release').exists():
        Path(name + '-alive').touch()
        break
    time.sleep(.01)
"""
    parent = f"""
import subprocess, sys, time
cmd = [sys.executable, '-c', {child!r}]
subprocess.Popen(cmd, process_group=0)
subprocess.Popen(cmd, start_new_session=True)
if not {parent_exits}:
    time.sleep(10)
"""
    start = time.monotonic()
    try:
        result = _command.execute([sys.executable, "-c", parent], cwd=tmp_path, timeout=0.6)
    finally:
        (tmp_path / "release").touch()
    assert time.monotonic() - start < 4
    assert result == {"error": "timeout", "message": "Command exceeded 0.6 seconds"}
    worker = (tmp_path / "worker").read_text()
    for _ in range(100):
        if (tmp_path / "service-alive").exists():
            break
        time.sleep(0.01)
    assert (tmp_path / "service-alive").exists()
    assert not (tmp_path / "worker-alive").exists()
    # A surviving worker might not have had a chance to observe the release yet.
    try:
        state = Path(f"/proc/{worker}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return
    assert state == "Z"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_separate_commands_keep_their_own_sessions():
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True
    ) as service:
        try:
            result = _command.execute("sleep 3", timeout=0.1)
            assert result["error"] == "timeout"
            assert service.poll() is None
            assert _command.execute("printf ok; exit 7", timeout=None) == {
                "exit_code": 7,
                "stdout": "ok",
                "stderr": "",
            }
        finally:
            service.kill()


def test_cleanup_deadline_preserves_original_timeout(monkeypatch):
    process = Mock()
    process.communicate.side_effect = subprocess.TimeoutExpired("test", 1)
    process.wait.side_effect = subprocess.TimeoutExpired("test", 0)
    monkeypatch.setattr(_command, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(_command.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(_command, "_kill_session", Mock(side_effect=PermissionError("denied")))
    monkeypatch.setattr(_command, "time", SimpleNamespace(monotonic=iter([1, 10]).__next__))
    result = _command.execute(["test"], timeout=1)
    assert result["error"] == "timeout"
    assert "denied" in result["message"] and "still running" in result["message"]
    process.communicate.assert_called_once_with(timeout=1)
    process.wait.assert_called_once_with(timeout=0)
    process.stdout.close.assert_called_once()
    process.stderr.close.assert_called_once()


def test_windows_taskkill_and_wait_share_deadline(monkeypatch):
    process = Mock(pid=123)
    process.poll.return_value = None
    kill = Mock(side_effect=subprocess.TimeoutExpired("taskkill", 2))
    monkeypatch.setattr(_command, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(_command.subprocess, "run", kill)
    monkeypatch.setattr(_command, "time", SimpleNamespace(monotonic=iter([1, 2, 4]).__next__))
    assert "taskkill" in _command._cleanup(process)
    assert kill.call_args.args[0] == ["taskkill", "/PID", "123", "/T", "/F"]
    assert kill.call_args.kwargs["timeout"] == 2
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=0)
    process.communicate.assert_not_called()
