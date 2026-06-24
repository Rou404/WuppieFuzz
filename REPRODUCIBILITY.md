# Reproducibility — Replay-Based Crash Deduplication and Sequence Minimization for Stateful REST API Fuzzing

This document describes how to reproduce the experimental results presented in
the paper. The complete artifact is available at:

```
https://github.com/Rou404/WuppieFuzz/tree/artifact/benchmark
```

## Prerequisites

| Dependency | Purpose |
|---|---|
| Rust toolchain with Cargo | Build WuppieFuzz |
| Python 3.10 or later | Oracle benchmark target and result scripts |
| `curl`, `jq` | Used by the benchmark runner |
| Docker | Required for the Swagger Petstore benchmark only |

## Obtaining the artifact

```bash
git clone --branch artifact/benchmark \
    https://github.com/Rou404/WuppieFuzz.git
cd WuppieFuzz
```

## Building WuppieFuzz

```bash
cargo build --release
```

## Setting up the benchmark target

The oracle benchmark runs WuppieFuzz against a synthetic FastAPI service that
injects intentional failures labelled with `X-Benchmark-Crash-ID` response
headers. Install its Python dependencies into a local virtual environment:

```bash
python3 -m venv benchmarks/oracle/.venv
benchmarks/oracle/.venv/bin/pip install -r benchmarks/oracle/requirements.txt
```

Python package versions used in the paper:

| Package | Version |
|---|---|
| fastapi | 0.115.5 |
| uvicorn[standard] | 0.32.1 |
| pydantic | 2.10.3 |
| coverage | 7.2.7 |

## Running the benchmarks

### Oracle benchmark (FastAPI synthetic target)

Each run fuzzes the target for a fixed timeout, then performs seven timed
deduplication passes over the same crash corpus: forward replay, reverse
replay, forward replay with representative minimization, and four ablations
that each omit one dimension of the clustering key. A fresh target instance is
started for every pass to prevent cross-run state contamination.

```bash
# With initial corpus
benchmarks/oracle/run.sh --runs 12 --timeout 1200

# Without initial corpus
benchmarks/oracle/run.sh --runs 12 --timeout 1200 \
    --initial-corpus "" \
    --output-dir benchmark_runs/oracle_no_corpus_$(date +%Y%m%d_%H%M%S)
```

Outputs are written under `benchmark_runs/oracle_<timestamp>/`. Each run
subdirectory contains the fuzzing log, one deduplication report per strategy
(`clusters.json`), evaluation metrics (`results-<stage>.json`), and
per-pass timing files (`dedup-<stage>-seconds.txt`).

### Swagger Petstore benchmark (real-world target)

```bash
benchmarks/oracle/run.sh --swagger-petstore --runs 12 --timeout 40
```

This pulls `swaggerapi/petstore3:latest` from Docker Hub and downloads the
OpenAPI document from the running container. Petstore does not emit
`X-Benchmark-Crash-ID`, so oracle quality metrics are not available; only
deduplication and reproduction counts are recorded.

## Generating paper results

The script `benchmarks/paper/scripts/generate_results.py` reads the benchmark
output directories and produces the LaTeX tables and macro files used in the
paper.

```bash
python3 benchmarks/paper/scripts/generate_results.py \
    benchmark_runs/fastapi_corpus_12x20m

python3 benchmarks/paper/scripts/generate_results.py \
    benchmark_runs/fastapi_no_corpus_12x20m

python3 benchmarks/paper/scripts/generate_results.py \
    benchmark_runs/swagger_12x40s
```

Each invocation writes `results.json` and the corresponding `.tex` files under
`generated/<dataset-name>/`. Pass `--out <dir>` to override the output
location, or `--expected-runs N` to override the run count check.

Run the result-generator tests with:

```bash
python3 -m unittest discover -s benchmarks/paper/tests -v
```

## Expected outputs

The oracle benchmark produces, for each deduplication strategy:

- **`clusters.json`** — full cluster membership, oracle IDs per cluster, and
  (for the representative strategy) per-file minimization records
- **`results-<stage>.json`** — evaluation metrics including reproduction rate,
  cluster count, deduplication reduction, false-merge count, false-split count,
  and weighted cluster purity
- **`dedup-<stage>-seconds.txt`** — wall-clock time for the deduplication pass
- **`summary.tsv`** — all metrics across all runs and strategies in one table

The result generator derives these values for the paper:

- Deduplication reduction per run and in aggregate
- Weighted cluster purity
- False-merge and false-split counts
- Representative minimization statistics (requests removed, candidate replays)
- Forward vs. reverse replay comparison for the Petstore dataset
