import json
import os
import shlex
import sys
from contextlib import contextmanager

import pytest

from envweaver import RuntimeRef
from envweaver.errors import RuntimeError
from envweaver.runtime import _cpu
from envweaver.runtime.docker import DockerBackend


@pytest.mark.parametrize("cpus,count", [(2, 2), (0.25, 1), (1.5, 2)])
def test_pinned_size_rounds_up(cpus, count):
    assert _cpu.cpu_count({"cpu_policy": "pinned", "cpus": cpus}) == count


@pytest.mark.parametrize("value", [None, False, 0, -1, "2", float("inf"), float("nan")])
def test_invalid_size(value):
    with pytest.raises(ValueError, match="cpus"):
        _cpu.cpu_count({"cpu_policy": "pinned", "cpus": value})


@pytest.mark.parametrize(
    "args",
    [
        ["--cpuset-cpus=0-1"],
        ["--cpuset-cpus", "2"],
        ["--cpus", "3"],
        ["--cpu-quota=3"],
        ["--cpu-period", "99"],
    ],
)
def test_conflicting_flags(args):
    with pytest.raises(ValueError, match="conflicts"):
        _cpu.cpu_count({"cpu_policy": "pinned", "cpus": 2, "args": args})


def test_cpu_ranges():
    assert _cpu.parse_cpus("0,2-4,12,14-15") == {0, 2, 3, 4, 12, 14, 15}
    for invalid in ("", "0-", "-1", "3-2", "1,,2", "1.5"):
        with pytest.raises(ValueError):
            _cpu.parse_cpus(invalid)


def test_selection_uses_physical_cores_numa_and_noncontiguous_ids():
    topology = {1: ("a", 0), 2: ("a", 0), 4: ("b", 1), 9: ("c", 0), 11: ("d", 1)}
    assert _cpu.choose_cpus(topology, [], 2) == {1, 9}
    assert _cpu.choose_cpus(topology, [{1, 9, 77}], 2) == {4, 11}
    assert _cpu.choose_cpus(topology, [{1, 9}, {4, 11}], 1) == {2}
    assert _cpu.choose_cpus(topology, [set(topology), {1, 2, 9}], 2) == {4, 11}
    with pytest.raises(ValueError, match="available"):
        _cpu.choose_cpus(topology, [], 6)


def test_container_removed_during_inspect():
    calls = iter(["gone\nother", RuntimeError("No such container: gone"), "other", "4-6"])

    def docker(*args):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    assert _cpu._bindings(docker) == [{4, 5, 6}]


def test_remote_placement_uses_target_ssh_and_docker(monkeypatch):
    backend = DockerBackend(host="ssh://user@worker:2210", ssh={"host_key_alias": "worker-key"})
    calls = []

    @contextmanager
    def remote(cmd):
        assert cmd[0] == "ssh" and cmd[-2] == "user@worker"
        assert "HostKeyAlias=worker-key" in cmd and "2210" in cmd
        assert shlex.split(cmd[-1])[:3] == ["python3", "-I", "-c"]
        code = 'import sys;print(\'{"7":[1,0],"13":[2,0]}\',flush=True);sys.stdin.read()'
        with open_pipe([sys.executable, "-c", code]) as process:
            yield process

    def docker(*args, host, timeout):
        assert host == backend.host and 0 < timeout <= 5
        calls.append(args[0])
        return "busy" if args[0] == "ps" else "7"

    open_pipe = _cpu.open_pipe
    monkeypatch.setattr(_cpu, "open_pipe", remote)
    monkeypatch.setattr(backend, "_docker", docker)
    with _cpu.placement(backend, 1, 5) as (cpus, _):
        assert cpus == {13}
    assert calls == ["ps", "inspect"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux host lock")
def test_parallel_placement_timeout_and_release(monkeypatch):
    backend = DockerBackend()
    monkeypatch.setattr(backend, "_docker", lambda *a, **kw: "")
    with _cpu.placement(backend, 1, 8) as (cpus, _):
        assert cpus <= os.sched_getaffinity(0)
        with pytest.raises(TimeoutError):
            with _cpu.placement(backend, 1, 0.2):
                pytest.fail("overlapping allocations")
    with _cpu.placement(backend, 1, 8) as (next_cpus, _):
        assert cpus == next_cpus


@pytest.mark.parametrize("policy", [None, "quota", "pinned"])
def test_start_config_and_save(monkeypatch, policy):
    backend = DockerBackend()
    config = {"cpus": 1.5, "command": ["sleep", "infinity"], "args": ["--hostname", "a"]}
    if policy is not None:
        config["cpu_policy"] = policy
    ref = RuntimeRef("docker", "image", config)
    before = ref.to_dict()
    calls = []

    @contextmanager
    def place(backend, count, timeout):
        assert policy == "pinned" and count == 2
        yield {3, 4}, 90

    def docker(*args, **kw):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps(
                [{"Mounts": [], "HostConfig": {"CpusetCpus": "3-4"}, "State": {"Running": True}}]
            )
        return "id"

    monkeypatch.setattr("envweaver.runtime.docker.placement", place)
    monkeypatch.setattr(backend, "_docker", docker)
    monkeypatch.setattr(backend, "exec", lambda *a: (0, "3 4", ""))
    instance = backend.start(ref)
    flags = ["--cpus", "1.5", "--hostname", "a"]
    if policy == "pinned":
        flags.extend(["--cpuset-cpus", "3,4"])
    assert calls[0][6:] == (*flags, "image", "sleep", "infinity")
    assert backend.save(instance).config == before["config"]
    assert ref.to_dict() == before
    backend.close(instance)


def test_bad_policy_before_docker(monkeypatch):
    backend = DockerBackend()
    monkeypatch.setattr(backend, "_docker", lambda *a, **kw: pytest.fail("unexpected docker"))
    with pytest.raises(ValueError, match="cpu_policy"):
        backend.start(RuntimeRef("docker", "image", {"cpu_policy": "pinend"}))


def test_mismatched_cpu_mask_closes_container(monkeypatch):
    backend = DockerBackend()

    @contextmanager
    def place(*args):
        yield {1}, 60

    calls = []

    def docker(*args, **kw):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps([{"HostConfig": {"CpusetCpus": ""}, "State": {"Running": True}}])
        return "id"

    monkeypatch.setattr("envweaver.runtime.docker.placement", place)
    monkeypatch.setattr(backend, "_docker", docker)
    with pytest.raises(RuntimeError, match="CPU set"):
        backend.start(RuntimeRef("docker", "img", {"cpu_policy": "pinned", "cpus": 1}))
    assert calls[-1] == ("rm", "--force", calls[0][3])


def test_selection_prefers_a_node_that_can_fit_the_whole_request():
    topology = {0: ("a", 0), 2: ("b", 1), 3: ("c", 1), 4: ("d", 0)}
    assert _cpu.choose_cpus(topology, [{4}], 2) == {2, 3}


def test_disappearing_containers_across_multiple_inspections():
    running = ["one", "two", "three", "four", "five"]

    def docker(*args):
        if args[0] == "ps":
            return "\n".join(running)
        if len(running) > 1:
            raise RuntimeError("No such container: " + running.pop())
        return "5"

    assert _cpu._bindings(docker) == [{5}]


@pytest.mark.parametrize("message", ["permission denied", "No such container: unchanged"])
def test_inspect_errors_are_not_silenced(message):
    def docker(*args):
        if args[0] == "ps":
            return "unchanged"
        raise RuntimeError(message)

    with pytest.raises(RuntimeError, match=message):
        _cpu._bindings(docker)


def test_partial_remote_reply_is_bounded(monkeypatch):
    @contextmanager
    def stalled(cmd):
        script = "import sys; print('{', end='', flush=True); sys.stdin.read()"
        with open_pipe([sys.executable, "-c", script]) as process:
            yield process

    open_pipe = _cpu.open_pipe
    monkeypatch.setattr(_cpu, "open_pipe", stalled)
    with pytest.raises(TimeoutError):
        with _cpu.placement(DockerBackend(host="ssh://server"), 1, 0.3):
            pytest.fail("incomplete topology")


def test_effective_affinity_must_match_even_when_inspect_succeeds(monkeypatch):
    backend = DockerBackend()
    calls = []

    @contextmanager
    def place(*args):
        yield {6, 7}, 10

    def docker(*args, **kwargs):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps(
                [{"Mounts": [], "State": {"Running": True}, "HostConfig": {"CpusetCpus": "6,7"}}]
            )
        return "id"

    monkeypatch.setattr("envweaver.runtime.docker.placement", place)
    monkeypatch.setattr(backend, "_docker", docker)
    monkeypatch.setattr(backend, "exec", lambda *a: (0, "6\n", ""))
    with pytest.raises(RuntimeError, match="Expected CPU set"):
        backend.start(RuntimeRef("docker", "img", {"cpu_policy": "pinned", "cpus": 2}))
    assert calls[-1] == ("rm", "--force", calls[0][3])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux host lock")
def test_failed_docker_run_releases_lock(monkeypatch):
    backend = DockerBackend()
    calls = []

    def docker(*args, **kwargs):
        calls.append(args)
        if args[0] == "run":
            raise RuntimeError("image unavailable")
        return ""

    monkeypatch.setattr(backend, "_docker", docker)
    with pytest.raises(RuntimeError, match="image unavailable"):
        backend.start(RuntimeRef("docker", "img", {"cpu_policy": "pinned", "cpus": 1}))
    assert calls[-1][:2] == ("rm", "--force")
    with _cpu.placement(backend, 1, 5) as (cpus, _):
        assert len(cpus) == 1


def test_manual_binding_unchanged_without_pinning():
    assert _cpu.cpu_count({"cpus": 2, "args": ["--cpuset-cpus=4,7"]}) is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux host lock")
def test_lost_lock_after_launch_removes_unconfirmed_container(monkeypatch):
    backend = DockerBackend()
    calls = []
    guards = []
    open_pipe = _cpu.open_pipe

    @contextmanager
    def track_guard(cmd):
        with open_pipe(cmd) as process:
            guards.append(process)
            yield process

    def docker(*args, **kwargs):
        calls.append(args)
        if args[0] == "run":
            guards[0].kill()
            guards[0].wait(timeout=3)
            return "container-id"
        return ""

    monkeypatch.setattr(_cpu, "open_pipe", track_guard)
    monkeypatch.setattr(backend, "_docker", docker)
    with pytest.raises(RuntimeError, match="Lost Docker CPU placement lock"):
        backend.start(RuntimeRef("docker", "img", {"cpu_policy": "pinned", "cpus": 1}))
    assert [c[0] for c in calls] == ["ps", "run", "rm"]
    assert calls[-1] == ("rm", "--force", calls[1][3])
