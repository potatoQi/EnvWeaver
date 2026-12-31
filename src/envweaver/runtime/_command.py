"""This file is also sent as source to prepared Docker images (stdlib only)."""

import json
import os
import signal
import subprocess
import sys
import time

_CLEANUP_TIMEOUT = 3.0


def _kill_session(sid, deadline):
    # The direct child is the session leader. Keep it unreaped until signalling
    # is complete so its ID cannot be allocated to an unrelated session.
    try:
        os.killpg(sid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if not sys.platform.startswith("linux"):
        return

    # A pipeline or nested timeout can create its own process group. A service
    # that deliberately started a different session belongs to the Instance.
    killed = {sid}
    failure = None
    with os.scandir("/proc") as entries:
        for entry in entries:
            if time.monotonic() >= deadline:
                raise TimeoutError("session cleanup timed out")
            if not entry.name.isdecimal():
                continue
            pid = int(entry.name)
            try:
                if os.getsid(pid) != sid:
                    continue
                group = os.getpgid(pid)
                # Recheck membership across the two lookups in case the PID changed.
                if group > 0 and group not in killed and os.getsid(pid) == sid:
                    os.killpg(group, signal.SIGKILL)
                    killed.add(group)
            except ProcessLookupError:
                continue
            except OSError as error:
                # One inaccessible process must not prevent cleaning other groups.
                failure = error
    if failure is not None:
        raise failure


def _cleanup(process):
    deadline = time.monotonic() + _CLEANUP_TIMEOUT
    issues = []
    try:
        if os.name == "posix":
            _kill_session(process.pid, deadline)
        elif process.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(0, deadline - time.monotonic()),
                check=True,
            )
    except (OSError, subprocess.SubprocessError) as error:
        issues.append(str(error))
        try:
            process.kill()
        except OSError as error:
            issues.append(str(error))

    # Timeout results carry no output. Never wait for EOF from a detached
    # writer. On Windows communicate's reader threads own and close the pipes.
    if os.name == "posix":
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except OSError as error:
                issues.append(str(error))
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        issues.append("command still running")
    except OSError as error:
        issues.append(str(error))
    return ", ".join(issues)


def execute(command, cwd=None, timeout=300):
    if timeout is not None and timeout <= 0:
        raise ValueError("timeout must be positive or None")
    if isinstance(command, str):
        if os.name == "nt":
            command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
        else:
            command = ["/bin/sh", "-c", command]
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        issue = _cleanup(process)
        message = f"Command exceeded {timeout} seconds"
        if issue:
            message += f" (cleanup: {issue})"
        return {"error": "timeout", "message": message}
    return {
        "exit_code": process.returncode,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"),
    }


if __name__ == "__main__":
    print(json.dumps(execute(**json.loads(sys.argv[1]))))
