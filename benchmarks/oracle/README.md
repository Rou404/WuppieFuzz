# Crash Deduplication Oracle Benchmark

This benchmark runs WuppieFuzz against a synthetic FastAPI service whose
intentional failures include an `X-Benchmark-Crash-ID` response header. The
header is used only to evaluate deduplication quality after clustering.

## Setup

From the repository root:

```bash
python3 -m venv benchmarks/oracle/.venv
benchmarks/oracle/.venv/bin/pip install -r benchmarks/oracle/requirements.txt
```

The runner also requires Cargo, `curl`, and `jq`.

## Run

```bash
benchmarks/oracle/run.sh --runs 5 --timeout 300
```

The runner starts and stops the FastAPI target for each fuzzing and replay
phase. Results are written below `benchmark_runs/oracle_<timestamp>/`.
Each fuzzing run is followed by two timed deduplication stages over the same
crash corpus: representative minimization and all-crash minimization.
Stage-specific outputs and evaluations are retained, and `summary.tsv` reports
the deduplication wall-clock time in seconds.

Use `--help` to override the target, configuration, corpus, run count, timeout,
or output directory. Pass `--no-manage-target` when the target is managed
externally.

## Swagger Petstore

The runner can also benchmark WuppieFuzz against the
official `swaggerapi/petstore3:unstable` Docker image. The preset starts the
container, downloads the OpenAPI document it serves at
`/api/v3/openapi.json`, uses endpoint coverage, and disables the
oracle-specific initial corpus:

```bash
benchmarks/oracle/run.sh --swagger-petstore --runs 1 --timeout 300
```

Place `--swagger-petstore` before options that override preset values such as
`--openapi`, `--target`, `--coverage-host`, or `--health-url`. Petstore does not
emit `X-Benchmark-Crash-ID`, so its evaluation reports deduplication and
reproduction metrics but cannot measure oracle purity, false merges, or false
splits.

## Reports

Evaluate an existing deduplication result:

```bash
python3 benchmarks/oracle/evaluate_dedup_oracle.py crash_dedup/clusters.json
```

Create a human-readable cluster report:

```bash
python3 benchmarks/oracle/create_cluster_report.py crash_dedup/clusters.json
```
