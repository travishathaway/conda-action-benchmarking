"""Per-job metrics for the Rosetta macOS benchmark.

``job``    runs at the end of every bench job and writes ``<label>.json`` plus a copy
           of the JUnit file into ``--out-dir``.
``enrich`` runs in the collect job: it adds GitHub job start/completion times to
           each JSON and copies the files into the results directory.

Must stay compatible with the macOS system Python (3.9).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 1

# Phases in the order the bench job records them. Only "tests" counts as test time;
# everything else is setup.
PHASES = [
    "checkout",
    "rosetta",
    "cache_restore",
    "setup_miniconda",
    "sdk",
    "conda_install",
    "install_self",
    "verify",
    "select",
    "tests",
]


def label_for(config: str, group: str, cache: str, rep: int) -> str:
    return f"{config}-{group}-{cache}-r{rep}"


def job_name_for(config: str, group: str, cache: str, rep: int) -> str:
    # Must match the bench job's `name:` in benchmark.yml.
    return f"bench {config} {group} {cache} r{rep}"


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_timings(path: Path) -> list[tuple[str, int]]:
    marks: list[tuple[str, int]] = []
    if not path.is_file():
        return marks
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and value.strip().isdigit():
            marks.append((name.strip(), int(value)))
    return marks


def phase_durations(marks: list[tuple[str, int]]) -> dict[str, float | None]:
    """Each mark is the epoch at which a phase ended; it started at the previous mark."""
    phases: dict[str, float | None] = {name: None for name in PHASES}
    for (_, prev), (name, epoch) in zip(marks, marks[1:]):
        phases[name] = float(epoch - prev)
    return phases


def junit_counts(path: Path) -> dict[str, int] | None:
    if not path.is_file():
        return None
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return None
    counts = {"passed": 0, "failed": 0, "skipped": 0, "error": 0, "xfailed": 0}
    for case in root.iter("testcase"):
        counts[testcase_outcome(case)[0]] += 1
    return counts


def testcase_outcome(case: ET.Element) -> tuple[str, str]:
    """Return (outcome, detail). A setup/teardown error outranks a failure."""
    tags = {child.tag: child for child in case}
    if "error" in tags:
        return "error", tags["error"].get("message", "")
    if "failure" in tags:
        return "failed", tags["failure"].get("message", "")
    if "skipped" in tags:
        skipped = tags["skipped"]
        if skipped.get("type") == "pytest.xfail":
            return "xfailed", skipped.get("message", "")
        return "skipped", skipped.get("message", "")
    return "passed", ""


def to_int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def cmd_job(ns: argparse.Namespace) -> int:
    bench = ns.bench_dir
    label = label_for(ns.config, ns.group, ns.cache_mode, ns.rep)
    ns.out_dir.mkdir(parents=True, exist_ok=True)

    phases = phase_durations(read_timings(bench / "timings.env"))
    setup_parts = [v for k, v in phases.items() if k != "tests" and v is not None]
    test_seconds = phases.get("tests")

    junit_src = bench / "junit.xml"
    junit_file = None
    if junit_src.is_file():
        junit_file = f"{label}.junit.xml"
        shutil.copyfile(junit_src, ns.out_dir / junit_file)

    exit_code = None
    if (bench / "exit_code").is_file():
        exit_code = to_int((bench / "exit_code").read_text(encoding="utf-8"))

    arch = read_json(bench / "arch.json") or {}
    data = {
        "schema_version": SCHEMA_VERSION,
        "run_id": ns.run_id,
        "run_attempt": ns.run_attempt,
        "dispatched_at": ns.dispatched_at,
        "conda_build_sha": ns.sha,
        "config": ns.config,
        "runner_label": ns.runner_label,
        "group": ns.group,
        "suite": ns.suite,
        "cache_mode": ns.cache_mode,
        "cache_hit": (ns.cache_hit or "").strip().lower() == "true",
        "rep": ns.rep,
        "label": label,
        "job_name": job_name_for(ns.config, ns.group, ns.cache_mode, ns.rep),
        "arch": {
            "machine": arch.get("machine"),
            "translated": arch.get("translated"),
            "conda_subdir": arch.get("conda_subdir"),
            "python_file": arch.get("python_file"),
            "expected": arch.get("expected"),
            "verified": arch.get("verified"),
        },
        "resources": read_json(bench / "resources.json") or {},
        "versions": read_json(bench / "versions.json") or {},
        "phases": phases,
        "setup_seconds": float(sum(setup_parts)) if setup_parts else None,
        "test_seconds": test_seconds,
        "pytest_exit_code": exit_code,
        "counts": junit_counts(junit_src),
        "junit_file": junit_file,
        "selection": read_json(bench / "selection.json"),
        "job_started_at": None,
        "job_completed_at": None,
        "job_seconds": None,
    }
    out = ns.out_dir / f"{label}.json"
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"wrote {out}")
    return 0


def parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def read_jobs(path: Path) -> dict[str, tuple[str, str]]:
    """TSV of name, started_at, completed_at as produced by `gh api --jq ... | @tsv`."""
    jobs: dict[str, tuple[str, str]] = {}
    if not path.is_file():
        return jobs
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            jobs[parts[0]] = (parts[1], parts[2])
    return jobs


def find_job(jobs: dict[str, tuple[str, str]], name: str) -> tuple[str, str] | None:
    if name in jobs:
        return jobs[name]
    for job_name, times in jobs.items():
        if job_name.endswith(name) or name in job_name:
            return times
    return None


def cmd_enrich(ns: argparse.Namespace) -> int:
    jobs = read_jobs(ns.jobs_tsv)
    ns.dest.mkdir(parents=True, exist_ok=True)
    count = 0
    for path in sorted(ns.artifacts.rglob("*.json")):
        data = read_json(path)
        if not data or "schema_version" not in data:
            continue
        times = find_job(jobs, data.get("job_name", ""))
        if times:
            started, completed = times
            start_dt, end_dt = parse_time(started), parse_time(completed)
            data["job_started_at"] = started or None
            data["job_completed_at"] = completed or None
            if start_dt and end_dt:
                data["job_seconds"] = (end_dt - start_dt).total_seconds()
        else:
            print(f"::warning::no job timing found for {data.get('job_name')}")
        (ns.dest / path.name).write_text(json.dumps(data, indent=2), encoding="utf-8")
        junit = data.get("junit_file")
        if junit and (path.parent / junit).is_file():
            shutil.copyfile(path.parent / junit, ns.dest / junit)
        count += 1
    print(f"enriched {count} job result(s) into {ns.dest}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    env = os.environ.get

    job = sub.add_parser("job", help="write the per-job JSON")
    job.add_argument("--bench-dir", type=Path, required=True)
    job.add_argument("--out-dir", type=Path, required=True)
    job.add_argument("--run-id", default=env("GITHUB_RUN_ID", ""))
    job.add_argument("--run-attempt", type=int, default=int(env("GITHUB_RUN_ATTEMPT", "1")))
    job.add_argument("--dispatched-at", default=env("BENCH_DISPATCHED_AT", ""))
    job.add_argument("--sha", default=env("BENCH_CB_SHA", ""))
    job.add_argument("--config", default=env("BENCH_CONFIG", ""))
    job.add_argument("--runner-label", default=env("BENCH_RUNNER", ""))
    job.add_argument("--group", default=env("BENCH_GROUP", ""))
    job.add_argument("--suite", default=env("BENCH_SUITE", ""))
    job.add_argument("--cache-mode", default=env("BENCH_CACHE", ""))
    job.add_argument("--cache-hit", default=env("BENCH_CACHE_HIT", ""))
    job.add_argument("--rep", type=int, default=int(env("BENCH_REP", "1")))
    job.set_defaults(func=cmd_job)

    enrich = sub.add_parser("enrich", help="add job timings and copy into results")
    enrich.add_argument("--artifacts", type=Path, required=True)
    enrich.add_argument("--jobs-tsv", type=Path, required=True)
    enrich.add_argument("--dest", type=Path, required=True)
    enrich.set_defaults(func=cmd_enrich)

    ns = parser.parse_args(argv)
    return ns.func(ns)


if __name__ == "__main__":
    sys.exit(main())
