"""CPU placement for Docker. Only pinned launches need to coordinate."""

import json
import math
import selectors
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from .._io.process import open_pipe
from .._io.retry import connection_error
from .._io.ssh_transport import command_args
from .._util import positive
from ..errors import RuntimeError


def cpu_count(config):
    policy = config.get("cpu_policy", "quota")
    if policy == "quota":
        return None
    if policy != "pinned":
        raise ValueError("cpu_policy must be 'quota' or 'pinned'")
    cpus = config.get("cpus")
    positive(cpus, "cpus")
    for arg in config.get("args", []):
        if str(arg).partition("=")[0] in {"--cpuset-cpus", "--cpus", "--cpu-quota", "--cpu-period"}:
            raise ValueError(f"cpu_policy='pinned' conflicts with Docker argument {arg}")
    return math.ceil(cpus)


def parse_cpus(value):
    cpus = set()
    for part in value.split(","):
        start, sep, end = part.partition("-")
        if not sep:
            end = start
        if not start.isdecimal() or not end.isdecimal() or int(start) > int(end):
            raise ValueError(f"Invalid Docker CPU set: {value!r}")
        cpus.update(range(int(start), int(end) + 1))
    return cpus


def choose_cpus(topology, bindings, count):
    """Prefer free CPUs, separate physical cores, then locality within a NUMA node."""
    if count > len(topology):
        raise ValueError(f"Requested {count} pinned CPUs, only {len(topology)} available")
    usage = Counter(cpu for binding in bindings for cpu in binding if cpu in topology)
    core_usage = Counter()
    for cpu, load in usage.items():
        core_usage[topology[cpu][0]] += load
    # Avoid starting on a nearly full node when another can fit the entire request.
    free_cores = Counter()
    for core, node in {tuple(entry) for entry in topology.values()}:
        if not core_usage[core]:
            free_cores[node] += 1
    chosen = set()
    cores = set()
    nodes = Counter()

    def rank(cpu):
        core, node = topology[cpu]
        return (
            usage[cpu],
            core in cores,
            core_usage[core],
            -nodes[node],
            -min(count, free_cores[node]),
            cpu,
        )

    for _ in range(count):
        cpu = min(topology.keys() - chosen, key=rank)
        core, node = topology[cpu]
        chosen.add(cpu)
        cores.add(core)
        nodes[node] += 1
    return chosen


def _bindings(docker):
    # Take a snapshot under the placement lock. Concurrent removals are normal.
    ids = docker("ps", "--quiet", "--no-trunc").split()
    bindings = []
    for offset in range(0, len(ids), 256):
        batch = ids[offset : offset + 256]
        while batch:
            try:
                output = docker(
                    "inspect",
                    "--type",
                    "container",
                    "--format",
                    "{{.HostConfig.CpusetCpus}}",
                    *batch,
                )
            except RuntimeError as error:
                if "no such container" not in str(error).lower():
                    raise
                # Retry only if the batch actually shrank, within the launch deadline.
                running = set(docker("ps", "--quiet", "--no-trunc").split())
                remaining = [cid for cid in batch if cid in running]
                if len(remaining) == len(batch):
                    raise
                batch = remaining
            else:
                bindings.extend(parse_cpus(line) for line in output.splitlines() if line.strip())
                break
    return bindings


def _read_topology(guard, remote, remaining):
    # SSH can deliver a partial line and stall. Bound the entire read, including stderr.
    data = bytearray()
    errors = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(guard.stdout, selectors.EVENT_READ, data)
        selector.register(guard.stderr, selectors.EVENT_READ, errors)
        while not data.endswith(b"\n"):
            events = selector.select(remaining())
            if not events:
                raise TimeoutError("Timed out acquiring Docker CPU placement lock")
            for key, _ in events:
                chunk = key.fileobj.read1(65536)
                if chunk:
                    key.data.extend(chunk)
                else:
                    selector.unregister(key.fileobj)
            if not selector.get_map():
                message = errors.decode(errors="replace")
                if remote and guard.wait(timeout=remaining()) == 255:
                    raise connection_error(message)
                raise RuntimeError(f"Cannot read Docker host CPU topology: {message}")
    try:
        return {int(k): v for k, v in json.loads(data).items()}
    except (ValueError, AttributeError) as error:
        raise RuntimeError("Invalid Docker host CPU topology") from error


@contextmanager
def placement(backend, count, timeout):
    """Hold the target host lock until Docker has published the new container."""
    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Timed out starting a pinned Docker container")
        return seconds

    def docker(*args):
        return backend._docker(*args, host=backend.host, timeout=remaining())

    source = Path(__file__).with_name("_cpu_host.py").read_text()
    if backend.host:
        cmd = command_args(backend.host, ["python3", "-I", "-c", source], ssh_options=backend.ssh)
    else:
        cmd = [sys.executable, "-I", "-c", source]
    with open_pipe(cmd) as guard:
        topology = _read_topology(guard, backend.host, remaining)
        cpus = choose_cpus(topology, _bindings(docker), count)
        if guard.poll() is not None:
            raise RuntimeError("Lost Docker CPU placement lock")
        yield cpus, remaining()
        if guard.poll() is not None:
            raise RuntimeError("Lost Docker CPU placement lock")
