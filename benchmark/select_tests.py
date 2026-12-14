"""Resolve a section of curated-tests.txt to node IDs that exist at the checked-out SHA.

Run from the conda-build checkout with the test environment active. Unknown node
IDs make pytest abort, so they are dropped here and recorded in the selection JSON.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

COLLECT_ARGS = [
    "--collect-only",
    "-q",
    "--color=no",
    "-o",
    "addopts=",
    "-p",
    "no:cacheprovider",
    "-p",
    "no:rerunfailures",
]


def read_section(path: Path, group: str) -> list[str]:
    ids: list[str] = []
    current = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            continue
        if current == group:
            ids.append(line)
    return ids


def collect(args: list[str]) -> tuple[list[str], int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", *COLLECT_ARGS, *args],
        capture_output=True,
        text=True,
    )
    nodeids = [line.strip() for line in proc.stdout.splitlines() if "::" in line]
    return nodeids, proc.returncode, proc.stdout + proc.stderr


def matches(requested: str, collected: list[str]) -> bool:
    return any(c == requested or c.startswith(requested + "[") for c in collected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--curated", type=Path, required=True)
    parser.add_argument("--group", required=True)
    parser.add_argument("--marker", required=True)
    parser.add_argument("--out", type=Path, required=True, help="node IDs, one per line")
    parser.add_argument("--summary", type=Path, required=True, help="selection JSON")
    ns = parser.parse_args(argv)

    requested = read_section(ns.curated, ns.group)
    files = sorted({nodeid.split("::", 1)[0] for nodeid in requested})
    existing_files = [f for f in files if Path(f).is_file()]

    collected, code, output = collect(existing_files) if existing_files else ([], 5, "")
    if code not in (0, 5):
        print(output)
        print(f"warning: collection of curated files exited {code}", file=sys.stderr)

    found = [r for r in requested if matches(r, collected)]
    missing = [r for r in requested if r not in found]

    selected: list[str] = []
    if found:
        selected, code, output = collect(["-m", ns.marker, *found])
        if code not in (0, 5):
            print(output)
    deselected = [r for r in found if not matches(r, selected)]

    ns.out.write_text("".join(f"{nodeid}\n" for nodeid in found), encoding="utf-8")
    summary = {
        "group": ns.group,
        "marker": ns.marker,
        "requested": len(requested),
        "found": len(found),
        "missing": missing,
        "selected_tests": len(selected),
        "deselected_by_marker": deselected,
    }
    ns.summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"{ns.group}: {len(found)}/{len(requested)} curated IDs found, {len(selected)} tests selected")
    for nodeid in missing:
        print(f"::warning::curated test not found at this SHA: {nodeid}")
    for nodeid in deselected:
        print(f"::warning::curated test deselected by -m '{ns.marker}': {nodeid}")
    return 0 if selected else 2


if __name__ == "__main__":
    sys.exit(main())
