#!/bin/bash
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Default Slurm batch template for AlphaEvolve Evaluator workers.
# Header #SBATCH directives use ${_...} tokens expanded by SlurmClient prior to
# submission; executable runtime variables are passed structurally via
# slurmrestd job_spec["environment"] to avoid shell injection.

#SBATCH --job-name=${_JOB_ID}
#SBATCH --partition=${_SLURM_PARTITION}
#SBATCH --nodes=${_SLURM_NODES}
#SBATCH --ntasks-per-node=${_SLURM_NTASKS_PER_NODE}
#SBATCH --cpus-per-task=${_SLURM_CPUS_PER_TASK}
#SBATCH --mem=${_SLURM_MEM}
#SBATCH --time=${_SLURM_TIME_LIMIT}
#SBATCH --output=${_MOUNT_PATH}/${_USER_EXPERIMENT_NAME}/logs/slurm_${_JOB_ID}_%j.out
#SBATCH --error=${_MOUNT_PATH}/${_USER_EXPERIMENT_NAME}/logs/slurm_${_JOB_ID}_%j.err

set -uo pipefail

export _PROJECT_ID="${_PROJECT_ID:-}"
export OUTPUT_DIR="${OUTPUT_DIR:-${_MOUNT_PATH:-}}"
export _JOB_ID="${_JOB_ID:-}"
export _CANDIDATE_PROGRAM_ID="${_CANDIDATE_PROGRAM_ID:-}"
export _CLIENT_EVALUATOR_SCRIPT="${_CLIENT_EVALUATOR_SCRIPT:-}"
export _CLIENT_EVALUATOR_METHOD="${_CLIENT_EVALUATOR_METHOD:-}"
export _PROGRAMS_DIR="${_PROGRAMS_DIR:-}"
export _MOUNT_PATH="${_MOUNT_PATH:-}"
export _CLOUD_BUCKET_NAME="${_CLOUD_BUCKET_NAME:-}"
export _USER_EXPERIMENT_NAME="${_USER_EXPERIMENT_NAME:-}"
export _CANDIDATE_DIR="${_CANDIDATE_DIR:-}"
export _EVALUATOR_IMAGE_URI="${_EVALUATOR_IMAGE_URI:-}"
export _EVALUATOR_SIF_PATH="${_EVALUATOR_SIF_PATH:-}"
export _SLURM_CONTAINER_RUNTIME="${_SLURM_CONTAINER_RUNTIME:-auto}"
export _SLURM_GPUS="${_SLURM_GPUS:-0}"

EXP_ROOT="${_MOUNT_PATH}/${_USER_EXPERIMENT_NAME}"
LOGS_DIR="${EXP_ROOT}/logs"
mkdir -p "${LOGS_DIR}" "${_CANDIDATE_DIR}" || true

write_exit_status() {
  local code="$1"
  local tmp_file
  tmp_file="$(mktemp "${_CANDIDATE_DIR}/.exit_status.XXXXXX")" || return 1
  if printf '%s\n' "${code}" > "${tmp_file}"; then
    mv -f "${tmp_file}" "${_CANDIDATE_DIR}/exit_status.txt"
  else
    rm -f "${tmp_file}"
    return 1
  fi
}

fetch_ar_token() {
  local token=""
  token="$(/usr/bin/python3 -c '
import json, urllib.request
req = urllib.request.Request(
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
    headers={"Metadata-Flavor": "Google"},
)
with urllib.request.urlopen(req, timeout=10) as r:
    print(json.loads(r.read().decode())["access_token"])
' 2>/dev/null || true)"
  if [[ -z "${token}" ]] && command -v gcloud >/dev/null 2>&1; then
    token="$(gcloud auth print-access-token 2>/dev/null || true)"
  fi
  printf '%s' "${token}"
}

TOTAL_TASKS="${SLURM_NTASKS:-}"
if [[ ! "${TOTAL_TASKS}" =~ ^[0-9]+$ ]]; then
  _nodes="${SLURM_JOB_NUM_NODES:-1}"
  _tpn="${SLURM_NTASKS_PER_NODE:-1}"
  _tpn="${_tpn%%(*}"
  if [[ "${_nodes}" =~ ^[0-9]+$ && "${_tpn}" =~ ^[0-9]+$ ]]; then
    TOTAL_TASKS=$(( 10#${_nodes} * 10#${_tpn} ))
  else
    TOTAL_TASKS=1
  fi
fi
RUN_STATUS=1

if [[ "${_SLURM_CONTAINER_RUNTIME}" == "apptainer" ]] || { [[ "${_SLURM_CONTAINER_RUNTIME}" == "auto" ]] && command -v apptainer >/dev/null 2>&1; }; then
  IMAGE_REF="${_EVALUATOR_SIF_PATH}"
  AR_TOKEN=""
  if [[ -z "${IMAGE_REF}" || ! -f "${IMAGE_REF}" ]]; then
    if [[ -z "${_EVALUATOR_IMAGE_URI}" ]]; then
      echo "ERROR: Evaluator SIF '${_EVALUATOR_SIF_PATH}' not found and _EVALUATOR_IMAGE_URI is empty." >&2
      write_exit_status 1
      exit 1
    fi
    IMAGE_REF="docker://${_EVALUATOR_IMAGE_URI}"
  fi

  BIND_ARGS=(
    --bind "${_CANDIDATE_DIR}:${_CANDIDATE_DIR}"
    --bind "${LOGS_DIR}:${LOGS_DIR}"
  )
  if [[ -d "${EXP_ROOT}/source" ]]; then
    BIND_ARGS+=(--bind "${EXP_ROOT}/source:${EXP_ROOT}/source:ro")
  fi
  if [[ -d "${EXP_ROOT}/data" ]]; then
    BIND_ARGS+=(--bind "${EXP_ROOT}/data:${EXP_ROOT}/data:ro")
  fi

  # Relax IPC/PID namespace isolation only for multi-task MPI runs.
  APPTAINER_FLAGS=(--cleanenv --contain --no-home --pwd /tmp)
  if [[ "${TOTAL_TASKS}" -le 1 ]]; then
    APPTAINER_FLAGS+=(--ipc --pid)
  fi

  APPTAINER_ENV=(
    --env _PROJECT_ID="${_PROJECT_ID}"
    --env OUTPUT_DIR="${_MOUNT_PATH}"
    --env _JOB_ID="${_JOB_ID}"
    --env _CANDIDATE_PROGRAM_ID="${_CANDIDATE_PROGRAM_ID}"
    --env _CLIENT_EVALUATOR_SCRIPT="${_CLIENT_EVALUATOR_SCRIPT}"
    --env _CLIENT_EVALUATOR_METHOD="${_CLIENT_EVALUATOR_METHOD}"
    --env _PROGRAMS_DIR="${_PROGRAMS_DIR}"
    --env _MOUNT_PATH="${_MOUNT_PATH}"
    --env _CLOUD_BUCKET_NAME="${_CLOUD_BUCKET_NAME}"
    --env _USER_EXPERIMENT_NAME="${_USER_EXPERIMENT_NAME}"
    --env _CANDIDATE_DIR="${_CANDIDATE_DIR}"
  )
  if [[ "${_SLURM_GPUS}" -gt 0 ]] 2>/dev/null; then
    APPTAINER_FLAGS+=(--nv)
  fi

  if [[ "${TOTAL_TASKS}" -gt 1 ]]; then
    if [[ "${IMAGE_REF}" == docker://* ]]; then
      AR_TOKEN="$(fetch_ar_token)"
    fi
    # Pass AR_TOKEN via command-scoped env (not globally exported or in argv),
    # then unset it inside each rank subshell so only apptainer exec receives it.
    # shellcheck disable=SC2016
    _AE_AR_TOKEN="${AR_TOKEN}" srun --mpi=pmix /bin/bash -c '
      set -uo pipefail
      rank_token="${_AE_AR_TOKEN:-}"
      unset _AE_AR_TOKEN
      rank_scratch="$(mktemp -d "${TMPDIR:-/tmp}/ae_eval.XXXXXX")"
      trap '\''rm -rf "${rank_scratch}"'\'' EXIT
      # Forward MPI/Slurm vars via APPTAINERENV_* (honored by --cleanenv) to
      # avoid --env comma splitting on key=val,key=val values (e.g. SLURM_TRES_*)
      # and --env-file shell-parsing failures on semicolons (e.g. PMIX_SERVER_URI*).
      if [[ -n "${RANK+x}" ]]; then
        export -- "APPTAINERENV_RANK=${RANK}"
      fi
      for prefix in SLURM_ PMIX_ PMI_ OMPI_COMM_WORLD_; do
        while IFS= read -r var; do
          [[ -n "${var}" && "${var}" != SLURM_JWT* && "${var}" != SLURM_REST_* ]] || continue
          export -- "APPTAINERENV_${var}=${!var}"
        done < <(compgen -v "${prefix}" || true)
      done
      pmix_binds=()
      seen_pmix=":"
      for pmix_var in PMIX_SERVER_TMPDIR PMIX_SYSTEM_TMPDIR; do
        pmix_dir="${!pmix_var:-}"
        while [[ "${pmix_dir}" == */ && "${pmix_dir}" != "/" ]]; do
          pmix_dir="${pmix_dir%/}"
        done
        if [[ -n "${pmix_dir}" && "${pmix_dir}" == /* && "${pmix_dir}" != "/" && "${pmix_dir}" != "/tmp" && -d "${pmix_dir}" && "${seen_pmix}" != *":${pmix_dir}:"* ]]; then
          pmix_binds+=(--bind "${pmix_dir}:${pmix_dir}")
          seen_pmix+="${pmix_dir}:"
        fi
      done
      image_ref="$1"
      shift
      if [[ -n "${rank_token}" ]]; then
        APPTAINER_DOCKER_USERNAME="oauth2accesstoken" \
        APPTAINER_DOCKER_PASSWORD="${rank_token}" \
          apptainer exec --bind "${rank_scratch}:/tmp" "${pmix_binds[@]}" "$@" "${image_ref}" \
          /opt/venv/bin/python -m alpha_evolve.runner --mode evaluator
      else
        apptainer exec --bind "${rank_scratch}:/tmp" "${pmix_binds[@]}" "$@" "${image_ref}" \
          /opt/venv/bin/python -m alpha_evolve.runner --mode evaluator
      fi
    ' _ "${IMAGE_REF}" "${APPTAINER_FLAGS[@]}" "${BIND_ARGS[@]}" "${APPTAINER_ENV[@]}"
    RUN_STATUS=$?
  else
    LOCAL_SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/ae_eval.XXXXXX")"
    trap 'rm -rf "${LOCAL_SCRATCH}"' EXIT
    if [[ "${IMAGE_REF}" == docker://* ]]; then
      AR_TOKEN="$(fetch_ar_token)"
    fi
    if [[ -n "${AR_TOKEN}" ]]; then
      APPTAINER_DOCKER_USERNAME="oauth2accesstoken" \
      APPTAINER_DOCKER_PASSWORD="${AR_TOKEN}" \
        apptainer exec --bind "${LOCAL_SCRATCH}:/tmp" "${APPTAINER_FLAGS[@]}" "${BIND_ARGS[@]}" "${APPTAINER_ENV[@]}" \
        "${IMAGE_REF}" /opt/venv/bin/python -m alpha_evolve.runner --mode evaluator
      RUN_STATUS=$?
    else
      apptainer exec --bind "${LOCAL_SCRATCH}:/tmp" "${APPTAINER_FLAGS[@]}" "${BIND_ARGS[@]}" "${APPTAINER_ENV[@]}" \
        "${IMAGE_REF}" /opt/venv/bin/python -m alpha_evolve.runner --mode evaluator
      RUN_STATUS=$?
    fi
  fi
elif [[ "${_SLURM_CONTAINER_RUNTIME}" == "docker" ]] || { [[ "${_SLURM_CONTAINER_RUNTIME}" == "auto" ]] && command -v docker >/dev/null 2>&1; }; then
  if [[ -z "${_EVALUATOR_IMAGE_URI}" ]]; then
    echo "ERROR: Docker runtime requires non-empty _EVALUATOR_IMAGE_URI (apptainer unavailable for SIF '${_EVALUATOR_SIF_PATH}')." >&2
    RUN_STATUS=1
  elif [[ "${TOTAL_TASKS}" -gt 1 ]]; then
    echo "ERROR: Multi-task/multi-node Slurm allocations (SLURM_NTASKS=${TOTAL_TASKS}) are not supported with the Docker runtime; use Apptainer." >&2
    RUN_STATUS=1
  else
    DOCKER_CONFIG="$(mktemp -d "${TMPDIR:-/tmp}/ae_docker.XXXXXX")"
    export DOCKER_CONFIG
    trap 'rm -rf "${DOCKER_CONFIG}"' EXIT
    AR_TOKEN="$(fetch_ar_token)"
    if [[ -n "${AR_TOKEN}" && "${_EVALUATOR_IMAGE_URI}" == *"/"* ]]; then
      printf '%s' "${AR_TOKEN}" | docker login -u oauth2accesstoken --password-stdin "https://${_EVALUATOR_IMAGE_URI%%/*}" >/dev/null
    fi
    DOCKER_VOLS=(
      -v "${_CANDIDATE_DIR}:${_CANDIDATE_DIR}"
      -v "${LOGS_DIR}:${LOGS_DIR}"
    )
    if [[ -d "${EXP_ROOT}/source" ]]; then
      DOCKER_VOLS+=(-v "${EXP_ROOT}/source:${EXP_ROOT}/source:ro")
    fi
    if [[ -d "${EXP_ROOT}/data" ]]; then
      DOCKER_VOLS+=(-v "${EXP_ROOT}/data:${EXP_ROOT}/data:ro")
    fi
    DOCKER_GPU_ARGS=()
    if [[ "${_SLURM_GPUS}" -gt 0 ]] 2>/dev/null; then
      DOCKER_GPU_ARGS+=(--gpus all)
    fi
    docker run --rm --user "$(id -u):$(id -g)" \
      "${DOCKER_GPU_ARGS[@]}" \
      "${DOCKER_VOLS[@]}" \
      -e _PROJECT_ID="${_PROJECT_ID}" \
      -e OUTPUT_DIR="${_MOUNT_PATH}" \
      -e _JOB_ID="${_JOB_ID}" \
      -e _CANDIDATE_PROGRAM_ID="${_CANDIDATE_PROGRAM_ID}" \
      -e _CLIENT_EVALUATOR_SCRIPT="${_CLIENT_EVALUATOR_SCRIPT}" \
      -e _CLIENT_EVALUATOR_METHOD="${_CLIENT_EVALUATOR_METHOD}" \
      -e _PROGRAMS_DIR="${_PROGRAMS_DIR}" \
      -e _MOUNT_PATH="${_MOUNT_PATH}" \
      -e _CLOUD_BUCKET_NAME="${_CLOUD_BUCKET_NAME}" \
      -e _USER_EXPERIMENT_NAME="${_USER_EXPERIMENT_NAME}" \
      -e _CANDIDATE_DIR="${_CANDIDATE_DIR}" \
      "${_EVALUATOR_IMAGE_URI}" --mode evaluator
    RUN_STATUS=$?
  fi
elif [[ "${_SLURM_CONTAINER_RUNTIME}" == "local" ]]; then
  LOCAL_ARGS=()
  if [[ -d "${EXP_ROOT}/source" ]]; then
    LOCAL_ARGS=("${EXP_ROOT}/source")
  fi
  python3 -m alpha_evolve.runner --mode evaluator "${LOCAL_ARGS[@]}"
  RUN_STATUS=$?
else
  echo "ERROR: No supported container runtime available for _SLURM_CONTAINER_RUNTIME=${_SLURM_CONTAINER_RUNTIME}." >&2
  RUN_STATUS=1
fi

write_exit_status "${RUN_STATUS}"
exit "${RUN_STATUS}"
