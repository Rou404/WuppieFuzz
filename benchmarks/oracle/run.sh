#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
  cat <<'USAGE'
Run repeated WuppieFuzz oracle deduplication benchmark campaigns.

Usage:
  benchmarks/oracle/run.sh [options]

Options:
  --runs N                 Number of runs to execute. Default: 5
  --timeout SECONDS        Fuzzing timeout per run. Default: 300
  --output-dir DIR         Directory for benchmark outputs. Default: benchmark_runs/oracle_<timestamp>
  --config FILE            WuppieFuzz config file. Default: benchmarks/oracle/config.yaml
  --openapi FILE           OpenAPI specification. Default: benchmarks/oracle/openapi.json
  --initial-corpus DIR     Initial corpus directory. Default: benchmarks/oracle/initial_corpus
  --crash-criteria NAME    Crash criterion passed to fuzz. Default: Status5xxNotSpecified
  --coverage-format NAME   Coverage format passed to fuzz. Default: lcov
  --coverage-host HOST     Coverage host passed to fuzz. Default: 0.0.0.0:3001
  --profile dev|release    Cargo profile. Default: release
  --target URL             Override target URL for fuzz and dedup.
  --target-dir DIR         Directory to start FastAPI from. Default: benchmarks/oracle
  --target-app APP         Uvicorn app module. Default: app:app
  --target-host HOST       FastAPI bind host. Default: 0.0.0.0
  --target-port PORT       FastAPI port. Default: 8080
  --health-url URL         URL used to wait for target startup. Default: http://127.0.0.1:8080/openapi.json
  --coverage-rc FILE       COVERAGE_PROCESS_START file. Default: benchmarks/oracle/.coveragerc
  --venv DIR               Optional virtualenv to activate before starting FastAPI.
  --swagger-petstore       Run the official Swagger Petstore Docker image.
  --no-manage-target       Unsupported for forward/reverse diagnostics.
  --keep-queue             Preserve queue/ in each run directory. Default: false
  --no-clean-first         Do not remove existing root crashes/queue/dedup outputs before run 1.
  --help                   Show this help.

Examples:
  benchmarks/oracle/run.sh --runs 5 --timeout 3600
  benchmarks/oracle/run.sh --runs 10 --timeout 1800
  benchmarks/oracle/run.sh --swagger-petstore --runs 1 --timeout 300
USAGE
}

die()  { echo "error: $*" >&2; exit 1; }

repo_root() {
  local d; d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  (cd "${d}/../.." && pwd)
}

abs_path() {
  if   [[ -d "$1" ]]; then (cd "$1" && pwd)
  else printf '%s/%s\n' "$(cd "$(dirname "$1")" && pwd)" "$(basename "$1")"
  fi
}

run_and_log() {
  local log=$1; shift
  echo "+ $*" | tee "${log}"
  "$@" 2>&1 | tee -a "${log}"
}

json_metric() { jq -r --arg k "$2" '.metrics[$k] // ""' "$1"; }
json_metric_list() { jq -r --arg k "$2" '.metrics[$k] // [] | join(",")' "$1"; }

target_is_running() {
  [[ "${TARGET_KIND}" == "swagger-petstore" ]] \
    && [[ "$(docker inspect --format '{{.State.Running}}' "${TARGET_CONTAINER:-}" 2>/dev/null)" == "true" ]] \
    || kill -0 "${TARGET_PID:-0}" >/dev/null 2>&1
}

wait_for_target() {
  local deadline=$(( SECONDS + 30 ))
  until curl -sf --max-time 2 "$1" >/dev/null 2>&1; do
    target_is_running || { echo "error: target exited before becoming healthy" >&2; tail -60 "$2" >&2; exit 1; }
    (( SECONDS < deadline ))  || { echo "error: target did not become healthy at $1" >&2; tail -60 "$2" >&2; exit 1; }
    sleep 1
  done
}

stop_target() {
  local pid=${TARGET_PID:-}
  TARGET_PID=""
  if [[ "${TARGET_KIND}" == "swagger-petstore" ]]; then
    [[ -n "${TARGET_CONTAINER:-}" ]] && { docker rm -f "${TARGET_CONTAINER}" >/dev/null 2>&1 || true; TARGET_CONTAINER=""; }
    return 0
  fi
  [[ -z "${pid}" ]] || ! kill -0 "${pid}" >/dev/null 2>&1 && return
  kill "${pid}" >/dev/null 2>&1 || true
  for _ in $(seq 10); do
    kill -0 "${pid}" >/dev/null 2>&1 || { wait "${pid}" 2>/dev/null || true; return; }
    sleep 1
  done
  kill -9 "${pid}" >/dev/null 2>&1 || true
  wait "${pid}" 2>/dev/null || true
}

start_target() {
  local log=$1 pid_file=$2
  stop_target
  case "${TARGET_KIND}" in
    fastapi)
      echo "+ python3 -m uvicorn ${TARGET_APP} --host ${TARGET_HOST} --port ${TARGET_PORT}" >"${log}"
      (
        cd "${TARGET_DIR_ABS}"
        [[ -z "${VENV_ACTIVATE_ABS}" ]] || source "${VENV_ACTIVATE_ABS}"
        COVERAGE_PROCESS_START="${COVERAGE_RC_ABS}" \
          python3 -m uvicorn "${TARGET_APP}" --host "${TARGET_HOST}" --port "${TARGET_PORT}" --log-level warning
      ) >>"${log}" 2>&1 &
      TARGET_PID=$!
      ;;
    swagger-petstore)
      TARGET_CONTAINER="wuppiefuzz-swagger-petstore-$$"
      echo "+ docker run ... ${SWAGGER_IMAGE}" >"${log}"
      TARGET_PID="$(docker run --detach --rm --name "${TARGET_CONTAINER}" \
        --publish "127.0.0.1:${TARGET_PORT}:8080" "${SWAGGER_IMAGE}")"
      ;;
    *) die "unsupported target kind: ${TARGET_KIND}" ;;
  esac
  echo "${TARGET_PID}" >"${pid_file}"
  wait_for_target "${HEALTH_URL}" "${log}"
  if [[ "${OPENAPI_FROM_TARGET}" -eq 1 ]]; then
    curl -sf "${HEALTH_URL}" --output "${OPENAPI}"
    jq empty "${OPENAPI}"
  fi
}

# ── Defaults ────────────────────────────────────────────────────────────────
BD="benchmarks/oracle"
RUNS=5; TIMEOUT=300; OUTPUT_DIR=""; PROFILE="release"
CONFIG="${BD}/config.yaml"; OPENAPI="${BD}/openapi.json"; INITIAL_CORPUS="${BD}/initial_corpus"
CRASH_CRITERIA="Status5xxNotSpecified"; COVERAGE_FORMAT="lcov"; COVERAGE_HOST="0.0.0.0:3001"
TARGET=""; MANAGE_TARGET=1; TARGET_KIND="fastapi"
TARGET_DIR="${BD}"; TARGET_APP="app:app"; TARGET_HOST="0.0.0.0"; TARGET_PORT="8080"
HEALTH_URL="http://127.0.0.1:8080/openapi.json"; COVERAGE_RC="${BD}/.coveragerc"; VENV_DIR=""
KEEP_QUEUE=0; CLEAN_FIRST=1; TARGET_PID=""; TARGET_CONTAINER=""
SWAGGER_IMAGE="swaggerapi/petstore3:latest"; OPENAPI_FROM_TARGET=0

# ── Argument parsing ─────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    --runs)             RUNS="$2"            ; shift 2 ;;
    --timeout)          TIMEOUT="$2"         ; shift 2 ;;
    --output-dir)       OUTPUT_DIR="$2"      ; shift 2 ;;
    --config)           CONFIG="$2"          ; shift 2 ;;
    --openapi)          OPENAPI="$2"; OPENAPI_FROM_TARGET=0; shift 2 ;;
    --initial-corpus)   INITIAL_CORPUS="$2"  ; shift 2 ;;
    --crash-criteria)   CRASH_CRITERIA="$2"  ; shift 2 ;;
    --coverage-format)  COVERAGE_FORMAT="$2" ; shift 2 ;;
    --coverage-host)    COVERAGE_HOST="$2"   ; shift 2 ;;
    --profile)          PROFILE="$2"         ; shift 2 ;;
    --target)           TARGET="$2"          ; shift 2 ;;
    --target-dir)       TARGET_DIR="$2"      ; shift 2 ;;
    --target-app)       TARGET_APP="$2"      ; shift 2 ;;
    --target-host)      TARGET_HOST="$2"     ; shift 2 ;;
    --target-port)      TARGET_PORT="$2"     ; shift 2 ;;
    --health-url)       HEALTH_URL="$2"      ; shift 2 ;;
    --coverage-rc)      COVERAGE_RC="$2"     ; shift 2 ;;
    --venv)             VENV_DIR="$2"        ; shift 2 ;;
    --no-manage-target) MANAGE_TARGET=0      ; shift ;;
    --keep-queue)       KEEP_QUEUE=1         ; shift ;;
    --no-clean-first)   CLEAN_FIRST=0        ; shift ;;
    --swagger-petstore)
      TARGET_KIND="swagger-petstore"
      CONFIG="${BD}/swagger-petstore-config.yaml"
      OPENAPI=""; OPENAPI_FROM_TARGET=1; INITIAL_CORPUS=""
      COVERAGE_FORMAT=""; COVERAGE_HOST=""
      TARGET="http://127.0.0.1:8080/api/v3"; TARGET_PORT="8080"
      HEALTH_URL="http://127.0.0.1:8080/api/v3/openapi.json"
      COVERAGE_RC=""; VENV_DIR=""
      shift ;;
    --help|-h) usage; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

# ── Validation ───────────────────────────────────────────────────────────────
[[ "${RUNS}"    =~ ^[0-9]+$ && "${RUNS}"    -ge 1 ]] || die "--runs must be a positive integer"
[[ "${TIMEOUT}" =~ ^[0-9]+$ && "${TIMEOUT}" -ge 1 ]] || die "--timeout must be a positive integer"
[[ "${PROFILE}" == "dev" || "${PROFILE}" == "release" ]]  || die "--profile must be 'dev' or 'release'"
command -v jq >/dev/null 2>&1 || die "jq is required"
[[ "${TARGET_KIND}" != "swagger-petstore" ]] || command -v docker >/dev/null 2>&1 || die "docker is required"
[[ "${MANAGE_TARGET}" -eq 0 ]] || command -v curl >/dev/null 2>&1 || die "curl is required"
[[ "${MANAGE_TARGET}" -eq 1 ]] || die "--no-manage-target cannot isolate forward and reverse replay passes"

cd "$(repo_root)"

[[ -f "${CONFIG}" ]]               || die "required file does not exist: ${CONFIG}"
[[ "${OPENAPI_FROM_TARGET}" -eq 1 || -f "${OPENAPI}" ]] || die "required file does not exist: ${OPENAPI}"
[[ -z "${INITIAL_CORPUS}" || -d "${INITIAL_CORPUS}" ]]  || die "required directory does not exist: ${INITIAL_CORPUS}"
[[ -f "${BD}/evaluate_dedup_oracle.py" ]] || die "required file does not exist: ${BD}/evaluate_dedup_oracle.py"

if [[ "${MANAGE_TARGET}" -eq 1 && "${TARGET_KIND}" == "fastapi" ]]; then
  [[ -d "${TARGET_DIR}" ]] || die "required directory does not exist: ${TARGET_DIR}"
  [[ -f "${COVERAGE_RC}" ]] || die "required file does not exist: ${COVERAGE_RC}"
  [[ -z "${VENV_DIR}" || -f "${VENV_DIR}/bin/activate" ]] || die "venv not found: ${VENV_DIR}/bin/activate"
fi

grep -Eq '^[[:space:]]*crash[_-]criteria:' "${CONFIG}" || die \
  "${CONFIG} does not define crash_criteria. Add:\ncrash_criteria:\n  - ${CRASH_CRITERIA}"

# ── Resolve absolute paths ────────────────────────────────────────────────────
[[ -z "${OUTPUT_DIR}" ]] && OUTPUT_DIR="benchmark_runs/oracle_$(date +%Y%m%d_%H%M%S)"
mkdir -p "${OUTPUT_DIR}"
[[ "${OPENAPI_FROM_TARGET}" -eq 1 ]] && OPENAPI="${OUTPUT_DIR}/openapi.json"

TARGET_DIR_ABS="";    [[ "${TARGET_KIND}" == "fastapi" ]] && TARGET_DIR_ABS="$(abs_path "${TARGET_DIR}")"
COVERAGE_RC_ABS="";   [[ -n "${COVERAGE_RC}" ]]           && COVERAGE_RC_ABS="$(abs_path "${COVERAGE_RC}")"
VENV_ACTIVATE_ABS=""; [[ -n "${VENV_DIR}" ]]              && VENV_ACTIVATE_ABS="$(abs_path "${VENV_DIR}/bin/activate")"

# Auto-detect venv
if [[ "${MANAGE_TARGET}" -eq 1 && -z "${VENV_DIR}" ]]; then
  for v in "${BD}/venv" "${BD}/.venv"; do
    [[ -f "${v}/bin/activate" ]] && { VENV_ACTIVATE_ABS="$(abs_path "${v}/bin/activate")"; break; }
  done
fi

# ── Build reusable cargo/target arg arrays ────────────────────────────────────
CARGO_BASE=(cargo run)
[[ "${PROFILE}" == "release" ]] && CARGO_BASE+=(--release)
CARGO_BASE+=(--)
TARGET_ARGS=(); [[ -n "${TARGET}" ]] && TARGET_ARGS=(--target "${TARGET}")

# ── Setup ─────────────────────────────────────────────────────────────────────
summary_file="${OUTPUT_DIR}/summary.tsv"
printf 'run\tstage\tstrategy\tincluded_key_fields\torder\tdedup_seconds\ttotal_files\treproduced\tnon_reproducible\tdedup_clusters\tdedup_reduction\toracle_labeled_crashes\toracle_unlabeled_crashes\toracle_bug_ids_observed\tfalse_merge_clusters\tfalse_split_bug_ids\tweighted_cluster_purity\n' \
  >"${summary_file}"

cat >"${OUTPUT_DIR}/benchmark_config.txt" <<EOF
runs=${RUNS}
timeout=${TIMEOUT}
config=${CONFIG}
openapi=${OPENAPI}
initial_corpus=${INITIAL_CORPUS}
crash_criteria=${CRASH_CRITERIA}
coverage_format=${COVERAGE_FORMAT}
coverage_host=${COVERAGE_HOST}
profile=${PROFILE}
target=${TARGET}
manage_target=${MANAGE_TARGET}
target_kind=${TARGET_KIND}
target_dir=${TARGET_DIR}
target_app=${TARGET_APP}
target_host=${TARGET_HOST}
target_port=${TARGET_PORT}
health_url=${HEALTH_URL}
swagger_image=${SWAGGER_IMAGE}
coverage_rc=${COVERAGE_RC}
venv_dir=${VENV_DIR}
keep_queue=${KEEP_QUEUE}
dedup_passes=forward,reverse,representative,without-endpoint,without-http-status,without-response-class,core
cluster_key_strategies=full,full,full,without-endpoint,without-http-status,without-response-class,core
replay_orders=forward,reverse,forward,forward,forward,forward,forward
started_at=$(date --iso-8601=seconds)
EOF

trap stop_target EXIT
trap 'stop_target; exit 130' INT TERM

[[ "${MANAGE_TARGET}" -eq 0 && "${OPENAPI_FROM_TARGET}" -eq 1 ]] && {
  curl -sf "${HEALTH_URL}" --output "${OPENAPI}"; jq empty "${OPENAPI}"
}
[[ "${CLEAN_FIRST}" -eq 1 ]] && rm -rf crashes queue \
  crash_dedup-{forward,reverse,representative,without-endpoint,without-http-status,without-response-class,core} \
  results.json

# ── Main loop ─────────────────────────────────────────────────────────────────
for run_number in $(seq 1 "${RUNS}"); do
  run_name="run-$(printf '%03d' "${run_number}")"
  run_dir="${OUTPUT_DIR}/${run_name}"
  mkdir -p "${run_dir}"

  echo "== ${run_name}/${RUNS}: starting at $(date --iso-8601=seconds) =="
  rm -rf crashes queue \
    crash_dedup-{forward,reverse,representative,without-endpoint,without-http-status,without-response-class,core} \
    results.json

  cp "${CONFIG}" "${run_dir}/config.yaml"
  if [[ "${MANAGE_TARGET}" -eq 1 ]]; then
    start_target "${run_dir}/target.log" "${run_dir}/target.pid"
  fi
  [[ -f "${OPENAPI}" ]] || die "OpenAPI spec not found after target start"
  cp "${OPENAPI}" "${run_dir}/openapi.json"

  fuzz_cmd=(
    "${CARGO_BASE[@]}" fuzz
    --config "${CONFIG}" "${OPENAPI}"
    --timeout "${TIMEOUT}"
    --crash-criteria "${CRASH_CRITERIA}"
    "${TARGET_ARGS[@]}"
  )
  [[ -z "${COVERAGE_FORMAT}" ]] || fuzz_cmd+=(--coverage-format "${COVERAGE_FORMAT}")
  [[ -z "${COVERAGE_HOST}"   ]] || fuzz_cmd+=(--coverage-host   "${COVERAGE_HOST}")
  [[ -z "${INITIAL_CORPUS}"  ]] || fuzz_cmd+=(--initial-corpus  "${INITIAL_CORPUS}")

  printf '%q ' "${fuzz_cmd[@]}" >"${run_dir}/fuzz_command.txt"; echo >>"${run_dir}/fuzz_command.txt"
  run_and_log "${run_dir}/fuzz.log" "${fuzz_cmd[@]}"
  [[ "${MANAGE_TARGET}" -eq 1 ]] && stop_target

  baseline_reproduced=""
  for stage in forward reverse representative without-endpoint without-http-status without-response-class core; do
    dedup_out="crash_dedup-${stage}"
    strategy="${stage}"
    replay_order="forward"
    minimize_args=()
    case "${stage}" in
      forward) strategy="full" ;;
      reverse) strategy="full"; replay_order="reverse" ;;
      representative) strategy="full"; minimize_args=(--minimize representative) ;;
    esac
    dedup_cmd=(
      "${CARGO_BASE[@]}" dedup crashes
      --output "${dedup_out}"
      --openapi-spec "${OPENAPI}"
      --config "${CONFIG}"
      --replay-order "${replay_order}"
      --cluster-key "${strategy}"
      "${minimize_args[@]}"
      --force
      "${TARGET_ARGS[@]}"
    )
    eval_cmd=(python3 "${BD}/evaluate_dedup_oracle.py" "${dedup_out}/clusters.json")

    printf '%q ' "${dedup_cmd[@]}" >"${run_dir}/dedup-${stage}-command.txt"; echo >>"${run_dir}/dedup-${stage}-command.txt"
    printf '%q ' "${eval_cmd[@]}"  >"${run_dir}/eval-${stage}-command.txt";  echo >>"${run_dir}/eval-${stage}-command.txt"

    [[ "${MANAGE_TARGET}" -eq 1 ]] && start_target "${run_dir}/target-dedup-${stage}.log" "${run_dir}/target-dedup-${stage}.pid"

    t0="$(date +%s%N)"
    run_and_log "${run_dir}/dedup-${stage}.log" "${dedup_cmd[@]}"
    elapsed=$(( $(date +%s%N) - t0 ))
    printf '%d.%03d\n' "$(( elapsed / 1000000000 ))" "$(( (elapsed % 1000000000) / 1000000 ))" \
      >"${run_dir}/dedup-${stage}-seconds.txt"
    dedup_seconds="$(cat "${run_dir}/dedup-${stage}-seconds.txt")"

    [[ "${MANAGE_TARGET}" -eq 1 ]] && stop_target
    run_and_log "${run_dir}/eval-${stage}.log" "${eval_cmd[@]}"

    mv results.json "${run_dir}/results-${stage}.json"
    mv "${dedup_out}" "${run_dir}/${dedup_out}"

    reproduced="$(json_metric "${run_dir}/results-${stage}.json" reproduced)"
    if [[ -z "${baseline_reproduced}" ]]; then
      baseline_reproduced="${reproduced}"
    elif [[ "${reproduced}" != "${baseline_reproduced}" ]]; then
      die "reproduced input count differs for ${stage}: ${reproduced} != ${baseline_reproduced}"
    fi

    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "${run_name}" "${stage}" \
      "$(json_metric "${run_dir}/results-${stage}.json" cluster_key_strategy)" \
      "$(json_metric_list "${run_dir}/results-${stage}.json" included_key_fields)" \
      "${replay_order}" "${dedup_seconds}" \
      "$(json_metric "${run_dir}/results-${stage}.json" total_files)" \
      "${reproduced}" \
      "$(json_metric "${run_dir}/results-${stage}.json" non_reproducible)" \
      "$(json_metric "${run_dir}/results-${stage}.json" dedup_clusters)" \
      "$(json_metric "${run_dir}/results-${stage}.json" dedup_reduction)" \
      "$(json_metric "${run_dir}/results-${stage}.json" oracle_labeled_crashes)" \
      "$(json_metric "${run_dir}/results-${stage}.json" oracle_unlabeled_crashes)" \
      "$(json_metric "${run_dir}/results-${stage}.json" oracle_bug_ids_observed)" \
      "$(json_metric "${run_dir}/results-${stage}.json" false_merge_clusters)" \
      "$(json_metric "${run_dir}/results-${stage}.json" false_split_bug_ids)" \
      "$(json_metric "${run_dir}/results-${stage}.json" weighted_cluster_purity)" \
      >>"${summary_file}"
  done

  [[ -d crashes ]] && mv crashes "${run_dir}/crashes"
  if [[ "${KEEP_QUEUE}" -eq 1 && -d queue ]]; then mv queue "${run_dir}/queue"
  else rm -rf queue; fi

  echo "== ${run_name}: completed at $(date --iso-8601=seconds); results in ${run_dir} =="
done

rm -rf crashes queue \
  crash_dedup-{forward,reverse,representative,without-endpoint,without-http-status,without-response-class,core} \
  results.json

echo "Benchmark completed. Summary: ${summary_file}"
column -t -s $'\t' "${summary_file}" || cat "${summary_file}"
