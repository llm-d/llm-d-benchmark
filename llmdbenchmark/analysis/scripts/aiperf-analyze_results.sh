#!/usr/bin/env bash

# Convert results into universal format, one report per aiperf result set. A
# single run writes profile_export_aiperf.json at the top of the results
# directory; a sweep (--concurrency 1,2) writes one per value, in a directory
# named after it (concurrency_1/), and its cross-value summaries under other
# names (profile_export_aiperf_sweep.json, ..._aggregate.json). The report name
# carries the directory: benchmark_report_v0.2,_concurrency_1_profile_export_aiperf.json.yaml.
export LLMDBENCH_RUN_EXPERIMENT_CONVERT_RC=0
results=$(cd "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR" && find . -name 'profile_export_aiperf.json' | sed 's|^\./||' | sort)
if [[ -z "$results" ]]; then
  echo "No profile_export_aiperf.json found in $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
fi
for result_rel in $results; do
  result=$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/$result_rel
  result_fname=${result_rel//\//_}

  echo "Converting $result_fname to Benchmark Report v0.1"
  benchmark-report $result -b 0.1 -w aiperf $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/benchmark_report,_$result_fname.yaml 2> >(tee -a $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stderr.log >&2)
  rc=$?

  # Report errors but don't quit
  if [[ $rc -ne 0 ]]; then
    echo "benchmark-report returned with error $rc converting: $result"
    export LLMDBENCH_RUN_EXPERIMENT_CONVERT_RC=$rc
  fi
  echo
  echo "Converting $result_fname to Benchmark Report v0.2"
  benchmark-report $result -b 0.2 -w aiperf $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/benchmark_report_v0.2,_$result_fname.yaml 2> >(tee -a $LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stderr.log >&2)
  rc=$?
  # Report errors but don't quit
  if [[ $rc -ne 0 ]]; then
    echo "benchmark-report returned with error $rc converting: $result"
    export LLMDBENCH_RUN_EXPERIMENT_CONVERT_RC=$rc
  fi
done

if [[ $LLMDBENCH_RUN_EXPERIMENT_CONVERT_RC -ne 0 ]]; then
  echo "Results data conversion completed with errors."
  exit $LLMDBENCH_RUN_EXPERIMENT_CONVERT_RC
fi
echo "Results data conversion completed successfully."

mkdir -p "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/analysis"
python3 /usr/local/bin/extract_summary.py "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR"
_summary_rc=$?

# Integrate vLLM metrics into benchmark report(s) v0.2
_metrics_dir="$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/metrics"
if [[ -f "$_metrics_dir/processed/metrics_summary.json" ]]; then
  echo "Integrating metrics summary into benchmark report(s) v0.2..."
  python3 /usr/local/bin/embed_metrics.py "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR" 2>&1 | tee -a "$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR/stderr.log" || true
fi

exit $_summary_rc
