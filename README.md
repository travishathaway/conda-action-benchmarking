# conda-action-benchmarking

This repo measures how conda-build's macOS test suite performs on three GitHub-hosted runner setups. It was built for [conda/conda-build#6177](https://github.com/conda/conda-build/issues/6177): can the osx-64 CI job move from Intel runners to Apple Silicon running osx-64 under Rosetta 2?

| config | runner | conda subdir | notes |
|---|---|---|---|
| `intel-osx64` | `macos-15-intel` | osx-64 | native Intel; the baseline |
| `arm-rosetta-osx64` | `macos-15` | osx-64 | x86_64 Miniforge and `CONDA_SUBDIR=osx-64` under Rosetta; the candidate |
| `arm-native-arm64` | `macos-15` | osx-arm64 | native reference (optional) |

The setup is the same on every config and mirrors the macOS job in conda-build's [`tests.yml`](https://github.com/conda/conda-build/blob/8816fc2c77e673fbf2c68ee8f88136f32ea69d92/.github/workflows/tests.yml):

- Python 3.10, with `conda` installed from `conda-forge`.
- conda-build's `.github/condarc` and `CONDA_ALWAYS_COPY=true`.
- The 10.15 SDK on osx-64. Native ARM uses the Xcode SDK, because 10.15 has no arm64 build.
- The same `serial` / `parallel` marker split as CI.

There is one deliberate difference from CI. Every config installs Miniforge through `setup-miniconda`, so the installer is the same everywhere. CI instead uses the Miniconda that comes preinstalled on the runner.

## Running a benchmark

Go to **Actions → Rosetta macOS benchmark → Run workflow**, or use the CLI:

```sh
gh workflow run benchmark.yml -f suite=curated -f repetitions=1 -f cache_mode=cold
```

| input | default | meaning |
|---|---|---|
| `conda_build_ref` | `8816fc2…` | The conda-build SHA, branch or tag to test. It is resolved to a full SHA, and results are grouped by that SHA. |
| `suite` | `curated` | `curated` runs the node IDs in [`benchmark/curated-tests.txt`](benchmark/curated-tests.txt). `full` runs CI's whole marker expressions and is expensive, so keep `repetitions` low. |
| `repetitions` | `3` | Number of repetitions for each config × group × cache mode. |
| `cache_mode` | `both` | `cold`: no cache restore, so every package and the SDK are downloaded. `warm`: restore a cache filled by the `prime` job. `both`: run both. |
| `include_native_arm` | `true` | Adds the osx-arm64 reference config. |
| `report_only` | `false` | Skips the benchmarks and rebuilds the report from the stored results. |

With the defaults, a dispatch runs 3 configs × 2 groups × 2 cache modes × 3 repetitions = 36 macOS jobs, plus 3 `prime` jobs. GitHub's macOS concurrency limits will queue them.

All dispatches share the concurrency group `benchmark`, so only one run is active at a time. GitHub keeps only one *pending* run per group: if you dispatch again while a run is already waiting, the older pending run is cancelled.

### Workflow outline

1. **`plan`** resolves the conda-build ref and builds the job matrix. It also computes cache keys of the form `bench-<config>-<sha>-py3.10-<YYYYMM>`.
2. **`prime`** runs only when warm mode is selected. For each config it installs the test environment and saves `~/conda_pkgs_dir` and `~/macosx_sdks`. If that cache key already exists, the job does nothing.
3. **`bench`** jobs each do the following:
   1. Set up the environment exactly as CI does.
   2. Check the architecture. The job fails if the osx-64 Python is not `x86_64`, or if `sysctl.proc_translated` doesn't match the config.
   3. Run pytest with `-n auto` and the group's CI marker. Coverage, reruns and pytest-split bookkeeping are turned off so they don't distort the timings.
   4. Write a per-job JSON with phase timings, resources, versions and outcome counts.

   Test failures count as data, not as job failures.
4. **`collect`** does the following:
   1. Adds each job's start and end times from the Actions API.
   2. Commits the run's results to the `benchmark-results` branch.
   3. Rebuilds `report.html` from **every** stored run.
   4. Uploads the report as the `benchmark-report-<run_id>` artifact and writes a summary table to the run page.

## Reading the report

The latest report is published at **https://travishathaway.github.io/conda-action-benchmarking/**. You can also download the `benchmark-report-<run_id>` artifact, or check out `report.html` from the `benchmark-results` branch. It is a single self-contained file that works offline: the charts are interactive Plotly figures, and plotly.js is embedded in the page, which makes the file about 5 MB. Use the selector at the top to switch between conda-build SHAs. It starts on the SHA dispatched most recently.

### Key findings

This section answers the main question: how much slower or faster is Rosetta than Intel?

- **Verdict**: one generated sentence covering the change in runner time per CI run, split into setup and tests. If the runners have different numbers of xdist workers, it also gives the per-worker change.
- **Headline cards**: these use the scope closest to real CI, preferring the `full` suite over `curated` and a `warm` cache over `cold`. All figures compare Rosetta with Intel unless the card says otherwise:
  - **Runner time per CI run**: the median total job time, summed over the serial and parallel jobs.
  - **CI wall-clock**: the longest of those jobs.
  - **Setup**, **tests (wall-clock)** and **tests per worker**: tests per worker is test time × xdist workers, which removes the effect of different core counts.
  - **Rosetta vs native ARM**: the cost of emulation on the same hardware.
  - **Typical test**: the geometric mean of the per-test ratios.
  - **Failed or errored tests** for each config.

  Cards show a 95% bootstrap confidence interval when every config has at least 2 repetitions.
- **All CI-run comparisons**: the same figures for every suite × cache combination.
- **Ratio chart**: the Rosetta/Intel ratio, with its confidence interval, for each group × cache cell and each metric.
- **Where the time goes**: median minutes per phase, stacked for each config.
- **Which tests are affected?**: the share of tests that are slower, 1.5× slower or 2× slower. It also shows the biggest slowdowns and speed-ups, and a log-log scatter of each test's Rosetta duration against its Intel duration. Tests that take under 0.5 s on Intel are left out, because noise dominates them.
- **Caveats**: warnings generated from the data, such as too few repetitions, different runner sizes, only cold-cache runs, a curated rather than full suite, excluded jobs, or outcome differences.

### Details

- **Summary per job group**: one row per (suite, group, cache, config). Each row shows n, plus the median, IQR and min–max of the total, setup and test times. It also shows the % change against `intel-osx64` (positive means slower) and the median CPU count, RAM and xdist worker count.
  - **Total** is the GitHub job duration, and excludes queue time.
  - **Setup** is the sum of every timed phase before pytest: checkout, Rosetta, cache restore, setup-miniconda, SDK, conda install, pip install, verification and test selection.
  - **Test** is the pytest step.
- **Distributions**: box plots, with every job shown as a point, of the total, setup and test times for each config, split by group × cache.
- **Test time over time**: test time by dispatch date, which shows drift and runner noise.
- **Per-test durations**: the median duration of each test per config, and the Rosetta/Intel ratio, sorted with the largest slowdowns first.
- **Outcome differences**: tests whose outcome (pass, fail, skip with reason, xfail) differs between Rosetta and Intel in any run.
- **Data quality**: jobs excluded from the stats, and why:
  - Warm jobs whose cache missed.
  - Jobs that failed or skipped the architecture check.
  - Abnormal pytest exits (exit code ≥ 2).
  - Jobs missing timing data. These are only left out of the metric that is missing.

## GitHub Pages

[`.github/workflows/pages.yml`](.github/workflows/pages.yml) publishes `report.html` from the `benchmark-results` branch as the site's `index.html`. It runs:

- **after every run of the benchmark workflow.** The collect job's push uses `GITHUB_TOKEN`, and those pushes don't trigger workflows, so a push trigger wouldn't fire.
- **when started by hand** from **Actions → Deploy report to GitHub Pages → Run workflow**. Use this after pushing to `benchmark-results` yourself.

One-time setup: go to **Settings → Pages** and set **Source** to **GitHub Actions**. With `report_only=true`, the benchmark workflow just regenerates the report, so that dispatch also redeploys the site.

## Data branch layout

`benchmark-results` is an orphan branch. Only the `collect` job writes to it.

```
report.html                                   # latest report, built from all runs
results/<run_id>-<attempt>/
  <config>-<group>-<cache>-r<N>.json          # per-job metrics (schema below)
  <config>-<group>-<cache>-r<N>.junit.xml     # per-test durations and outcomes
```

Per-job JSON (`schema_version: 1`) contains:

- **Run identity**: `run_id`, `run_attempt`, `dispatched_at`, `conda_build_sha`, `config`, `runner_label`, `group`, `suite`, `cache_mode`, `cache_hit`, `rep`.
- **Architecture and environment**:
  - `arch` {machine, translated, conda_subdir, python_file, expected, verified}
  - `resources` {ncpu, memsize, cpu_brand, macos_version, image_version, xdist_workers, …}
  - `versions` {python, conda, conda_build}
- **Timings**: `phases` (seconds per phase), `setup_seconds`, `test_seconds`, and `job_started_at` / `job_completed_at` / `job_seconds`.
- **Test results**:
  - `pytest_exit_code`
  - `counts` {passed, failed, skipped, error, xfailed}
  - `junit_file`
  - `selection`: the curated IDs that were found, missing, or deselected by the marker.

## Repository layout

| path | purpose |
|---|---|
| `.github/workflows/benchmark.yml` | the benchmark workflow |
| `.github/workflows/pages.yml` | publishes the latest report to GitHub Pages |
| `benchmark/curated-tests.txt` | curated node IDs, split into `[serial]` and `[parallel]` |
| `benchmark/select_tests.py` | resolves curated IDs against the checked-out SHA and drops any that are unknown, so pytest doesn't abort |
| `benchmark/collect_metrics.py` | `job`: writes the per-job JSON; `enrich`: adds API job timings in `collect` |
| `benchmark/report.py`, `benchmark/templates/report.html.j2` | the HTML report |
| `benchmark/requirements.txt` | report dependencies (jinja2, plotly) |

To build the report locally from a checkout of the data branch:

```sh
git fetch origin benchmark-results
git worktree add ../bench-data benchmark-results
pip install -r benchmark/requirements.txt
python benchmark/report.py --results ../bench-data/results --out report.html
```

## Updating the curated list

Each section runs with the CI marker for its group, so an ID in the wrong section is deselected rather than run. IDs that don't exist at the target SHA show up as warnings and are recorded under `selection.missing`.

Some functions have platform-dependent parametrization. One example is any test that uses the `variants_conda_build_sysroot` fixture. List those functions without a `[param]` suffix.

To check the list before committing, run this from a conda-build checkout that has the test environment active:

```sh
python ../conda-action-benchmarking/benchmark/select_tests.py \
  --curated ../conda-action-benchmarking/benchmark/curated-tests.txt \
  --group parallel --marker "not serial and not benchmark" \
  --out /tmp/ids.txt --summary /tmp/selection.json
```
