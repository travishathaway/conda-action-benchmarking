"""Build a self-contained HTML report from every stored benchmark job.

    python benchmark/report.py --results results/ --out report.html [--summary-md summary.md]

Reads ``results/<run_id>-<attempt>/*.json`` (written by collect_metrics.py) and the
JUnit files they reference. Charts are Plotly with plotly.js inlined, so the page
needs no network access.

The report answers one question first: how much slower or faster is conda-build's
osx-64 CI on Apple Silicon under Rosetta 2 than on Intel? The "Key findings"
section summarises that; everything below it is supporting detail.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import count
from pathlib import Path

import plotly.graph_objects as go
from jinja2 import Environment, FileSystemLoader, select_autoescape
from plotly.offline import get_plotlyjs
from plotly.subplots import make_subplots

SUPPORTED_SCHEMAS = {1}
BASELINE = "intel-osx64"
ROSETTA = "arm-rosetta-osx64"
NATIVE = "arm-native-arm64"
CONFIG_ORDER = [BASELINE, ROSETTA, NATIVE]
CONFIG_COLORS = {BASELINE: "#1f77b4", ROSETTA: "#d62728", NATIVE: "#2ca02c"}
CONFIG_SHORT = {BASELINE: "Intel", ROSETTA: "Rosetta", NATIVE: "ARM native"}
# key -> (reference, target); ratios are target / reference.
COMPARISONS = {
    "rosetta_vs_intel": (BASELINE, ROSETTA),
    "rosetta_vs_native": (NATIVE, ROSETTA),
    "native_vs_intel": (BASELINE, NATIVE),
}
GROUP_ORDER = ["serial", "parallel"]
CACHE_ORDER = ["cold", "warm"]
SUITE_ORDER = ["full", "curated"]
METRICS = [("total", "Total job time"), ("setup", "Setup time"), ("test", "Test time")]
# (key, label) for the ratio chart; "core" is test time x xdist workers.
RATIO_METRICS = [
    ("total", "Total job"),
    ("setup", "Setup"),
    ("test", "Tests (wall)"),
    ("core", "Tests (per worker)"),
]
RATIO_COLORS = {"total": "#444444", "setup": "#1f77b4", "test": "#d62728", "core": "#ff7f0e"}
PHASES = [
    ("checkout", "Checkout", "#c7d4e8"),
    ("rosetta", "Rosetta install", "#9e9ac8"),
    ("cache_restore", "Cache restore", "#a1d99b"),
    ("setup_miniconda", "setup-miniconda", "#6baed6"),
    ("sdk", "SDK", "#bcbddc"),
    ("conda_install", "conda install", "#2171b5"),
    ("install_self", "pip install -e", "#9ecae1"),
    ("verify", "Verify / info", "#dadaeb"),
    ("select", "Test selection", "#fdd0a2"),
    ("tests", "pytest", "#d62728"),
    ("other", "Runner overhead", "#e0e0e0"),
]
PER_TEST_LIMIT = 300
# Tests faster than this on Intel are dominated by noise; leave them out of ratio stats.
MIN_TEST_SECONDS = 0.5
BOOTSTRAP_SAMPLES = 2000
MIN_REPS_FOR_CI = 2
RECOMMENDED_REPS = 3
TEMPLATES = Path(__file__).parent / "templates"
PLOT_CONFIG = {"displaylogo": False, "responsive": True}
_div_ids = count()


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
        if name == "core":
            test, workers = self.data.get("test_seconds"), self.data["resources"].get("xdist_workers")
            return test * workers if test is not None and workers else None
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


# ---------------------------------------------------------------- statistics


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


def ratio_of_sums(pairs: list[tuple[list[float], list[float]]]) -> dict | None:
    """Ratio of summed medians, target over reference, with a bootstrap 95% CI.

    ``pairs`` holds one (reference values, target values) tuple per group, so the
    ratio for a whole CI run (serial + parallel) resamples each group separately.
    """
    pairs = [(r, t) for r, t in pairs if r and t]
    if not pairs:
        return None
    ref = sum(statistics.median(r) for r, _ in pairs)
    tgt = sum(statistics.median(t) for _, t in pairs)
    if ref <= 0:
        return None
    result = {
        "ref": ref,
        "tgt": tgt,
        "ratio": tgt / ref,
        "lo": None,
        "hi": None,
        "n": min(min(len(r), len(t)) for r, t in pairs),
    }
    if all(len(r) >= MIN_REPS_FOR_CI and len(t) >= MIN_REPS_FOR_CI for r, t in pairs):
        rng = random.Random(0)
        boots = []
        for _ in range(BOOTSTRAP_SAMPLES):
            b_ref = sum(statistics.median(rng.choices(r, k=len(r))) for r, _ in pairs)
            b_tgt = sum(statistics.median(rng.choices(t, k=len(t))) for _, t in pairs)
            if b_ref > 0:
                boots.append(b_tgt / b_ref)
        boots.sort()
        result["lo"] = boots[int(0.025 * len(boots))]
        result["hi"] = boots[int(0.975 * len(boots)) - 1]
    return result


def geomean(values: list[float]) -> float | None:
    values = [v for v in values if v and v > 0]
    return math.exp(statistics.fmean(math.log(v) for v in values)) if values else None


def ordered(values, order):
    present = set(values)
    return [v for v in order if v in present] + sorted(present - set(order))


def index_of(value, order) -> int:
    return order.index(value) if value in order else len(order)


def valid_jobs(jobs: list[Job]) -> list[Job]:
    return [j for j in jobs if not j.excluded]


def cells(jobs: list[Job]) -> dict[tuple, dict[str, list[Job]]]:
    """(suite, group, cache) -> config -> jobs that passed the quality checks."""
    out: dict[tuple, dict[str, list[Job]]] = defaultdict(lambda: defaultdict(list))
    for job in valid_jobs(jobs):
        out[(job.suite, job.group, job.cache_mode)][job.config].append(job)
    return out


def values(members: list[Job], metric: str) -> list[float]:
    return [v for v in (j.metric(metric) for j in members) if v is not None]


# ---------------------------------------------------------------- formatting


def fmt_seconds(value) -> str:
    if value is None:
        return "–"
    minutes, seconds = divmod(int(round(value)), 60)
    return f"{minutes}m{seconds:02d}s"


def fmt_pct(value) -> str:
    return "–" if value is None else f"{value:+.1f}%"


def fmt_num(value, digits=0) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def fmt_ratio(value) -> str:
    return "–" if value is None else f"{value:.2f}×"


def pct_change(ratio) -> float | None:
    return None if ratio is None else (ratio - 1) * 100


def describe_change(ratio, faster="faster", slower="slower") -> str:
    if ratio is None:
        return "no data"
    pct = abs(ratio - 1) * 100
    if pct < 0.5:
        return "about the same"
    return f"{pct:.1f}% {slower if ratio > 1 else faster}"


def fmt_ci(comp) -> str:
    if not comp or comp["lo"] is None:
        return "–"
    return f"{pct_change(comp['lo']):+.0f}% … {pct_change(comp['hi']):+.0f}%"


# ---------------------------------------------------------------- key findings


def ci_scopes(jobs: list[Job]) -> list[dict]:
    """One scope per (suite, cache): a whole CI run, i.e. serial + parallel together."""
    by_cell = cells(jobs)
    scopes = []
    for suite in ordered({k[0] for k in by_cell}, SUITE_ORDER):
        for cache in ordered({k[2] for k in by_cell if k[0] == suite}, CACHE_ORDER):
            groups = ordered({k[1] for k in by_cell if k[0] == suite and k[2] == cache}, GROUP_ORDER)
            per_group = {g: by_cell[(suite, g, cache)] for g in groups}
            scope = {"suite": suite, "cache": cache, "groups": groups, "comparisons": {}, "per_config": {}}
            for cfg in CONFIG_ORDER:
                if all(per_group[g].get(cfg) for g in groups):
                    totals = [median_or_none(values(per_group[g][cfg], "total")) for g in groups]
                    scope["per_config"][cfg] = {
                        "runner": sum(t for t in totals if t is not None) if all(totals) else None,
                        "wall": max(totals) if all(totals) else None,
                        "n": min(len(per_group[g][cfg]) for g in groups),
                    }
            scope["workers"] = {
                cfg: median_or_none(j.resources.get("xdist_workers") for g in groups for j in per_group[g].get(cfg, []))
                for cfg in CONFIG_ORDER
            }
            for key, (ref, tgt) in COMPARISONS.items():
                comp = {}
                for metric, _ in RATIO_METRICS:
                    comp[metric] = ratio_of_sums(
                        [(values(per_group[g].get(ref, []), metric), values(per_group[g].get(tgt, []), metric))
                         for g in groups]
                    )
                if any(comp.values()):
                    scope["comparisons"][key] = comp
            wall = [scope["per_config"].get(c, {}).get("wall") for c in (BASELINE, ROSETTA)]
            scope["wall_ratio"] = wall[1] / wall[0] if all(wall) else None
            scopes.append(scope)
    return scopes


def primary_scope(scopes: list[dict]) -> dict | None:
    """The scope closest to real CI: full suite over curated, warm cache over cold."""
    candidates = [s for s in scopes if "rosetta_vs_intel" in s["comparisons"]]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda s: (index_of(s["suite"], SUITE_ORDER), -index_of(s["cache"], CACHE_ORDER)),
    )


def cell_comparisons(jobs: list[Job]) -> list[dict]:
    """Rosetta vs Intel for every (suite, group, cache) cell and metric."""
    rows = []
    for (suite, group, cache), per in cells(jobs).items():
        if not per.get(BASELINE) or not per.get(ROSETTA):
            continue
        row = {"suite": suite, "group": group, "cache": cache, "n": min(len(per[BASELINE]), len(per[ROSETTA]))}
        for metric, _ in RATIO_METRICS:
            row[metric] = ratio_of_sums([(values(per[BASELINE], metric), values(per[ROSETTA], metric))])
        rows.append(row)
    rows.sort(key=lambda r: (index_of(r["suite"], SUITE_ORDER), index_of(r["cache"], CACHE_ORDER),
                             index_of(r["group"], GROUP_ORDER)))
    return rows


def per_test_summary(test_rows: dict[str, list[dict]]) -> list[dict]:
    """Per cache mode: how individual tests move between Intel and Rosetta."""
    out = []
    for cache, rows in test_rows.items():
        both = [
            r for r in rows
            if r["medians"].get(BASELINE) is not None and r["medians"].get(ROSETTA) is not None
            and r["medians"][BASELINE] >= MIN_TEST_SECONDS
        ]
        if not both:
            continue
        ratios = [r["medians"][ROSETTA] / r["medians"][BASELINE] for r in both]
        intel_sum = sum(r["medians"][BASELINE] for r in both)
        rosetta_sum = sum(r["medians"][ROSETTA] for r in both)
        by_ratio = sorted(both, key=lambda r: r["ratio"], reverse=True)
        out.append({
            "cache": cache,
            "n": len(both),
            "geomean": geomean(ratios),
            "median": statistics.median(ratios),
            "weighted": rosetta_sum / intel_sum if intel_sum else None,
            "slower": sum(1 for x in ratios if x > 1) / len(ratios),
            "slower_150": sum(1 for x in ratios if x > 1.5) / len(ratios),
            "slower_200": sum(1 for x in ratios if x > 2) / len(ratios),
            "top_slow": by_ratio[:5],
            "top_fast": [r for r in reversed(by_ratio) if r["ratio"] < 1][:3],
        })
    return out


def caveats(jobs: list[Job], scope: dict | None, outcomes: list[dict]) -> list[str]:
    notes = []
    valid = valid_jobs(jobs)
    by_cell = cells(jobs)
    reps = [len(per.get(c, [])) for per in by_cell.values() for c in (BASELINE, ROSETTA) if per.get(c)]
    if reps and min(reps) < MIN_REPS_FOR_CI:
        notes.append(
            f"Only {min(reps)} repetition per configuration in at least one group, so there is no estimate "
            f"of run-to-run noise and no confidence interval. Dispatch with repetitions ≥ {RECOMMENDED_REPS} "
            "before drawing conclusions from differences of a few percent."
        )
    elif reps and min(reps) < RECOMMENDED_REPS:
        notes.append(
            f"Only {min(reps)} repetitions in some groups; confidence intervals are wide. "
            f"{RECOMMENDED_REPS}+ repetitions are recommended."
        )
    cpus = {c: {j.resources.get("xdist_workers") for j in valid if j.config == c} for c in (BASELINE, ROSETTA)}
    if cpus[BASELINE] and cpus[ROSETTA] and cpus[BASELINE] != cpus[ROSETTA]:
        notes.append(
            f"Runners differ in size: Intel jobs used {fmt_set(cpus[BASELINE])} xdist workers, Rosetta jobs "
            f"{fmt_set(cpus[ROSETTA])}. Wall-clock test time therefore mixes per-core speed with core count; "
            "the “Tests per worker” figure (test time × workers) isolates per-core speed. CI cost and waiting "
            "time follow wall-clock, so the wall-clock numbers are the ones that matter for the decision."
        )
    caches = {j.cache_mode for j in valid}
    if caches == {"cold"}:
        notes.append(
            "Only cold-cache runs passed the checks. conda-build CI restores a package cache, so setup time "
            "in CI is closer to the warm numbers; dispatch with cache_mode=warm or both to measure it."
        )
    elif caches == {"warm"}:
        notes.append("Only warm-cache runs passed the checks; cold-cache cost is not measured.")
    if scope and scope["suite"] != "full":
        notes.append(
            f"Figures are for the {scope['suite']} test selection, not the full conda-build suite. Run "
            "suite=full to confirm the size of the difference on the real CI workload."
        )
    excluded = [j for j in jobs if j.excluded]
    if excluded:
        notes.append(f"{len(excluded)} job(s) were excluded by the data-quality checks (listed under Details).")
    if outcomes:
        notes.append(
            f"{len(outcomes)} test(s) had different outcomes on Rosetta and Intel; timing of those tests is "
            "not directly comparable (see Outcome differences)."
        )
    return notes


def fmt_set(values) -> str:
    return "/".join(str(v) for v in sorted(v for v in values if v is not None)) or "?"


def verdict(scope: dict | None) -> str | None:
    if not scope:
        return None
    comp = scope["comparisons"].get("rosetta_vs_intel", {})
    total, setup, test, core = comp.get("total"), comp.get("setup"), comp.get("test"), comp.get("core")
    if not total:
        return None
    text = (
        f"Running conda-build's osx-64 tests under Rosetta on Apple Silicon took "
        f"{describe_change(total['ratio'], 'less', 'more')} runner time per CI run than on Intel "
        f"({fmt_seconds(total['tgt'])} vs {fmt_seconds(total['ref'])}; {scope['suite']} suite, "
        f"{scope['cache']} cache)."
    )
    if setup and test:
        text += (
            f" Setup was {describe_change(setup['ratio'])} and the test run itself was "
            f"{describe_change(test['ratio'])}."
        )
    workers = scope.get("workers", {})
    w_intel, w_rosetta = workers.get(BASELINE), workers.get(ROSETTA)
    if test and core and w_intel and w_rosetta and w_intel != w_rosetta:
        text += (
            f" Per xdist worker the tests were {describe_change(core['ratio'])}: Intel runners ran "
            f"{w_intel:g} workers and Apple Silicon runners {w_rosetta:g}"
        )
        if abs(core["ratio"] - 1) < abs(test["ratio"] - 1) / 2:
            text += ", which explains most of the wall-clock test difference."
        else:
            text += "."
    return text


# ---------------------------------------------------------------- plots


def fig_html(fig: go.Figure, height: int | None = None) -> str:
    fig.update_layout(
        template="plotly_white",
        margin={"l": 60, "r": 20, "t": 70, "b": 50},
        font={"size": 12},
        **({"height": height} if height else {}),
    )
    return fig.to_html(
        full_html=False, include_plotlyjs=False, config=PLOT_CONFIG, div_id=f"plot-{next(_div_ids)}"
    )


def ratio_plot(rows: list[dict], scope: dict | None) -> str | None:
    """Rosetta / Intel ratio with 95% CI for each group x cache cell and metric."""
    entries = []
    if scope and "rosetta_vs_intel" in scope["comparisons"]:
        entries.append((f"<b>CI run ({scope['suite']}, {scope['cache']})</b>",
                        scope["comparisons"]["rosetta_vs_intel"]))
    entries += [(f"{r['group']} · {r['cache']} · {r['suite']}", r) for r in rows]
    if not entries:
        return None
    labels = [label for label, _ in entries]
    fig = go.Figure()
    for metric, name in RATIO_METRICS:
        xs, ys, lo, hi, text = [], [], [], [], []
        for label, comp in entries:
            c = comp.get(metric)
            if not c:
                continue
            xs.append(c["ratio"])
            ys.append(label)
            lo.append(c["ratio"] - c["lo"] if c["lo"] is not None else 0)
            hi.append(c["hi"] - c["ratio"] if c["hi"] is not None else 0)
            text.append(
                f"{name}: {fmt_ratio(c['ratio'])} ({fmt_pct(pct_change(c['ratio']))})<br>"
                f"Rosetta {fmt_seconds(c['tgt'])} vs Intel {fmt_seconds(c['ref'])}<br>"
                f"95% CI {fmt_ci(c)} · n={c['n']}"
            )
        if xs:
            fig.add_trace(go.Scatter(
                x=xs, y=ys, mode="markers", name=name, text=text, hoverinfo="text",
                marker={"size": 11, "color": RATIO_COLORS[metric], "symbol": "diamond"},
                error_x={"type": "data", "array": hi, "arrayminus": lo, "visible": True, "thickness": 1.5},
            ))
    fig.add_vline(x=1, line_dash="dash", line_color="#888")
    # Annotations on a log axis take log10 coordinates: x=0 is a ratio of 1.
    fig.add_annotation(x=0, y=1.0, yref="paper", text="no change", showarrow=False, yanchor="bottom",
                       font={"color": "#888"})
    fig.update_xaxes(type="log", title="Rosetta ÷ Intel (log scale; > 1 means Rosetta is slower)",
                     tickformat=".2f")
    fig.update_yaxes(categoryorder="array", categoryarray=list(reversed(labels)))
    fig.update_layout(title="How much slower or faster is Rosetta than Intel?", scattermode="group")
    return fig_html(fig, height=140 + 70 * len(labels))


def phase_plot(jobs: list[Job]) -> str | None:
    """Median seconds per phase, stacked, per config; one panel per group x cache."""
    by_cell = cells(jobs)
    keys = sorted(by_cell, key=lambda k: (index_of(k[0], SUITE_ORDER), index_of(k[2], CACHE_ORDER),
                                          index_of(k[1], GROUP_ORDER)))
    if not keys:
        return None
    fig = make_subplots(rows=len(keys), cols=1, shared_xaxes=True, vertical_spacing=0.08,
                        subplot_titles=[f"{g} · {c} · {s}" for s, g, c in keys])
    for row, key in enumerate(keys, start=1):
        per = by_cell[key]
        configs = ordered(per, CONFIG_ORDER)
        labels = [CONFIG_SHORT.get(c, c) for c in configs]
        medians = {c: {p: median_or_none(j.phases.get(p) for j in per[c]) or 0 for p, _, _ in PHASES[:-1]}
                   for c in configs}
        for c in configs:
            total = median_or_none(j.job_seconds for j in per[c])
            medians[c]["other"] = max(total - sum(medians[c].values()), 0) if total else 0
        for phase, name, color in PHASES:
            xs = [medians[c][phase] / 60 for c in configs]
            if not any(xs):
                continue
            fig.add_trace(go.Bar(
                y=labels, x=xs, orientation="h", name=name, marker_color=color, legendgroup=phase,
                showlegend=row == 1, hovertemplate=f"{name}: %{{x:.1f}} min<extra>%{{y}}</extra>",
            ), row=row, col=1)
    fig.update_layout(barmode="stack", title="Where the time goes (median minutes per phase)")
    fig.update_xaxes(title="minutes", row=len(keys), col=1)
    return fig_html(fig, height=160 + 170 * len(keys))


def per_test_scatter(test_rows: dict[str, list[dict]]) -> str | None:
    caches = [c for c, rows in test_rows.items()
              if any(r["medians"].get(BASELINE) and r["medians"].get(ROSETTA) for r in rows)]
    if not caches:
        return None
    fig = make_subplots(rows=1, cols=len(caches), subplot_titles=[f"{c} cache" for c in caches],
                        horizontal_spacing=0.08)
    lo, hi = math.inf, 0.0
    for col, cache in enumerate(caches, start=1):
        for group, symbol in (("serial", "circle"), ("parallel", "square")):
            pts = [r for r in test_rows[cache]
                   if r["group"] == group and r["medians"].get(ROSETTA)
                   and (r["medians"].get(BASELINE) or 0) >= MIN_TEST_SECONDS]
            if not pts:
                continue
            xs = [r["medians"][BASELINE] for r in pts]
            ys = [r["medians"][ROSETTA] for r in pts]
            lo, hi = min(lo, *xs, *ys), max(hi, *xs, *ys)
            fig.add_trace(go.Scatter(
                x=xs, y=ys, mode="markers", name=group, legendgroup=group, showlegend=col == 1,
                marker={"symbol": symbol, "size": 8, "opacity": 0.75,
                        "color": [min(r["ratio"], 3) for r in pts], "colorscale": "RdBu_r", "cmid": 1,
                        "cmin": 0.33, "cmax": 3, "showscale": col == len(caches) and group == "serial",
                        "colorbar": {"title": "ratio"}},
                text=[f"{r['test']}<br>Intel {r['medians'][BASELINE]:.1f}s · Rosetta "
                      f"{r['medians'][ROSETTA]:.1f}s · {fmt_ratio(r['ratio'])}" for r in pts],
                hoverinfo="text",
            ), row=1, col=col)
    if hi <= 0:
        return None
    lo = max(lo, 0.01)
    for col in range(1, len(caches) + 1):
        for factor, dash, label in ((1, "dash", "same"), (2, "dot", "2× slower"), (0.5, "dot", "2× faster")):
            fig.add_trace(go.Scatter(
                x=[lo, hi], y=[lo * factor, hi * factor], mode="lines", hoverinfo="skip", showlegend=False,
                line={"dash": dash, "color": "#999", "width": 1},
            ), row=1, col=col)
        fig.update_xaxes(type="log", title="Intel median seconds", row=1, col=col)
        fig.update_yaxes(type="log", title="Rosetta median seconds" if col == 1 else None, row=1, col=col)
    fig.update_layout(
        title=f"Per-test duration, tests ≥ {MIN_TEST_SECONDS} s on Intel (above the dashed line = slower on Rosetta)",
        legend={"x": 0.01, "y": 0.99, "xanchor": "left", "yanchor": "top", "bgcolor": "rgba(255,255,255,0.8)"},
    )
    return fig_html(fig, height=520)


def box_plot(jobs: list[Job], metric: str, title: str) -> str | None:
    valid = [j for j in valid_jobs(jobs) if j.metric(metric) is not None]
    if not valid:
        return None
    groups = ordered({j.group for j in valid}, GROUP_ORDER)
    caches = ordered({j.cache_mode for j in valid}, CACHE_ORDER)
    fig = make_subplots(rows=len(groups), cols=len(caches), shared_yaxes="rows",
                        subplot_titles=[f"{g} · {c}" for g in groups for c in caches])
    for r, group in enumerate(groups, start=1):
        for c, cache in enumerate(caches, start=1):
            for cfg in ordered({j.config for j in valid}, CONFIG_ORDER):
                members = [j for j in valid if j.group == group and j.cache_mode == cache and j.config == cfg]
                if not members:
                    continue
                fig.add_trace(go.Box(
                    y=[j.metric(metric) / 60 for j in members], name=CONFIG_SHORT.get(cfg, cfg),
                    marker_color=CONFIG_COLORS.get(cfg), boxpoints="all", jitter=0.4, pointpos=0,
                    legendgroup=cfg, showlegend=(r == 1 and c == 1),
                    text=[f"{j.run_key} r{j.rep}" for j in members],
                    hovertemplate="%{y:.1f} min<br>%{text}<extra>" + cfg + "</extra>",
                ), row=r, col=c)
            if c == 1:
                fig.update_yaxes(title="minutes", row=r, col=c)
    fig.update_layout(title=title, showlegend=False)
    return fig_html(fig, height=180 + 260 * len(groups))


def timeseries_plot(jobs: list[Job]) -> str | None:
    valid = [j for j in valid_jobs(jobs) if j.test_seconds is not None and j.dispatched]
    if len({j.dispatched for j in valid}) < 2:
        return None
    keys = sorted({(j.group, j.cache_mode) for j in valid},
                  key=lambda k: (index_of(k[0], GROUP_ORDER), index_of(k[1], CACHE_ORDER)))
    fig = make_subplots(rows=len(keys), cols=1, shared_xaxes=True,
                        subplot_titles=[f"{g} · {c}" for g, c in keys])
    for row, (group, cache) in enumerate(keys, start=1):
        for cfg in ordered({j.config for j in valid}, CONFIG_ORDER):
            by_dispatch: dict[datetime, list[float]] = defaultdict(list)
            for j in valid:
                if j.group == group and j.cache_mode == cache and j.config == cfg:
                    by_dispatch[j.dispatched].append(j.test_seconds / 60)
            if not by_dispatch:
                continue
            xs = sorted(by_dispatch)
            fig.add_trace(go.Scatter(
                x=xs, y=[statistics.median(by_dispatch[x]) for x in xs], mode="lines+markers",
                name=cfg, legendgroup=cfg, showlegend=row == 1, line={"color": CONFIG_COLORS.get(cfg)},
                hovertemplate="%{y:.1f} min<extra>" + cfg + "</extra>",
            ), row=row, col=1)
        fig.update_yaxes(title="test min", row=row, col=1)
    fig.update_layout(title="Median test time per dispatch")
    return fig_html(fig, height=160 + 220 * len(keys))


# ---------------------------------------------------------------- tables


def summary_rows(jobs: list[Job]) -> list[dict]:
    rows = []
    for (suite, group, cache), per in cells(jobs).items():
        for config, members in per.items():
            row = {"suite": suite, "group": group, "cache": cache, "config": config, "n": len(members)}
            for metric, _ in METRICS:
                row[metric] = stats(values(members, metric))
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

    return sorted(rows, key=lambda r: (
        index_of(r["suite"], SUITE_ORDER), index_of(r["group"], GROUP_ORDER),
        index_of(r["cache"], CACHE_ORDER), index_of(r["config"], CONFIG_ORDER),
    ))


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


def per_test_rows(jobs: list[Job], junit: dict[int, list]) -> dict[str, list[dict]]:
    """cache -> rows of {test, group, medians{config: s}, ratio}, sorted by Rosetta/Intel ratio."""
    out = {}
    valid = valid_jobs(jobs)
    for cache in ordered({j.cache_mode for j in valid}, CACHE_ORDER):
        durations: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        groups: dict[str, str] = {}
        for job in valid:
            if job.cache_mode != cache:
                continue
            for test, outcome, _, seconds in junit[id(job)]:
                if outcome in ("passed", "failed", "error"):
                    durations[test][job.config].append(seconds)
                    groups[test] = job.group
        rows = []
        for test, per in durations.items():
            medians = {cfg: median_or_none(per.get(cfg, [])) for cfg in CONFIG_ORDER if per.get(cfg)}
            base, ros = medians.get(BASELINE), medians.get(ROSETTA)
            ratio = ros / base if base and ros is not None and base > 0 else None
            rows.append({"test": test, "group": groups[test], "medians": medians, "ratio": ratio})
        rows.sort(key=lambda r: (r["ratio"] is None, -(r["ratio"] or 0), r["test"]))
        out[cache] = rows
    return out


def per_test_tables(test_rows: dict[str, list[dict]]) -> list[dict]:
    tables = []
    for cache, rows in test_rows.items():
        configs = ordered({c for r in rows for c in r["medians"]}, CONFIG_ORDER)
        tables.append({"cache": cache, "configs": configs, "rows": rows[:PER_TEST_LIMIT], "total": len(rows)})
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


def failure_counts(jobs: list[Job]) -> dict[str, dict]:
    out = {}
    for cfg in CONFIG_ORDER:
        members = [j for j in valid_jobs(jobs) if j.config == cfg and j.data.get("counts")]
        if members:
            out[cfg] = {
                "jobs": len(members),
                "failed": sum(j.counts.get("failed", 0) + j.counts.get("error", 0) for j in members),
                "tests": sum(sum(j.counts.values()) for j in members),
            }
    return out


# ---------------------------------------------------------------- assembly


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
        tests = per_test_rows(members, junit)
        scopes = ci_scopes(members)
        scope = primary_scope(scopes)
        rows = cell_comparisons(members)
        outcomes = outcome_diff(members, junit)
        sections.append({
            "sha": sha,
            "short": sha[:10],
            "jobs": len(members),
            "runs": len({j.run_key for j in members}),
            "configs": ordered({j.config for j in members}, CONFIG_ORDER),
            "findings": {
                "verdict": verdict(scope),
                "scope": scope,
                "scopes": scopes,
                "cells": rows,
                "per_test": per_test_summary(tests),
                "failures": failure_counts(members),
                "caveats": caveats(members, scope, outcomes),
                "ratio_plot": ratio_plot(rows, scope),
                "phase_plot": phase_plot(members),
                "scatter": per_test_scatter(tests),
            },
            "summary": summary_rows(members),
            "plots": [box_plot(members, m, title) for m, title in METRICS],
            "timeseries": timeseries_plot(members),
            "per_test": per_test_tables(tests),
            "outcomes": outcomes,
            "quality": [
                {"job": j, "issues": j.issues, "excluded": j.excluded}
                for j in sorted(members, key=lambda j: (j.run_key, j.data.get("label", "")))
                if j.issues
            ],
        })
    return sections


def summary_markdown(section: dict | None) -> str:
    if not section:
        return "No benchmark results found.\n"
    findings = section["findings"]
    lines = [f"### Rosetta vs Intel: conda-build `{section['short']}`", ""]
    if findings["verdict"]:
        lines += [findings["verdict"], ""]
    lines += [
        "| suite | cache | Intel runner time | Rosetta runner time | Δ total | Δ setup | Δ tests | 95% CI (total) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for scope in findings["scopes"]:
        comp = scope["comparisons"].get("rosetta_vs_intel")
        if not comp or not comp.get("total"):
            continue
        lines.append(
            f"| {scope['suite']} | {scope['cache']} | {fmt_seconds(comp['total']['ref'])} "
            f"| {fmt_seconds(comp['total']['tgt'])} | {fmt_pct(pct_change(comp['total']['ratio']))} "
            f"| {fmt_pct(pct_change((comp.get('setup') or {}).get('ratio')))} "
            f"| {fmt_pct(pct_change((comp.get('test') or {}).get('ratio')))} | {fmt_ci(comp['total'])} |"
        )
    if findings["caveats"]:
        lines += ["", "**Caveats**", ""] + [f"- {c}" for c in findings["caveats"]]
    return "\n".join(lines) + "\n"


def render(jobs: list[Job], rejected: list[dict]) -> tuple[str, list[dict]]:
    sections = sha_sections(jobs)
    times = [j.dispatched for j in jobs if j.dispatched]
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"]))
    env.filters.update(secs=fmt_seconds, pct=fmt_pct, num=fmt_num, ratio=fmt_ratio, ci=fmt_ci,
                       change=pct_change, describe=describe_change)
    html = env.get_template("report.html.j2").render(
        plotlyjs=get_plotlyjs(),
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
        native=NATIVE,
        short=CONFIG_SHORT,
        per_test_limit=PER_TEST_LIMIT,
        min_test_seconds=MIN_TEST_SECONDS,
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
