"""Build a self-contained HTML report from every stored benchmark job.

    python benchmark/report.py --results results/ --out report.html [--summary-md summary.md]

Reads ``results/<run_id>-<attempt>/*.json`` (written by collect_metrics.py) and the
JUnit files they reference. Plots are inline SVG; the page needs no network access.
"""

from __future__ import annotations

import argparse
import io
import json
import random
import statistics
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from jinja2 import Environment, FileSystemLoader, select_autoescape  # noqa: E402

SUPPORTED_SCHEMAS = {1}
BASELINE = "intel-osx64"
ROSETTA = "arm-rosetta-osx64"
CONFIG_ORDER = [BASELINE, ROSETTA, "arm-native-arm64"]
CONFIG_COLORS = {BASELINE: "#1f77b4", ROSETTA: "#d62728", "arm-native-arm64": "#2ca02c"}
CONFIG_SHORT = {BASELINE: "Intel", ROSETTA: "Rosetta", "arm-native-arm64": "ARM native"}
GROUP_ORDER = ["serial", "parallel"]
CACHE_ORDER = ["cold", "warm"]
METRICS = [("total", "Total job time"), ("setup", "Setup time"), ("test", "Test time")]
PER_TEST_LIMIT = 300
TEMPLATES = Path(__file__).parent / "templates"

plt.rcParams.update({"svg.fonttype": "none", "svg.hashsalt": "benchmark", "font.size": 9})


@dataclass
class Job:
    data: dict
    path: Path
    issues: list[str] = field(default_factory=list)

    def __getattr__(self, name):
        try:
            return self.__dict__["data"][name]
        except KeyError:
            raise AttributeError(name) from None

    @property
    def run_key(self) -> str:
        return f"{self.data.get('run_id')}-{self.data.get('run_attempt')}"

    @property
    def dispatched(self) -> datetime | None:
        return parse_time(self.data.get("dispatched_at"))

    def metric(self, name: str) -> float | None:
        return {
            "total": self.data.get("job_seconds"),
            "setup": self.data.get("setup_seconds"),
            "test": self.data.get("test_seconds"),
        }[name]

    @property
    def excluded(self) -> bool:
        return any(not issue.startswith("missing") for issue in self.issues)


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize(data: dict) -> dict:
    """Fill fields that older or partial records may lack."""
    data.setdefault("suite", "unknown")
    data.setdefault("cache_mode", "cold")
    data.setdefault("cache_hit", False)
    data.setdefault("arch", {})
    data.setdefault("resources", {})
    data.setdefault("versions", {})
    data.setdefault("phases", {})
    data.setdefault("conda_build_sha", "unknown")
    for key in ("job_seconds", "setup_seconds", "test_seconds", "pytest_exit_code", "junit_file"):
        data.setdefault(key, None)
    return data


def load_jobs(results: Path) -> tuple[list[Job], list[dict]]:
    jobs: list[Job] = []
    rejected: list[dict] = []
    for path in sorted(results.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            rejected.append({"file": str(path.relative_to(results)), "reason": f"unreadable: {exc}"})
            continue
        if not isinstance(data, dict) or "config" not in data:
            continue
        version = data.get("schema_version")
        if version not in SUPPORTED_SCHEMAS:
            rejected.append(
                {"file": str(path.relative_to(results)), "reason": f"unsupported schema_version {version!r}"}
            )
            continue
        job = Job(normalize(data), path)
        job.issues = quality_issues(job)
        jobs.append(job)
    return jobs, rejected


def quality_issues(job: Job) -> list[str]:
    d = job.data
    issues = []
    if d["cache_mode"] == "warm" and not d["cache_hit"]:
        issues.append("warm cache miss")
    verified = d["arch"].get("verified")
    if verified is False:
        issues.append("arch verification failed")
    elif verified is None:
        issues.append("arch not verified")
    code = d["pytest_exit_code"]
    if code is None:
        issues.append("tests did not run")
    elif code not in (0, 1):
        issues.append(f"pytest exit code {code}")
    if d["job_seconds"] is None:
        issues.append("missing job timing")
    if d["test_seconds"] is None or d["setup_seconds"] is None:
        issues.append("missing phase timing")
    return issues


def stats(values: list[float]) -> dict | None:
    if not values:
        return None
    values = sorted(values)
    result = {"n": len(values), "median": statistics.median(values), "min": values[0], "max": values[-1]}
    if len(values) >= 2:
        q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
        result["iqr"] = q3 - q1
    else:
        result["iqr"] = None
    return result


def median_or_none(values) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def ordered(values, order):
    present = set(values)
    return [v for v in order if v in present] + sorted(present - set(order))


def summary_rows(jobs: list[Job]) -> list[dict]:
    valid = [j for j in jobs if not j.excluded]
    groups: dict[tuple, list[Job]] = defaultdict(list)
    for job in valid:
        groups[(job.suite, job.group, job.cache_mode, job.config)].append(job)

    rows = []
    for (suite, group, cache, config), members in groups.items():
        row = {"suite": suite, "group": group, "cache": cache, "config": config, "n": len(members)}
        for metric, _ in METRICS:
            row[metric] = stats([v for v in (j.metric(metric) for j in members) if v is not None])
        row["ncpu"] = median_or_none(j.resources.get("ncpu") for j in members)
        mem = median_or_none(j.resources.get("memsize") for j in members)
        row["mem_gb"] = mem / 2**30 if mem else None
        row["workers"] = median_or_none(j.resources.get("xdist_workers") for j in members)
        rows.append(row)

    baseline = {(r["suite"], r["group"], r["cache"]): r for r in rows if r["config"] == BASELINE}
    for row in rows:
        base = baseline.get((row["suite"], row["group"], row["cache"]))
        row["delta"] = {}
        for metric, _ in METRICS:
            mine, ref = row[metric], base[metric] if base else None
            if row["config"] != BASELINE and mine and ref and ref["median"]:
                row["delta"][metric] = (mine["median"] / ref["median"] - 1) * 100
            else:
                row["delta"][metric] = None

    def sort_key(r):
        return (
            r["suite"],
            index_of(r["group"], GROUP_ORDER),
            index_of(r["cache"], CACHE_ORDER),
            index_of(r["config"], CONFIG_ORDER),
        )

    return sorted(rows, key=sort_key)


def index_of(value, order) -> int:
    return order.index(value) if value in order else len(order)


def svg_of(fig) -> str:
    buf = io.StringIO()
    fig.savefig(buf, format="svg", bbox_inches="tight", metadata={"Date": None})
    plt.close(fig)
    text = buf.getvalue()
    return text[text.find("<svg") :]


def facets(jobs: list[Job]) -> tuple[list[str], list[str]]:
    return ordered({j.group for j in jobs}, GROUP_ORDER), ordered({j.cache_mode for j in jobs}, CACHE_ORDER)


def boxstrip_plot(jobs: list[Job], metric: str, title: str) -> str | None:
    valid = [j for j in jobs if not j.excluded and j.metric(metric) is not None]
    if not valid:
        return None
    groups, caches = facets(valid)
    configs = ordered({j.config for j in valid}, CONFIG_ORDER)
    fig, axes = plt.subplots(
        len(groups), len(caches), figsize=(3.6 * len(caches), 2.8 * len(groups)), squeeze=False, sharey="row",
        layout="constrained",
    )
    rng = random.Random(0)
    for r, group in enumerate(groups):
        for c, cache in enumerate(caches):
            ax = axes[r][c]
            data = [
                [j.metric(metric) / 60 for j in valid if j.group == group and j.cache_mode == cache and j.config == cfg]
                for cfg in configs
            ]
            positions = [i for i, d in enumerate(data) if d]
            if positions:
                ax.boxplot(
                    [data[i] for i in positions], positions=positions, widths=0.5, showfliers=False,
                    medianprops={"color": "black"},
                )
            for i, values in enumerate(data):
                xs = [i + rng.uniform(-0.12, 0.12) for _ in values]
                ax.scatter(xs, values, s=14, alpha=0.75, color=CONFIG_COLORS.get(configs[i], "gray"), zorder=3)
            ax.set_xticks(range(len(configs)))
            ax.set_xticklabels([CONFIG_SHORT.get(cfg, cfg) for cfg in configs], fontsize=8)
            ax.set_xlim(-0.6, len(configs) - 0.4)
            ax.set_title(f"{group} · {cache}")
            ax.grid(axis="y", alpha=0.3)
            if c == 0:
                ax.set_ylabel("minutes")
    fig.suptitle(title)
    return svg_of(fig)


def timeseries_plot(jobs: list[Job]) -> str | None:
    valid = [j for j in jobs if not j.excluded and j.test_seconds is not None and j.dispatched]
    if not valid:
        return None
    groups, caches = facets(valid)
    configs = ordered({j.config for j in valid}, CONFIG_ORDER)
    fig, axes = plt.subplots(
        len(groups), len(caches), figsize=(4.2 * len(caches), 2.6 * len(groups)), squeeze=False, sharex=True,
        layout="constrained",
    )
    for r, group in enumerate(groups):
        for c, cache in enumerate(caches):
            ax = axes[r][c]
            for cfg in configs:
                by_dispatch: dict[datetime, list[float]] = defaultdict(list)
                for j in valid:
                    if j.group == group and j.cache_mode == cache and j.config == cfg:
                        by_dispatch[j.dispatched].append(j.test_seconds / 60)
                if not by_dispatch:
                    continue
                color = CONFIG_COLORS.get(cfg)
                for when, ys in by_dispatch.items():
                    ax.scatter([when] * len(ys), ys, s=10, alpha=0.5, color=color)
                xs = sorted(by_dispatch)
                ax.plot(
                    xs, [statistics.median(by_dispatch[x]) for x in xs], lw=1.2, marker="o", ms=3,
                    color=color, label=cfg,
                )
            ax.set_title(f"{group} · {cache}")
            ax.grid(alpha=0.3)
            if len({j.dispatched for j in valid}) > 1:
                locator = mdates.AutoDateLocator(maxticks=6)
                ax.xaxis.set_major_locator(locator)
                ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
            else:
                ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d"))
            if c == 0:
                ax.set_ylabel("test minutes")
    legend = {}
    for ax in axes.flat:
        for handle, label in zip(*ax.get_legend_handles_labels()):
            legend.setdefault(label, handle)
    if legend:
        fig.legend(legend.values(), legend.keys(), loc="outside lower center", ncol=len(legend))
    fig.suptitle("Test time by dispatch date (line: median per dispatch)")
    return svg_of(fig)


def nodeid(classname: str, name: str) -> str:
    parts = classname.split(".") if classname else []
    cls = []
    while parts and parts[-1][:1].isupper():
        cls.insert(0, parts.pop())
    module = "/".join(parts) + ".py" if parts else "?"
    return "::".join([module, *cls, name])


def read_junit(job: Job) -> list[tuple[str, str, str, float]]:
    """Return (nodeid, outcome, detail, seconds) for each test case in the job's JUnit file."""
    if not job.junit_file:
        return []
    path = job.path.parent / job.junit_file
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return []
    cases = []
    for case in root.iter("testcase"):
        tags = {child.tag: child for child in case}
        if "error" in tags:
            outcome, detail = "error", ""
        elif "failure" in tags:
            outcome, detail = "failed", ""
        elif "skipped" in tags:
            skipped = tags["skipped"]
            outcome = "xfailed" if skipped.get("type") == "pytest.xfail" else "skipped"
            detail = skipped.get("message", "")
        else:
            outcome, detail = "passed", ""
        try:
            seconds = float(case.get("time", "0"))
        except ValueError:
            seconds = 0.0
        cases.append((nodeid(case.get("classname", ""), case.get("name", "")), outcome, detail, seconds))
    return cases


def per_test_tables(jobs: list[Job], junit: dict[int, list]) -> list[dict]:
    tables = []
    valid = [j for j in jobs if not j.excluded]
    for cache in ordered({j.cache_mode for j in valid}, CACHE_ORDER):
        durations: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        for job in valid:
            if job.cache_mode != cache:
                continue
            for test, outcome, _, seconds in junit[id(job)]:
                if outcome in ("passed", "failed", "error"):
                    durations[test][job.config].append(seconds)
        configs = ordered({c for per in durations.values() for c in per}, CONFIG_ORDER)
        rows = []
        for test, per in durations.items():
            medians = {cfg: median_or_none(per.get(cfg, [])) for cfg in configs}
            base, ros = medians.get(BASELINE), medians.get(ROSETTA)
            ratio = ros / base if base and ros is not None and base > 0 else None
            rows.append({"test": test, "medians": medians, "ratio": ratio})
        rows.sort(key=lambda r: (r["ratio"] is None, -(r["ratio"] or 0), r["test"]))
        tables.append(
            {"cache": cache, "configs": configs, "rows": rows[:PER_TEST_LIMIT], "total": len(rows)}
        )
    return tables


def outcome_diff(jobs: list[Job], junit: dict[int, list]) -> list[dict]:
    usable = [
        j for j in jobs
        if not any(i.startswith(("arch", "pytest exit", "tests did not")) for i in j.issues)
    ]
    outcomes: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    for job in usable:
        if job.config not in (BASELINE, ROSETTA):
            continue
        for test, outcome, detail, _ in junit[id(job)]:
            label = outcome if not detail or outcome == "passed" else f"{outcome}: {detail[:160]}"
            outcomes[test][job.config][label] += 1
    rows = []
    for test, per in outcomes.items():
        if set(per[BASELINE]) != set(per[ROSETTA]):
            rows.append({"test": test, "intel": dict(per[BASELINE]), "rosetta": dict(per[ROSETTA])})
    rows.sort(key=lambda r: r["test"])
    return rows


def sha_sections(jobs: list[Job]) -> list[dict]:
    by_sha: dict[str, list[Job]] = defaultdict(list)
    for job in jobs:
        by_sha[job.conda_build_sha].append(job)

    def latest(sha):
        times = [j.dispatched for j in by_sha[sha] if j.dispatched]
        return max(times) if times else datetime.min.replace(tzinfo=timezone.utc)

    sections = []
    for sha in sorted(by_sha, key=latest, reverse=True):
        members = by_sha[sha]
        junit = {id(j): read_junit(j) for j in members}
        sections.append(
            {
                "sha": sha,
                "short": sha[:10],
                "jobs": len(members),
                "runs": len({j.run_key for j in members}),
                "configs": ordered({j.config for j in members}, CONFIG_ORDER),
                "summary": summary_rows(members),
                "plots": [boxstrip_plot(members, m, title) for m, title in METRICS],
                "timeseries": timeseries_plot(members),
                "per_test": per_test_tables(members, junit),
                "outcomes": outcome_diff(members, junit),
                "quality": [
                    {"job": j, "issues": j.issues, "excluded": j.excluded}
                    for j in sorted(members, key=lambda j: (j.run_key, j.data.get("label", "")))
                    if j.issues
                ],
            }
        )
    return sections


def fmt_seconds(value) -> str:
    if value is None:
        return "–"
    minutes, seconds = divmod(int(round(value)), 60)
    return f"{minutes}m{seconds:02d}s"


def fmt_pct(value) -> str:
    return "–" if value is None else f"{value:+.1f}%"


def fmt_num(value, digits=0) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def summary_markdown(section: dict | None) -> str:
    if not section:
        return "No benchmark results found.\n"
    lines = [
        f"### Benchmark summary for conda-build `{section['short']}`",
        "",
        f"{section['runs']} run(s), {section['jobs']} job(s). Median total job time per configuration.",
        "",
        "| suite | group | cache | config | n | median total | Δ vs Intel | median test | Δ vs Intel |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in section["summary"]:
        total, test = row["total"], row["test"]
        lines.append(
            f"| {row['suite']} | {row['group']} | {row['cache']} | {row['config']} | {row['n']} "
            f"| {fmt_seconds(total and total['median'])} | {fmt_pct(row['delta']['total'])} "
            f"| {fmt_seconds(test and test['median'])} | {fmt_pct(row['delta']['test'])} |"
        )
    excluded = sum(1 for q in section["quality"] if q["excluded"])
    if excluded:
        lines += ["", f"{excluded} job(s) excluded from stats; see the data-quality section of the report."]
    return "\n".join(lines) + "\n"


def render(jobs: list[Job], rejected: list[dict]) -> tuple[str, list[dict]]:
    sections = sha_sections(jobs)
    times = [j.dispatched for j in jobs if j.dispatched]
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"]))
    env.filters.update(secs=fmt_seconds, pct=fmt_pct, num=fmt_num)
    html = env.get_template("report.html.j2").render(
        generated=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        runs=len({j.run_key for j in jobs}),
        jobs=len(jobs),
        first=min(times).strftime("%Y-%m-%d") if times else None,
        last=max(times).strftime("%Y-%m-%d") if times else None,
        sections=sections,
        rejected=rejected,
        metrics=METRICS,
        baseline=BASELINE,
        rosetta=ROSETTA,
        per_test_limit=PER_TEST_LIMIT,
    )
    return html, sections


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--summary-md", type=Path)
    ns = parser.parse_args(argv)

    jobs, rejected = load_jobs(ns.results) if ns.results.is_dir() else ([], [])
    html, sections = render(jobs, rejected)
    ns.out.write_text(html, encoding="utf-8")
    if ns.summary_md:
        ns.summary_md.write_text(summary_markdown(sections[0] if sections else None), encoding="utf-8")
    print(f"wrote {ns.out}: {len(jobs)} job(s), {len(sections)} conda-build SHA(s), {len(rejected)} rejected file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
