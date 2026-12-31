"""Standard-library helper run on the Linux Docker host, including over SSH."""

import fcntl
import json
import os
import select
import stat
import sys
from pathlib import Path


def main():
    # One empty inode, no allocation ledger. Parent exit or a closed SSH pipe releases it.
    path = "/tmp/envweaver-docker-cpu.lock"
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    os.umask(0o022)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ValueError("Invalid CPU lock file")
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if select.select([sys.stdin], [], [], 0.05)[0]:
                return
    topology = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        root = Path("/sys/devices/system/cpu") / f"cpu{cpu}"
        siblings = (root / "topology/thread_siblings_list").read_text().strip()
        node = next(root.glob("node[0-9]*"), None)
        topology[cpu] = (siblings, node.name if node else None)
    print(json.dumps(topology), flush=True)
    sys.stdin.buffer.read(1)


if __name__ == "__main__":
    main()
