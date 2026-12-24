#!/usr/bin/env bash
export LLMDBENCH_RUN_EXPERIMENT_HARNESS_LOADGEN_EC=1
export LLMDBENCH_RUN_EXPERIMENT_HARNESS_REPORT_EC=1

export LLMDBENCH_RUN_EXPERIMENT_HARNESS_NAME_AUTO=1
export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_AUTO=1
export LLMDBENCH_RUN_EXPERIMENT_HARNESS_MAX_TRIES=${LLMDBENCH_RUN_EXPERIMENT_HARNESS_MAX_TRIES:-3}

# Harness scripts are looked up beside this launcher first, then in the image.
# The harness pod copies the scripts ConfigMap to a writable directory and runs
# the launcher from there, so the copies override the image's even for a
# non-root user that cannot write to /usr/local/bin.
LLMDBENCH_LAUNCHER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

function harness_script_path {
  if [[ -f "${LLMDBENCH_LAUNCHER_DIR}/$1" ]]; then
    echo "${LLMDBENCH_LAUNCHER_DIR}/$1"
  else
    echo "/usr/local/bin/$1"
  fi
}

function show_usage {
    echo -e "Usage: $0 -l/--harness [harness used to generate load (default=$LLMDBENCH_HARNESS_NAME, possible values $(ls $LLMDBENCH_RUN_WORKSPACE_DIR/profiles/ | sed -n ':a;N;$!ba;s/\n/,/g;p')] \n \
                                        -w/--workload [workload to be used by the harness (default=$LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME, possible values (\"ls $LLMDBENCH_RUN_WORKSPACE_DIR/profiles/*/*.yaml\")] \n \
                                        -h/--help (show this help)"
}

while [[ $# -gt 0 ]]
do
    key="$1"

    case $key in
        -l=*|--harness=*)
        export LLMDBENCH_HARNESS_NAME=$(echo $key | cut -d '=' -f 2)
        export LLMDBENCH_RUN_EXPERIMENT_HARNESS_NAME_AUTO=0
        ;;
        -l|--harness)
        export LLMDBENCH_HARNESS_NAME="$2"
        export LLMDBENCH_RUN_EXPERIMENT_HARNESS_NAME_AUTO=0
        shift
        ;;
        -w=*|--workload=*)
        export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME=$(echo $key | cut -d '=' -f 2)
        export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_AUTO=0
        ;;
        -w|--workload)
        export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME="$2"
        export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_AUTO=0
        shift
        ;;
        -h|--help)
        show_usage
        mkdir -p ~/.kube
        if [[ ! -z ${LLMDBENCH_BASE64_CONTEXT_CONTENTS} ]]; then
            echo ${LLMDBENCH_BASE64_CONTEXT_CONTENTS} | base64 -d > ~/.kube/config
            if [[ $LLMDBENCH_CLUSTER_TYPE == "Kind" ]]; then
              sed -i "s^127.0.0.1:.*^kubernetes.default^g" ~/.kube/config
            fi
        fi
        if [[ "${BASH_SOURCE[0]}" == "${0}" ]]
        then
            exit 0
        else
            return 0
        fi
        ;;
        *)
        echo "ERROR: unknown option \"$key\""
        show_usage
        exit 1
        ;;
        esac
        shift
done

if [[ ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_NAME_AUTO} -eq 0 ]]; then
  export LLMDBENCH_RUN_EXPERIMENT_HARNESS=$(find "${LLMDBENCH_LAUNCHER_DIR}" /usr/local/bin | grep ${LLMDBENCH_HARNESS_NAME}.*-llm-d-benchmark | rev | cut -d '/' -f 1 | rev | sort -u)
  export LLMDBENCH_RUN_EXPERIMENT_ANALYZER=$(find "${LLMDBENCH_LAUNCHER_DIR}" /usr/local/bin | grep ${LLMDBENCH_HARNESS_NAME}.*-analyze_results | rev | cut -d '/' -f 1 | rev | sort -u)
  export LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR_SUFFIX=$(echo $LLMDBENCH_RUN_EXPERIMENT_HARNESS | sed "s^-llm-d-benchmark^^g" | cut -d '.' -f 1)_${LLMDBENCH_RUN_EXPERIMENT_ID}_${LLMDBENCH_HARNESS_STACK_NAME}
  export LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR=$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR_PREFIX/$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR_SUFFIX
  export LLMDBENCH_CONTROL_WORK_DIR=$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR
fi

if [[ ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_AUTO} -eq 0 ]]; then
  true
else
  if [[ ! -z ${LLMDBENCH_BASE64_HARNESS_WORKLOAD_CONTENTS} ]]; then
    echo ${LLMDBENCH_BASE64_HARNESS_WORKLOAD_CONTENTS} | base64 -d > ${LLMDBENCH_RUN_WORKSPACE_DIR}/${LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME}
  fi
fi

export LLMDBENCH_HARNESS_GIT_REPO=$(cat ${LLMDBENCH_RUN_WORKSPACE_DIR}/repos.txt | grep ^${LLMDBENCH_HARNESS_NAME}: | cut -d ":" -f 2,3 | cut -d ' ' -f 2 | tr -d ' ')
export LLMDBENCH_HARNESS_GIT_BRANCH=$(cat ${LLMDBENCH_RUN_WORKSPACE_DIR}/repos.txt | grep ^${LLMDBENCH_HARNESS_NAME}: | cut -d " " -f 3 | tr -d ' ')

export LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME=$(echo $LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME".yaml" | sed "s^.yaml.yaml^.yaml^g")
export LLMDBENCH_RUN_EXPERIMENT_HARNESS_DIR=$(echo $LLMDBENCH_RUN_EXPERIMENT_HARNESS | sed "s^-llm-d-benchmark^^g" | cut -d '.' -f 1)

mkdir -p ~/.kube
if [[ ! -z ${LLMDBENCH_BASE64_CONTEXT_CONTENTS} ]]; then
  echo ${LLMDBENCH_BASE64_CONTEXT_CONTENTS} | base64 -d > ~/.kube/config
  if [[ $LLMDBENCH_CLUSTER_TYPE == "Kind" ]]; then
    sed -i "s^127.0.0.1:.*^kubernetes.default^g" ~/.kube/config
  fi
fi

if [[ -f ~/.bashrc ]]; then
  mv -f ~/.bashrc ~/fixbashrc
fi

if [[ ! -z $LLMDBENCH_RUN_DATASET_DIR ]]; then
  mkdir -p $LLMDBENCH_RUN_DATASET_DIR
fi

# s3:// is not fetched here (wget cannot): inference-perf's otel_trace_replay
# reads it directly and aiperf's harness script downloads it, both with boto3.
if [[ -n $LLMDBENCH_RUN_DATASET_URL && $LLMDBENCH_RUN_DATASET_URL != s3://* ]]; then
  pushd $LLMDBENCH_RUN_DATASET_DIR > /dev/null 2>&1
  wget --no-clobber ${LLMDBENCH_RUN_DATASET_URL}
  popd > /dev/null 2>&1
fi

env | grep ^LLMDBENCH | grep -v BASE64 | sort

LLMDBENCH_RUN_EXPERIMENT_HARNESS_PATH=$(harness_script_path "${LLMDBENCH_RUN_EXPERIMENT_HARNESS}")
LLMDBENCH_RUN_EXPERIMENT_ANALYZER_PATH=$(harness_script_path "${LLMDBENCH_RUN_EXPERIMENT_ANALYZER}")

echo "Running harness: ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_PATH}"
counter=1
while [[ $LLMDBENCH_RUN_EXPERIMENT_HARNESS_LOADGEN_EC -ne 0 && "${counter}" -le $LLMDBENCH_RUN_EXPERIMENT_HARNESS_MAX_TRIES ]]; do
  ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_PATH}
  ec=$?
  # llmdbenchmark run --run-budget writes this when it asks the harness to stop:
  # whatever the load generator returned, it was stopped on purpose, so neither
  # retry it nor fail the pod -- go on to the analyzer with what it wrote.
  if [[ -f "${LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR}/.llmdbench_stop_requested" ]]; then
    echo "Stop requested by llmdbenchmark (--run-budget); harness returned ${ec}, not retrying"
    export LLMDBENCH_RUN_EXPERIMENT_HARNESS_LOADGEN_EC=0
    break
  fi
  if [[ $ec -ne 0 ]]; then
    echo "execution of ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_PATH} failed, wating 30 seconds and trying again"
    sleep 30
    counter="$(( ${counter} + 1 ))"
    set -x
  else
    export LLMDBENCH_RUN_EXPERIMENT_HARNESS_LOADGEN_EC=0
  fi
done
echo "Harness completed: ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_PATH}"

if [[ -f ~/fixbashrc ]]; then
  mv -f ~/fixbashrc ~/.bashrc
fi

echo "Running analysis: ${LLMDBENCH_RUN_EXPERIMENT_ANALYZER_PATH}"
counter=1
while [[ $LLMDBENCH_RUN_EXPERIMENT_HARNESS_REPORT_EC -ne 0 && "${counter}" -le $LLMDBENCH_RUN_EXPERIMENT_HARNESS_MAX_TRIES ]]; do
${LLMDBENCH_RUN_EXPERIMENT_ANALYZER_PATH}
ec=$?
if [[ $ec -ne 0 ]]; then
    echo "execution of ${LLMDBENCH_RUN_EXPERIMENT_ANALYZER_PATH} failed, wating 30 seconds and trying again"
    sleep 30
    counter="$(( ${counter} + 1 ))"
    set -x
  else
    export LLMDBENCH_RUN_EXPERIMENT_HARNESS_REPORT_EC=0
  fi
done


if [[ $LLMDBENCH_RUN_EXPERIMENT_HARNESS_NAME_AUTO -eq 0 ]]; then
  echo "Done. Data is available at \"$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR\""
fi
# Only the load generator decides the exit code. Analysis is post-processing over
# results already on the PVC and is re-runnable, so its failure must not discard
# a completed benchmark.
if [[ $LLMDBENCH_RUN_EXPERIMENT_HARNESS_REPORT_EC -ne 0 ]]; then
  echo "WARNING: analysis failed after ${LLMDBENCH_RUN_EXPERIMENT_HARNESS_MAX_TRIES} attempt(s); results in \"$LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR\" are intact"
fi
exit $LLMDBENCH_RUN_EXPERIMENT_HARNESS_LOADGEN_EC
