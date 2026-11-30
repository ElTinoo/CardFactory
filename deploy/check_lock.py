"""Check that deploy/requirements.lock satisfies the dependencies declared in server/pyproject.toml.

    python deploy/check_lock.py        (needs the `packaging` module, installed with pytest)

The lock is produced by deploy/lock.sh; this catches a pyproject change without a new lock.
"""

import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    declared = tomllib.loads((ROOT / "server" / "pyproject.toml").read_text())["project"]["dependencies"]
    pins = {}
    for line in (ROOT / "deploy" / "requirements.lock").read_text().splitlines():
        line = line.split("#")[0].strip()
        if "==" in line:
            name, version = line.split("==", 1)
            pins[canonicalize_name(name)] = version.strip()
    problems = []
    for spec in declared:
        req = Requirement(spec)
        pinned = pins.get(canonicalize_name(req.name))
        if pinned is None:
            problems.append(f"{req.name}: missing from the lock")
        elif not req.specifier.contains(pinned, prereleases=True):
            problems.append(f"{req.name}: locked {pinned} does not satisfy {req.specifier}")
    for p in problems:
        print(f"error: {p}", file=sys.stderr)
    if problems:
        print("run deploy/lock.sh and commit deploy/requirements.lock", file=sys.stderr)
        return 1
    print(f"lock ok: {len(declared)} declared dependencies satisfied ({len(pins)} pinned packages)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
