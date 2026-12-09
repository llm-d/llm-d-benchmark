#!/usr/bin/env bash

# Sibling scripts (collect_metrics.sh, ...) come from this script's own directory:
# the pod's writable copy of the scripts ConfigMap, or /usr/local/bin in the image.
HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo Using experiment result dir: "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
mkdir -p "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
pushd "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR" > /dev/null  2>&1

# Guard: an unsupported/unavailable "profile" value (e.g. "replay", which is
# only on guidellm main and not yet in a PyPI release) is rejected by
# guidellm's own CLI validation, but that error gets swallowed during argument
# parsing and resurfaces as a misleading "Missing field '--target': Field
# required", sending operators off to debug the wrong thing. Check the
# requested profile against what the installed guidellm actually supports
# before invoking it, so the real cause is reported up front.
# guidellm v0.7 nested the scenario under "spec" and made the profile an
# object keyed by "kind"; read the pre-v0.7 flat ".profile" as a fallback.
requested_profile=$(yq -r '.spec.profile.kind // .profile // ""' ${LLMDBENCH_RUN_WORKSPACE_DIR}/profiles/guidellm/${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME})
if [[ -n "$requested_profile" ]] && [[ "$requested_profile" != "null" ]]; then
  # v0.7 replaced the ProfileType/StrategyType literals with pydantic class
  # registries; try those first, then fall back to the old literals so the
  # guard keeps working against either version.
  supported_profiles=$(python3 -c "
from guidellm.benchmark.schemas import ProfileArgs
from guidellm.scheduler import SchedulingStrategy
print(' '.join(sorted(set(ProfileArgs.registry) | set(SchedulingStrategy.registry))))
" 2>/dev/null)
  if [[ -z "$supported_profiles" ]]; then
    supported_profiles=$(python3 -c "
from guidellm.benchmark import ProfileType
from guidellm.scheduler import StrategyType
from guidellm.utils.typing import get_literal_vals
print(' '.join(sorted(get_literal_vals(ProfileType | StrategyType))))
" 2>/dev/null)
  fi
  if [[ -n "$supported_profiles" ]] && [[ " $supported_profiles " != *" $requested_profile "* ]]; then
    echo "ERROR: workload profile '${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}' requests profile '${requested_profile}', which the installed guidellm ($(guidellm --version 2>/dev/null)) does not support. Supported profiles: ${supported_profiles}. If '${requested_profile}' is a newer guidellm feature (e.g. 'replay'), the benchmark image's guidellm pin needs to be updated to a version/commit that supports it." >&2
    exit 1
  fi
fi

export LLMDBENCH_HARNESS_ARGS="--scenario ${LLMDBENCH_RUN_WORKSPACE_DIR}/profiles/guidellm/${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME} --output kind=json,path=${LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR}/results.json --disable-progress"

# Endpoint API key (harness.apiKeySecret) and tokenizer. guidellm reads both
# only from the scenario, so a private copy of the scenario gets them, written by
# yq from the environment and deleted when this script exits;
# LLMDBENCH_HARNESS_ARGS keeps naming the original.
# - HARNESS_API_KEY: spec.backend.api_key, a secret field guidellm never prints.
#   The copy also routes guidellm's startup check, GET /health, to /v1/models
#   unless the scenario routes /health itself: gateways such as LiteLLM answer
#   /health only for admin keys.
# - GUIDELLM_TOKENIZER (pass it with -g): spec.tokenizer, for a model served
#   under a name that is not a Hugging Face id. Without it guidellm tokenizes
#   with the served model name, as before.
# Without either, guidellm runs the original scenario. Done before metrics
# collection starts, so a failure here leaves no collector running.
. "${HARNESS_DIR}/harness_api_key.sh"
harness_api_key_check || exit 1
GUIDELLM_ARGS="$LLMDBENCH_HARNESS_ARGS"
if [[ -n "${HARNESS_API_KEY:-}" || -n "${GUIDELLM_TOKENIZER:-}" ]]; then
  scenario=${LLMDBENCH_RUN_WORKSPACE_DIR}/profiles/guidellm/${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}
  # A private directory (mode 700): guidellm reads a scenario only from a file
  # named *.yaml or *.json.
  scenario_dir=$(mktemp -d "${TMPDIR:-/tmp}/guidellm-scenario.XXXXXX") || exit 1
  trap 'rm -rf "$scenario_dir"' EXIT
  scenario_with_key=$scenario_dir/scenario.yaml
  # python-yq (the jq wrapper of the main image) and mikefarah's yq (the s390x
  # image) spell the environment lookup and YAML output differently; mikefarah's
  # quotes the key, so a key such as "yes" stays a string for guidellm.
  if yq --version 2>&1 | grep -q mikefarah; then
    env_value() { echo "strenv($1)"; }
    quoted=' | .spec.backend.api_key style="double"'
    add=(yq)
  else
    env_value() { echo "env.$1"; }
    quoted=''
    add=(yq -y)
  fi
  expression='.'
  if [[ -n "${HARNESS_API_KEY:-}" ]]; then
    expression+=" | .spec.backend.api_key = $(env_value HARNESS_API_KEY)$quoted"
    expression+=' | .spec.backend.api_routes["/health"] = (.spec.backend.api_routes["/health"] // "v1/models")'
  fi
  if [[ -n "${GUIDELLM_TOKENIZER:-}" ]]; then
    expression+=" | .spec.tokenizer = {\"kind\": \"huggingface_auto\", \"model\": $(env_value GUIDELLM_TOKENIZER)}"
  fi
  (umask 077 && "${add[@]}" "$expression" "$scenario" > "$scenario_with_key") || exit 1
  GUIDELLM_ARGS=${LLMDBENCH_HARNESS_ARGS/"--scenario $scenario "/"--scenario $scenario_with_key "}
  if [[ "$GUIDELLM_ARGS" == "$LLMDBENCH_HARNESS_ARGS" ]]; then
    echo "ERROR: could not point guidellm at its scenario copy" >&2
    exit 1
  fi
fi

# Start metrics collection in background if enabled
if [[ "${LLMDBENCH_VLLM_COMMON_METRICS_SCRAPE_ENABLED:-false}" == "true" ]]; then
  echo "Starting metrics collection..."
  "${HARNESS_DIR}/collect_metrics.sh" start >> $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics_collection.log 2>&1 &
  METRICS_COLLECTOR_PID=$!
  echo "Metrics collector started with PID: $METRICS_COLLECTOR_PID"
  echo "Metrics collection logs: $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics_collection.log"
fi

start=$(date +%s.%N)
guidellm run $GUIDELLM_ARGS > >(tee -a $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stdout.log) 2> >(tee -a $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stderr.log >&2)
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
export LLMDBENCH_HARNESS_VERSION=$(guidellm --version)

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
harness_name: "${LLMDBENCH_HARNESS_NAME:-guidellm}"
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
