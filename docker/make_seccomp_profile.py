#!/usr/bin/env python3
"""Build docker/seccomp-bwrap.json: Docker's default seccomp profile plus only what bubblewrap needs.

Bob's sandboxes (Codex's shell, Claude's shell, plugin runs) are bubblewrap (`bwrap`) inside the
container. Docker's default profile blocks the namespace calls bwrap makes unless the container
has CAP_SYS_ADMIN. This keeps every other rule of the default profile and allows just those calls,
so the container needs no extra capabilities and the default filter stays in force.

Regenerate after a Docker upgrade:
  curl -fsSLo /tmp/default.json \
    https://raw.githubusercontent.com/moby/moby/docker-v<VERSION>/vendor/github.com/moby/profiles/seccomp/default.json
  python3 docker/make_seccomp_profile.py /tmp/default.json > docker/seccomp-bwrap.json
"""

from __future__ import annotations

import json
import sys

# clone with namespace flags, entering and creating namespaces, and building the sandbox's own
# mount tree. Nothing else from the CAP_SYS_ADMIN group (bpf, perf, quotas, host names) is added.
BWRAP_SYSCALLS = ["clone", "mount", "pivot_root", "setns", "umount", "umount2", "unshare"]


def build(default: dict) -> dict:
    profile = dict(default)
    profile["syscalls"] = list(default["syscalls"]) + [{"names": BWRAP_SYSCALLS, "action": "SCMP_ACT_ALLOW"}]
    return profile


if __name__ == "__main__":
    with open(sys.argv[1]) as handle:
        print(json.dumps(build(json.load(handle)), indent=2))
