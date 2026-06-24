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

The runner starts and stops the target for each fuzzing and replay phase.
Results are written below `benchmark_runs/oracle_<timestamp>/`. Each fuzzing
run is followed by seven timed deduplication passes over the same corpus:

- full key, forward replay without minimization
- full key, reverse replay without minimization
- full key, forward replay with representative minimization
- forward replay without endpoint in the clustering key
- forward replay without HTTP status in the clustering key
- forward replay without response class in the clustering key
- forward replay with the core key, omitting all three dimensions

Each pass uses a fresh target. Outputs are retained as
`crash_dedup-forward`, `crash_dedup-reverse`, and
`crash_dedup-<stage>`. `summary.tsv` includes the strategy, included identity
fields, replay order, elapsed time, reproduction counts, clustering quality,
and oracle metrics. The runner stops if any pass reproduces a different number
of inputs, because those results would not be directly comparable. Different
full-key forward and reverse results indicate cross-input target-state
contamination.

The ablations test these hypotheses:

- Endpoint identity may falsely split `BUG-006`.
- Response class may falsely split `BUG-007`.
- Exact HTTP status may falsely split `BUG-008`.
- Coarser keys may introduce false merges, especially between `BUG-004` and
  `BUG-005`.

Inspect the comparison table with:

```bash
column -t -s $'\t' benchmark_runs/oracle_<timestamp>/summary.tsv
```

Compare `false_merge_clusters`, `false_split_bug_ids`,
`weighted_cluster_purity`, `dedup_clusters`, and `dedup_reduction`. The
benchmark records evidence only; the production default remains `full`.

Use `--help` to override the target, configuration, corpus, run count, timeout,
or output directory. `--no-manage-target` is incompatible with this diagnostic
because each replay pass requires a fresh target.

## Swagger Petstore

The runner can also benchmark WuppieFuzz against the
official `swaggerapi/petstore3:latest` Docker image. The preset starts the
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

Run one clustering strategy directly:

```bash
cargo run -- dedup crashes \
  --output crash_dedup-without-endpoint \
  --openapi-spec benchmarks/oracle/openapi.json \
  --config benchmarks/oracle/config.yaml \
  --cluster-key without-endpoint
```
