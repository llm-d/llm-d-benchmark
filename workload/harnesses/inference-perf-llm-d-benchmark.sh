#!/usr/bin/env bash

# Sibling scripts (collect_metrics.sh, ...) come from this script's own directory:
# the pod's writable copy of the scripts ConfigMap, or /usr/local/bin in the image.
HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo Using experiment result dir: "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
mkdir -p "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
pushd "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR" > /dev/null  2>&1
PROFILE_SOURCE="${LLMDBENCH_RUN_WORKSPACE_DIR}/profiles/inference-perf/${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}"
if [[ -z "${LLMDBENCH_INFERENCE_PERF_INTER_TURN_DELAY_SECONDS+x}" ]]; then
  PROFILE_INTER_TURN_DELAY="$(python -c 'import sys, yaml; profile = yaml.safe_load(open(sys.argv[1])); print(profile.get("llmdbenchmark", {}).get("inter_turn_delay_seconds", ""))' "$PROFILE_SOURCE")"
  if [[ -n "$PROFILE_INTER_TURN_DELAY" ]]; then
    export LLMDBENCH_INFERENCE_PERF_INTER_TURN_DELAY_SECONDS="$PROFILE_INTER_TURN_DELAY"
  fi
fi
if [[ -z "${LLMDBENCH_INFERENCE_PERF_CHAT_EXTRA_BODY+x}" ]]; then
  PROFILE_CHAT_EXTRA_BODY="$(python -c 'import json, sys, yaml; profile = yaml.safe_load(open(sys.argv[1])); print(json.dumps(profile.get("llmdbenchmark", {}).get("chat_extra_body", {})))' "$PROFILE_SOURCE")"
  export LLMDBENCH_INFERENCE_PERF_CHAT_EXTRA_BODY="$PROFILE_CHAT_EXTRA_BODY"
fi
if [[ -z "${LLMDBENCH_INFERENCE_PERF_CLIENT_SIDE_WARMUP+x}" ]]; then
  PROFILE_CLIENT_SIDE_WARMUP="$(python -c 'import sys, yaml; profile = yaml.safe_load(open(sys.argv[1])); value = profile.get("llmdbenchmark", {}).get("client_side_warmup", False); assert isinstance(value, bool), "client_side_warmup must be a boolean"; print(str(value).lower())' "$PROFILE_SOURCE")"
  export LLMDBENCH_INFERENCE_PERF_CLIENT_SIDE_WARMUP="$PROFILE_CLIENT_SIDE_WARMUP"
fi
python -c 'import os, sys, yaml; profile = yaml.safe_load(open(sys.argv[1])); profile.pop("llmdbenchmark", None); profile["storage"]["local_storage"]["path"] = os.environ["LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"]; yaml.safe_dump(profile, sys.stdout, sort_keys=False)' "$PROFILE_SOURCE" >"${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}"
export LLMDBENCH_INFERENCE_PERF_CONFIG_FILE="$(realpath "./${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}")"
export LLMDBENCH_HARNESS_ARGS="--config_file $(realpath ./${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME})"

# inference-perf generates its reports after the final traffic stage drains.
# Expose that boundary so campaign orchestrators can release accelerators while
# report generation and result collection continue.
source "${HARNESS_DIR}/inference-perf-lifecycle.sh"
LLMDBENCH_FINAL_STAGE_ID="$(inference_perf_final_stage_id "./${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}")"

export PYTHONPATH="${HARNESS_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

# Start metrics collection in background if enabled
if [[ "${LLMDBENCH_VLLM_COMMON_METRICS_SCRAPE_ENABLED:-false}" == "true" ]]; then
  echo "Starting metrics collection..."
  "${HARNESS_DIR}/collect_metrics.sh" start >> $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics_collection.log 2>&1 &
  METRICS_COLLECTOR_PID=$!
  echo "Metrics collector started with PID: $METRICS_COLLECTOR_PID"
  echo "Metrics collection logs: $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics_collection.log"
fi

start=$(date +%s.%N)
# Run the adapter as the main module so inference-perf's forkserver workers
# re-import it and apply the patch too (see inference_perf_chat_multiturn.py).
# Its main() also adds the harness.apiKeySecret key to argv inside Python
# (inference_perf_api_key), so the key is never on a shell command line; nothing
# changes when HARNESS_API_KEY is unset.
python -m inference_perf_chat_multiturn $LLMDBENCH_HARNESS_ARGS \
  > >(inference_perf_capture_stream \
    "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR" \
    stdout.log \
    "$LLMDBENCH_FINAL_STAGE_ID" \
    "${LLMDBENCH_RUN_EXPERIMENT_ID:-unknown}") \
  2> >(inference_perf_capture_stream \
    "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR" \
    stderr.log \
    "$LLMDBENCH_FINAL_STAGE_ID" \
    "${LLMDBENCH_RUN_EXPERIMENT_ID:-unknown}" >&2)
export LLMDBENCH_RUN_EXPERIMENT_HARNESS_RC=$?
stop=$(date +%s.%N)

# Stop metrics collection
if [[ "${LLMDBENCH_VLLM_COMMON_METRICS_SCRAPE_ENABLED:-false}" == "true" ]] && [[ -n "${METRICS_COLLECTOR_PID:-}" ]]; then
  echo "Stopping metrics collection..."
  "${HARNESS_DIR}/collect_metrics.sh" stop >> $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics_collection.log 2>&1
  wait $METRICS_COLLECTOR_PID 2>/dev/null || true
  
  # Process collected metrics
  echo "Processing collected metrics..."
  "${HARNESS_DIR}/collect_metrics.sh" process >> $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics_collection.log 2>&1
  
  echo "Metrics collection complete. Check metrics_collection.log for details."
fi

export LLMDBENCH_HARNESS_START=$(date -d "@${start}" --iso-8601=seconds)
export LLMDBENCH_HARNESS_STOP=$(date -d "@${stop}" --iso-8601=seconds)
export LLMDBENCH_HARNESS_DELTA=PT$(echo "$stop - $start" | bc)S
export LLMDBENCH_HARNESS_VERSION=$(cd /workspace/inference-perf 2>/dev/null && git rev-parse HEAD 2>/dev/null || grep '^inference-perf:' /workspace/repos.txt 2>/dev/null | cut -d' ' -f3 || echo 'unknown')

# Write run metadata to a file so the analyzer can read it.
# Environment variables exported here are lost when this subshell exits,
# so the file serves as the handoff mechanism to the analysis phase.
# Escape free text for the double-quoted YAML scalars below. Backslash first, or
# the quote escapes get double-escaped. Control characters are illegal in a
# double-quoted scalar at all, and an unparsable file loses every key in it, not
# just this one.
_yaml_escape() {
  local text="${1:-}" out="" index character
  text="${text//\\/\\\\}"
  text="${text//\"/\\\"}"
  text="${text//$'\t'/\\t}"
  text="${text//$'\n'/\\n}"
  for (( index=0; index<${#text}; index++ )); do
    character="${text:index:1}"
    if [[ "$character" == [[:cntrl:]] ]]; then
      printf -v character '\\x%02x' "'$character"
    fi
    out+="$character"
  done
  printf '%s' "$out"
}
_description_text="$(_yaml_escape "${LLMDBENCH_DESCRIPTION_TEXT:-}")"
_description_keywords="$(_yaml_escape "${LLMDBENCH_DESCRIPTION_KEYWORDS:-}")"
cat > "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/run_metadata.yaml" <<METADATA
harness_start: "${LLMDBENCH_HARNESS_START}"
harness_stop: "${LLMDBENCH_HARNESS_STOP}"
harness_delta: "${LLMDBENCH_HARNESS_DELTA}"
harness_args: "${LLMDBENCH_HARNESS_ARGS}"
harness_version: "${LLMDBENCH_HARNESS_VERSION}"
harness_name: "${LLMDBENCH_HARNESS_NAME:-inference-perf}"
harness_workload: "${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME:-}"
harness_rc: "${LLMDBENCH_RUN_EXPERIMENT_HARNESS_RC}"
experiment_id: "${LLMDBENCH_RUN_EXPERIMENT_ID:-}"
model: "${LLMDBENCH_DEPLOY_CURRENT_MODEL:-}"
endpoint_url: "${LLMDBENCH_HARNESS_STACK_ENDPOINT_URL:-}"
namespace: "${LLMDBENCH_VLLM_COMMON_NAMESPACE:-}"
description_text: "${_description_text}"
description_keywords: "${_description_keywords}"
METADATA
echo "Run metadata written to $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/run_metadata.yaml"

# If benchmark harness returned with an error, exit here
if [[ $LLMDBENCH_RUN_EXPERIMENT_HARNESS_RC -ne 0 ]]; then
  echo "Harness returned with error $LLMDBENCH_RUN_EXPERIMENT_HARNESS_RC"
  exit $LLMDBENCH_RUN_EXPERIMENT_HARNESS_RC
fi
echo "Harness completed successfully."

exit $LLMDBENCH_RUN_EXPERIMENT_HARNESS_RC
