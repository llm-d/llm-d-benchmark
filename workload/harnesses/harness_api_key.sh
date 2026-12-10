#!/usr/bin/env bash
# Endpoint API key helpers for the harness scripts (harness.apiKeySecret).
#
# The harness pod gets the key as HARNESS_API_KEY through a secretKeyRef (nok8s
# forwards it by name). These helpers hand it to each tool without ever putting
# it on a command line, which /proc/<pid>/cmdline and `set -x` traces expose.
# Without HARNESS_API_KEY every helper is a no-op, so endpoints that need no key
# behave exactly as before.
#
# Source it from a harness script:
#   . "${HARNESS_DIR}/harness_api_key.sh"

# Refuse a key that is set but empty: the Secret key exists with no value, and
# running on would only show up later as a run of 401s.
harness_api_key_check() {
  if [[ -n "${HARNESS_API_KEY+x}" && -z "${HARNESS_API_KEY}" ]]; then
    echo "ERROR: HARNESS_API_KEY is empty: the Secret key named by harness.apiKeySecret has no value" >&2
    return 1
  fi
  # A line break makes an invalid Authorization header; a Secret made with
  # --from-file from a file ending in a newline has one.
  if [[ "${HARNESS_API_KEY:-}" == *$'\n'* || "${HARNESS_API_KEY:-}" == *$'\r'* ]]; then
    echo "ERROR: HARNESS_API_KEY contains a line break: create the Secret from the key alone (printf '%s', not echo)" >&2
    return 1
  fi
  return 0
}

# OPENAI_API_KEY, for the tools that read their key from it: vllm bench serve,
# bench_serving (inferencemax) and lm-eval's local-completions.
harness_api_key_export_openai() {
  harness_api_key_check || return 1
  if [[ -n "${HARNESS_API_KEY:-}" ]]; then
    export OPENAI_API_KEY="${HARNESS_API_KEY}"
  fi
  return 0
}

# curl, plus the key as a bearer header when there is one. The header reaches
# curl as a config file on a file descriptor (printf is a builtin), never argv.
harness_curl() {
  if [[ -n "${HARNESS_API_KEY:-}" ]]; then
    local key="${HARNESS_API_KEY//\\/\\\\}"
    key="${key//\"/\\\"}"
    curl --config <(printf 'header = "Authorization: Bearer %s"\n' "${key}") "$@"
  else
    curl "$@"
  fi
}
