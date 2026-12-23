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

"""Slurm REST API (`slurmrestd`) client for AlphaEvolve candidate evaluation.

Allows the AlphaEvolve controller to run inside its container image without
host Slurm CLI binaries (`sbatch`, `squeue`, `scancel`, `sacct`) by talking
directly to `slurmrestd` over HTTP(S) with Slurm JWT authentication.
"""

import concurrent.futures
import getpass
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

import requests

from .config import ControllerConfig
from .utils import create_full_programs_path, write_file_to_gcs

logger = logging.getLogger(__name__)

_DEFAULT_SLURM_REST_API_VERSION = "v0.0.42"
_TOKEN_RE = re.compile(r"\$\{(_[A-Z0-9_]+)\}")
_SAFE_ID_RE = re.compile(r"\A[a-zA-Z0-9._-]+\Z")
_SLURM_JOB_ID_RE = re.compile(r"\A[0-9]+(_[0-9]+)?\Z")
_MEM_RE = re.compile(r"\A(\d+)([KMGTPkmgpt]?)\Z")
_SLURM_OPENAPI_PATH_RE = re.compile(r"^/slurm/(v\d+\.\d+\.\d+)/")
_SLURMDB_OPENAPI_PATH_RE = re.compile(r"^/slurmdb/(v\d+\.\d+\.\d+)/")

_ACTIVE_SLURM_STATES: Set[str] = {
    "PENDING",
    "RUNNING",
    "CONFIGURING",
    "COMPLETING",
    "REQUEUED",
    "STAGE_OUT",
    "SUSPENDED",
    "RESIZING",
    "SIGNALING",
}
_PREEMPTION_SLURM_STATES: Set[str] = {"PREEMPTED", "NODE_FAIL"}
_BENIGN_CANCEL_MESSAGES = (
    "invalid job id",
    "already completing",
    "already completed",
)

_DEFAULT_EVAL_SLURM_TEMPLATE = r"""#!/bin/bash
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
"""


def _is_safe_id(value: Optional[str]) -> bool:
    """Returns True when value is a safe single identifier (no '.' or '..')."""
    return (
        bool(value)
        and value not in (".", "..")
        and bool(_SAFE_ID_RE.match(value))
    )


def _version_sort_key(version: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in version.lstrip("v").split("."))


def _parse_slurm_mem_mb(mem_str: str) -> Optional[int]:
    """Converts a Slurm memory string (e.g. '8G', '4096M') into MiB."""
    cleaned = (mem_str or "").strip()
    if not cleaned:
        return None
    match = _MEM_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid Slurm memory specification: {mem_str!r}")
    amount = int(match.group(1))
    unit = match.group(2).upper()
    if unit == "K":
        return max(1, math.ceil(amount / 1024))
    if unit in ("", "M"):
        return amount
    if unit == "G":
        return amount * 1024
    if unit == "T":
        return amount * 1024 * 1024
    if unit == "P":
        return amount * 1024 * 1024 * 1024
    raise ValueError(f"Unsupported Slurm memory unit in {mem_str!r}")


def _format_slurm_errors(payload: Any) -> str:
    """Formats Slurm REST API `errors` list into a readable message."""
    if not isinstance(payload, dict):
        return ""
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors:
        return ""
    parts = []
    for err in errors:
        if isinstance(err, dict):
            msg = err.get("error") or err.get("description") or str(err)
            desc = err.get("description")
            if desc and desc != msg:
                parts.append(f"{msg}: {desc}")
            else:
                parts.append(str(msg))
        else:
            parts.append(str(err))
    return "; ".join(parts)


def _extract_states(raw_state: Any) -> List[str]:
    """Normalizes Slurm REST state representations (list, dict, or scalar)."""
    if isinstance(raw_state, dict):
        raw_state = raw_state.get("current")
    if isinstance(raw_state, list):
        return [str(s).strip().upper() for s in raw_state if str(s).strip()]
    if isinstance(raw_state, str) and raw_state.strip():
        return [raw_state.strip().upper()]
    return []


def _extract_exit_code(raw_exit: Any) -> Optional[str]:
    """Normalizes Slurm REST exit_code object into '<return_code>:<signal>'."""
    if raw_exit is None:
        return None
    if isinstance(raw_exit, (int, str)):
        return str(raw_exit)
    if not isinstance(raw_exit, dict):
        return None

    rc_obj = raw_exit.get("return_code")
    rc: Optional[int] = None
    if (
        isinstance(rc_obj, dict)
        and rc_obj.get("set", True)
        and "number" in rc_obj
    ):
        rc = int(rc_obj["number"])
    elif isinstance(rc_obj, int) and not isinstance(rc_obj, bool):
        rc = rc_obj

    sig: Optional[int] = None
    sig_obj = raw_exit.get("signal")
    if isinstance(sig_obj, dict):
        sig_id = sig_obj.get("id")
        if (
            isinstance(sig_id, dict)
            and sig_id.get("set", True)
            and "number" in sig_id
        ):
            sig = int(sig_id["number"])
        elif isinstance(sig_id, int) and not isinstance(sig_id, bool):
            sig = sig_id

    if rc is None and sig is None:
        return None
    return f"{rc if rc is not None else 0}:{sig if sig is not None else 0}"


def _format_slurm_time(seconds: int) -> str:
    """Converts seconds to Slurm HH:MM:SS time limit format."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _sanitize_single_line(value: Optional[str], field_name: str) -> str:
    """Rejects newline/null characters in values interpolated into shell scripts."""
    text = "" if value is None else str(value)
    if "\n" in text or "\r" in text or "\x00" in text:
        raise ValueError(f"{field_name} must not contain control characters.")
    return text


class SlurmClient:
    """Client for managing AlphaEvolve evaluator jobs via `slurmrestd` REST API."""

    def __init__(
        self,
        config: ControllerConfig,
        session: Optional[requests.Session] = None,
        timeout_seconds: float = 30.0,
    ):
        """Initializes the Slurm REST client.

        Args:
            config: Validated ControllerConfig with Slurm REST settings.
            session: Optional `requests.Session` (useful for tests/connection pooling).
            timeout_seconds: Per-request HTTP timeout in seconds.
        """
        self.config = config
        self._injected_session: Optional[requests.Session] = session
        self._session_lock = threading.Lock()
        self._thread_local = threading.local()
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._logs_dir_ensured: bool = False
        self.job_id_to_slurm_id: Dict[str, str] = {}
        self._slurm_api_version: Optional[str] = (
            config.slurm_rest_api_version or None
        )
        self._slurmdb_api_version: Optional[str] = (
            config.slurm_rest_api_version or None
        )

    def _require_rest_url(self) -> str:
        base_url = (self.config.slurm_rest_url or "").strip().rstrip("/")
        if not base_url:
            raise ValueError(
                "Slurm REST API URL is not configured. Set _SLURM_REST_URL "
                "(e.g. 'http://<cluster>-controller:6842')."
            )
        return base_url

    def _resolve_user_name(self) -> str:
        user = (self.config.slurm_user_name or "").strip()
        if user:
            return user
        try:
            return getpass.getuser()
        except Exception:
            return ""

    def _read_jwt_token(self) -> str:
        """Reads the active Slurm JWT token from `slurm_jwt_file` or `slurm_jwt`."""
        jwt_file = (self.config.slurm_jwt_file or "").strip()
        if jwt_file:
            raw = Path(jwt_file).read_text(encoding="utf-8").strip()
            if raw.startswith("SLURM_JWT="):
                raw = raw[len("SLURM_JWT=") :].strip()
            return raw
        token = (self.config.slurm_jwt or "").strip()
        if token.startswith("SLURM_JWT="):
            token = token[len("SLURM_JWT=") :].strip()
        return token

    def _build_headers(self, has_json_body: bool = False) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if has_json_body:
            headers["Content-Type"] = "application/json"
        user = self._resolve_user_name()
        if user:
            headers["X-SLURM-USER-NAME"] = user
        token = self._read_jwt_token()
        if token:
            headers["X-SLURM-USER-TOKEN"] = token
        return headers

    def _get_thread_session(self) -> requests.Session:
        """Returns a per-thread `requests.Session` (requests.Session is not thread-safe)."""
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._thread_local.session = sess
        return sess

    def _send_request(
        self,
        *,
        method: str,
        url: str,
        headers: Dict[str, str],
        json_body: Optional[Dict[str, Any]],
        params: Optional[Dict[str, Any]],
        timeout: Optional[float] = None,
    ) -> requests.Response:
        effective_timeout = self._timeout_seconds if timeout is None else timeout
        if self._injected_session is not None:
            with self._session_lock:
                return self._injected_session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_body,
                    params=params,
                    timeout=effective_timeout,
                    allow_redirects=False,
                )
        return self._get_thread_session().request(
            method=method,
            url=url,
            headers=headers,
            json=json_body,
            params=params,
            timeout=effective_timeout,
            allow_redirects=False,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> requests.Response:
        effective_timeout = self._timeout_seconds if timeout is None else timeout
        req_deadline = (
            time.monotonic() + effective_timeout if timeout is not None else None
        )
        base_url = self._require_rest_url()
        url = f"{base_url}{path}"
        headers = self._build_headers(has_json_body=json_body is not None)
        response = self._send_request(
            method=method,
            url=url,
            headers=headers,
            json_body=json_body,
            params=params,
            timeout=effective_timeout,
        )
        # Re-read rotated JWT from mounted token file once on 401 Unauthorized.
        if response.status_code == 401 and self.config.slurm_jwt_file:
            retry_timeout = effective_timeout
            if req_deadline is not None:
                retry_timeout = req_deadline - time.monotonic()
                if retry_timeout <= 0:
                    return response
            logger.info(
                "Received HTTP 401 from slurmrestd for %s %s; reloading JWT file and retrying once.",
                method,
                path,
            )
            retry_headers = self._build_headers(has_json_body=json_body is not None)
            response = self._send_request(
                method=method,
                url=url,
                headers=retry_headers,
                json_body=json_body,
                params=params,
                timeout=retry_timeout,
            )
        return response

    def _resolve_api_versions(
        self, *, timeout: Optional[float] = None
    ) -> Tuple[str, str]:
        """Returns cached or OpenAPI-discovered `(slurm_ver, slurmdb_ver)`."""
        with self._lock:
            if self._slurm_api_version and self._slurmdb_api_version:
                return self._slurm_api_version, self._slurmdb_api_version

        slurm_versions: Set[str] = set()
        slurmdb_versions: Set[str] = set()
        try:
            resp = self._request("GET", "/openapi/v3", timeout=timeout)
            if resp.status_code == 200:
                spec = resp.json()
                paths = spec.get("paths", {}) if isinstance(spec, dict) else {}
                for api_path in paths:
                    m_slurm = _SLURM_OPENAPI_PATH_RE.match(api_path)
                    if m_slurm:
                        slurm_versions.add(m_slurm.group(1))
                    m_db = _SLURMDB_OPENAPI_PATH_RE.match(api_path)
                    if m_db:
                        slurmdb_versions.add(m_db.group(1))
            else:
                logger.warning(
                    "Slurm OpenAPI discovery returned HTTP %s; falling back to %s.",
                    resp.status_code,
                    _DEFAULT_SLURM_REST_API_VERSION,
                )
        except Exception as e:
            logger.warning(
                "Slurm OpenAPI discovery failed (%s); falling back to %s.",
                e,
                _DEFAULT_SLURM_REST_API_VERSION,
            )

        discovered_slurm = (
            max(slurm_versions, key=_version_sort_key)
            if slurm_versions
            else _DEFAULT_SLURM_REST_API_VERSION
        )
        discovered_slurmdb = (
            max(slurmdb_versions, key=_version_sort_key)
            if slurmdb_versions
            else discovered_slurm
        )
        with self._lock:
            if slurm_versions:
                if not self._slurm_api_version:
                    self._slurm_api_version = discovered_slurm
                if not self._slurmdb_api_version:
                    self._slurmdb_api_version = discovered_slurmdb
            return (
                self._slurm_api_version or discovered_slurm,
                self._slurmdb_api_version or discovered_slurmdb,
            )

    def _resolve_template(self) -> Optional[Path]:
        """Finds packaged `eval-slurm.sh` template inside the container or repo."""
        current_dir = Path(os.path.abspath(__file__)).parent
        repo_root = current_dir.parent.parent
        candidates = [
            Path("/app/eval-slurm.sh"),
            repo_root / "infrastructure" / "slurm_configs" / "eval-slurm.sh",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _render_script(template: str, tokens: Dict[str, str]) -> str:
        """Substitutes `${_...}` tokens only on `#SBATCH` directive lines.

        Executable script lines receive runtime values strictly via Slurm's
        structured `job_spec["environment"]` to prevent shell injection.
        """
        rendered_lines = []
        for line in template.splitlines(keepends=True):
            if line.lstrip().startswith("#SBATCH"):
                rendered = _TOKEN_RE.sub(
                    lambda m: tokens.get(m.group(1), m.group(0)), line
                )
                if rendered.strip() == "#SBATCH --mem=":
                    continue
                rendered_lines.append(rendered)
            else:
                rendered_lines.append(line)
        return "".join(rendered_lines)

    def _build_tokens(
        self,
        job_id: str,
        candidate_program_id: str,
        client_evaluator_script: Optional[str],
        client_evaluator_method: str,
    ) -> Dict[str, str]:
        cfg = self.config
        candidate_dir = create_full_programs_path(
            f"{cfg.mount_path}/{cfg.user_experiment_name}",
            cfg.programs_dir,
            job_id,
        )
        return {
            "_JOB_ID": _sanitize_single_line(job_id, "job_id"),
            "_CANDIDATE_PROGRAM_ID": _sanitize_single_line(
                candidate_program_id, "candidate_program_id"
            ),
            "_CLIENT_EVALUATOR_SCRIPT": _sanitize_single_line(
                client_evaluator_script, "client_evaluator_script"
            ),
            "_CLIENT_EVALUATOR_METHOD": _sanitize_single_line(
                client_evaluator_method, "client_evaluator_method"
            ),
            "_CANDIDATE_DIR": _sanitize_single_line(candidate_dir, "candidate_dir"),
            "_PROJECT_ID": _sanitize_single_line(cfg.project_id, "project_id"),
            "_CLOUD_BUCKET_NAME": _sanitize_single_line(
                cfg.bucket_name, "bucket_name"
            ),
            "_USER_EXPERIMENT_NAME": _sanitize_single_line(
                cfg.user_experiment_name, "user_experiment_name"
            ),
            "_MOUNT_PATH": _sanitize_single_line(cfg.mount_path, "mount_path"),
            "_PROGRAMS_DIR": _sanitize_single_line(
                cfg.programs_dir, "programs_dir"
            ),
            "_EVALUATOR_IMAGE_URI": _sanitize_single_line(
                cfg.evaluator_image_uri, "evaluator_image_uri"
            ),
            "_EVALUATOR_SIF_PATH": _sanitize_single_line(
                cfg.evaluator_sif_path, "evaluator_sif_path"
            ),
            "_SLURM_PARTITION": _sanitize_single_line(
                cfg.slurm_partition, "slurm_partition"
            ),
            "_SLURM_NODES": str(cfg.slurm_nodes),
            "_SLURM_NTASKS_PER_NODE": str(cfg.slurm_ntasks_per_node),
            "_SLURM_CPUS_PER_TASK": str(cfg.slurm_cpus_per_task),
            "_SLURM_MEM": _sanitize_single_line(cfg.slurm_mem, "slurm_mem"),
            "_SLURM_GPUS": str(cfg.slurm_gpus),
            "_SLURM_TIME_LIMIT": _format_slurm_time(cfg.max_duration_seconds),
            "_SLURM_CONTAINER_RUNTIME": _sanitize_single_line(
                cfg.slurm_container_runtime, "slurm_container_runtime"
            ),
        }

    def _build_job_script(
        self,
        job_id: str,
        candidate_program_id: str,
        client_evaluator_script: Optional[str],
        client_evaluator_method: str,
        tokens: Optional[Dict[str, str]] = None,
    ) -> str:
        template_path = self._resolve_template()
        template = (
            template_path.read_text(encoding="utf-8")
            if template_path is not None
            else _DEFAULT_EVAL_SLURM_TEMPLATE
        )
        if tokens is None:
            tokens = self._build_tokens(
                job_id=job_id,
                candidate_program_id=candidate_program_id,
                client_evaluator_script=client_evaluator_script,
                client_evaluator_method=client_evaluator_method,
            )
        return self._render_script(template, tokens)

    def _ensure_logs_dir(self, logs_dir: str) -> None:
        """Pre-creates the experiment logs directory locally or on GCS once."""
        with self._lock:
            if self._logs_dir_ensured:
                return
        cfg = self.config
        created = False
        if os.path.isdir(cfg.mount_path):
            try:
                os.makedirs(logs_dir, exist_ok=True)
                created = True
            except OSError as e:
                logger.warning(
                    "Could not pre-create Slurm logs directory %s: %s",
                    logs_dir,
                    e,
                )
        else:
            logs_placeholder = f"{cfg.user_experiment_name}/logs/"
            try:
                write_file_to_gcs(
                    cfg.bucket_name,
                    logs_placeholder,
                    "",
                    raise_on_error=True,
                )
                created = True
            except Exception as e:
                logger.warning(
                    "Could not pre-create GCS Slurm logs directory gs://%s/%s: %s",
                    cfg.bucket_name,
                    logs_placeholder,
                    e,
                )
        if created:
            with self._lock:
                self._logs_dir_ensured = True

    def submit_job(
        self,
        job_id: str,
        candidate_program_id: str,
        client_evaluator_script: Optional[str],
        client_evaluator_method: str,
    ) -> str:
        """Submits an evaluator job via `POST /slurm/{ver}/job/submit`.

        Args:
            job_id: Unique AlphaEvolve job ID (used as Slurm job name).
            candidate_program_id: Candidate program identifier.
            client_evaluator_script: Evaluator script path or module name.
            client_evaluator_method: Evaluator callable name.

        Returns:
            The numeric Slurm job ID string assigned by `slurmctld`.
        """
        if not _is_safe_id(job_id):
            raise ValueError(
                f"Invalid Slurm job_id {job_id!r}: "
                "must match ^[a-zA-Z0-9._-]+$ (excluding '.' and '..')."
            )
        if not _is_safe_id(candidate_program_id):
            raise ValueError(
                f"Invalid candidate_program_id {candidate_program_id!r}: "
                "must match ^[a-zA-Z0-9._-]+$ (excluding '.' and '..')."
            )

        cfg = self.config
        tokens = self._build_tokens(
            job_id=job_id,
            candidate_program_id=candidate_program_id,
            client_evaluator_script=client_evaluator_script,
            client_evaluator_method=client_evaluator_method,
        )
        script = self._build_job_script(
            job_id=job_id,
            candidate_program_id=candidate_program_id,
            client_evaluator_script=client_evaluator_script,
            client_evaluator_method=client_evaluator_method,
            tokens=tokens,
        )
        logs_dir = f"{cfg.mount_path}/{cfg.user_experiment_name}/logs"
        self._ensure_logs_dir(logs_dir)
        time_limit_minutes = max(1, math.ceil(cfg.max_duration_seconds / 60))

        job_spec: Dict[str, Any] = {
            "name": job_id,
            "comment": job_id,
            "partition": cfg.slurm_partition,
            "minimum_nodes": cfg.slurm_nodes,
            "maximum_nodes": cfg.slurm_nodes,
            "tasks": cfg.slurm_nodes * cfg.slurm_ntasks_per_node,
            "tasks_per_node": cfg.slurm_ntasks_per_node,
            "cpus_per_task": cfg.slurm_cpus_per_task,
            "requeue": False,
            "time_limit": {"set": True, "number": time_limit_minutes},
            "standard_output": f"{logs_dir}/slurm_{job_id}_%j.out",
            "standard_error": f"{logs_dir}/slurm_{job_id}_%j.err",
            "current_working_directory": "/tmp",
            "environment": [
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                f"OUTPUT_DIR={tokens['_MOUNT_PATH']}",
                f"_PROJECT_ID={tokens['_PROJECT_ID']}",
                f"_JOB_ID={tokens['_JOB_ID']}",
                f"_CANDIDATE_PROGRAM_ID={tokens['_CANDIDATE_PROGRAM_ID']}",
                f"_CLIENT_EVALUATOR_SCRIPT={tokens['_CLIENT_EVALUATOR_SCRIPT']}",
                f"_CLIENT_EVALUATOR_METHOD={tokens['_CLIENT_EVALUATOR_METHOD']}",
                f"_PROGRAMS_DIR={tokens['_PROGRAMS_DIR']}",
                f"_MOUNT_PATH={tokens['_MOUNT_PATH']}",
                f"_CLOUD_BUCKET_NAME={tokens['_CLOUD_BUCKET_NAME']}",
                f"_USER_EXPERIMENT_NAME={tokens['_USER_EXPERIMENT_NAME']}",
                f"_CANDIDATE_DIR={tokens['_CANDIDATE_DIR']}",
                f"_EVALUATOR_IMAGE_URI={tokens['_EVALUATOR_IMAGE_URI']}",
                f"_EVALUATOR_SIF_PATH={tokens['_EVALUATOR_SIF_PATH']}",
                f"_SLURM_CONTAINER_RUNTIME={tokens['_SLURM_CONTAINER_RUNTIME']}",
                f"_SLURM_GPUS={tokens['_SLURM_GPUS']}",
            ],
        }
        mem_mb = _parse_slurm_mem_mb(cfg.slurm_mem)
        if mem_mb is not None:
            job_spec["memory_per_node"] = {"set": True, "number": mem_mb}
        if cfg.slurm_gpus > 0:
            job_spec["tres_per_node"] = f"gres:gpu:{cfg.slurm_gpus}"

        slurm_ver, _ = self._resolve_api_versions()
        resp = self._request(
            "POST",
            f"/slurm/{slurm_ver}/job/submit",
            json_body={"script": script, "job": job_spec},
        )
        payload = self._safe_json(resp)
        err_msg = _format_slurm_errors(payload)
        if resp.status_code >= 400 or err_msg:
            detail = err_msg or (resp.text or "").strip()
            raise RuntimeError(
                f"Slurm REST job submission failed for {job_id} "
                f"(HTTP {resp.status_code}): {detail}"
            )

        raw_id = None
        if isinstance(payload, dict):
            raw_id = payload.get("job_id")
            if raw_id is None and isinstance(payload.get("result"), dict):
                raw_id = payload["result"].get("job_id")
        if raw_id is None or str(raw_id).strip() == "":
            raise RuntimeError(
                f"Slurm REST job submission for {job_id} returned no job_id: {payload}"
            )

        slurm_job_id = str(raw_id).strip()
        with self._lock:
            self.job_id_to_slurm_id[job_id] = slurm_job_id
        logger.info(
            "Submitted Slurm job via REST API: job_id=%s slurm_job_id=%s",
            job_id,
            slurm_job_id,
        )
        return slurm_job_id

    def register_job(self, job_id: str, slurm_job_id: str) -> None:
        """Records a known `job_id` -> numeric `slurm_job_id` mapping."""
        if job_id and slurm_job_id:
            with self._lock:
                self.job_id_to_slurm_id[job_id] = str(slurm_job_id).strip()

    def _fetch_active_job_entries(self) -> List[Dict[str, Any]]:
        """Fetches active Slurm job dicts for the configured user."""
        slurm_ver, _ = self._resolve_api_versions()
        resp = self._request("GET", f"/slurm/{slurm_ver}/jobs")
        payload = self._safe_json(resp)
        err_msg = _format_slurm_errors(payload)
        if resp.status_code >= 400 or err_msg:
            detail = err_msg or (resp.text or "").strip()
            raise RuntimeError(
                "Slurm REST list_active_jobs failed "
                f"(HTTP {resp.status_code}): {detail}"
            )

        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            return []
        expected_user = self._resolve_user_name()
        active_entries: List[Dict[str, Any]] = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            job_user = job.get("user_name")
            if expected_user and job_user and job_user != expected_user:
                continue
            states = _extract_states(job.get("job_state"))
            if any(state in _ACTIVE_SLURM_STATES for state in states):
                active_entries.append(job)
        return active_entries

    def list_active_jobs(self) -> Set[str]:
        """Lists active Slurm job IDs via `GET /slurm/{ver}/jobs` (`squeue` equivalent)."""
        active_ids: Set[str] = set()
        for job in self._fetch_active_job_entries():
            sid = job.get("job_id")
            if sid is not None:
                active_ids.add(str(sid).strip())
        return active_ids

    def list_active_jobs_by_name(self) -> Dict[str, str]:
        """Lists active Slurm jobs keyed by Slurm job name (`job_id`)."""
        by_name: Dict[str, str] = {}
        for job in self._fetch_active_job_entries():
            name = str(job.get("name") or "").strip()
            sid = job.get("job_id")
            if name and sid is not None:
                by_name[name] = str(sid).strip()
        return by_name

    def get_job_status(
        self, job_name: str, slurm_job_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Queries job status via `slurmdb` (`sacct` equivalent), falling back to `slurm`."""
        job_id = (job_name or "").split("/")[-1]
        with self._lock:
            sid = slurm_job_id or self.job_id_to_slurm_id.get(job_id)
        if not sid and job_id.isdigit():
            sid = job_id
        if not sid:
            return {
                "state": "UNKNOWN",
                "is_spot_preemption": False,
                "exit_code": None,
                "description": f"No Slurm job ID known for {job_name}",
            }

        sid_str = str(sid).strip()
        if not _SLURM_JOB_ID_RE.match(sid_str):
            return {
                "state": "UNKNOWN",
                "is_spot_preemption": False,
                "exit_code": None,
                "description": f"Invalid Slurm job ID {sid!r} for {job_name}",
            }

        encoded_sid = quote(sid_str, safe="")
        try:
            slurm_ver, slurmdb_ver = self._resolve_api_versions()
            record = self._fetch_job_record(f"/slurmdb/{slurmdb_ver}/job/{encoded_sid}")
            if record is None:
                record = self._fetch_job_record(f"/slurm/{slurm_ver}/job/{encoded_sid}")
            if record is None:
                return {
                    "state": "UNKNOWN",
                    "is_spot_preemption": False,
                    "exit_code": None,
                    "description": f"Slurm job {sid} not found via REST API",
                }

            states = _extract_states(record.get("state")) or _extract_states(
                record.get("job_state")
            )
            state_str = ",".join(states) if states else "UNKNOWN"
            exit_code = _extract_exit_code(record.get("exit_code"))
            reason = ""
            if isinstance(record.get("state"), dict):
                reason = str(record["state"].get("reason") or "").strip()
            if not reason:
                reason = str(record.get("state_reason") or "").strip()

            is_preempted = any(s in _PREEMPTION_SLURM_STATES for s in states)
            desc_parts = [f"state={state_str}"]
            if exit_code is not None:
                desc_parts.append(f"exit_code={exit_code}")
            if reason and reason.lower() != "none":
                desc_parts.append(f"reason={reason}")
            if "TIMEOUT" in states:
                desc_parts.append("Slurm job exceeded wall-clock time limit")

            return {
                "state": state_str,
                "is_spot_preemption": is_preempted,
                "exit_code": exit_code,
                "description": "; ".join(desc_parts),
            }
        except Exception as e:
            logger.warning(
                "Could not fetch Slurm job status for %s (slurm_job_id=%s): %s",
                job_name,
                sid,
                e,
            )
            return {
                "state": "UNKNOWN",
                "is_spot_preemption": False,
                "exit_code": None,
                "description": str(e),
            }

    def _fetch_job_record(self, path: str) -> Optional[Dict[str, Any]]:
        try:
            resp = self._request("GET", path)
        except Exception as e:
            logger.debug("Slurm REST lookup %s failed: %s", path, e)
            return None
        if resp.status_code >= 400:
            logger.debug("Slurm REST lookup %s returned HTTP %s", path, resp.status_code)
            return None
        payload = self._safe_json(resp)
        if not isinstance(payload, dict):
            return None
        jobs = payload.get("jobs")
        if isinstance(jobs, list):
            for entry in reversed(jobs):
                if isinstance(entry, dict):
                    return entry
        return None

    def cancel_jobs(
        self,
        slurm_job_ids: List[str],
        *,
        max_workers: int = 8,
        total_timeout_seconds: Optional[float] = 20.0,
    ) -> None:
        """Best-effort `DELETE /slurm/{ver}/job/{id}` with bounded concurrency and deadline."""
        if not slurm_job_ids:
            return
        valid_ids: List[str] = []
        for raw_sid in slurm_job_ids:
            sid = str(raw_sid).strip()
            if not sid:
                continue
            if not _SLURM_JOB_ID_RE.match(sid):
                logger.warning("Skipping invalid Slurm job ID during cancel: %r", sid)
                continue
            valid_ids.append(sid)
        if not valid_ids:
            return

        deadline = (
            time.monotonic() + total_timeout_seconds
            if total_timeout_seconds is not None
            else None
        )

        def _remaining_timeout() -> Optional[float]:
            if deadline is None:
                return None
            return min(self._timeout_seconds, max(0.0, deadline - time.monotonic()))

        api_timeout = _remaining_timeout()
        if api_timeout is not None and api_timeout <= 0:
            logger.warning(
                "Timed out before resolving Slurm API version for cancel_jobs "
                "(%d job(s) skipped).",
                len(valid_ids),
            )
            return
        try:
            slurm_ver, _ = self._resolve_api_versions(timeout=api_timeout)
        except Exception as e:
            logger.warning("Could not resolve Slurm API version for cancel_jobs: %s", e)
            return

        def _cancel_one(sid: str) -> bool:
            req_timeout = _remaining_timeout()
            if req_timeout is not None and req_timeout <= 0:
                return False
            encoded_sid = quote(sid, safe="")
            try:
                resp = self._request(
                    "DELETE",
                    f"/slurm/{slurm_ver}/job/{encoded_sid}",
                    timeout=req_timeout,
                )
                payload = self._safe_json(resp)
                err_msg = _format_slurm_errors(payload)
                if resp.status_code == 404 or any(
                    msg in err_msg.lower() for msg in _BENIGN_CANCEL_MESSAGES
                ):
                    logger.debug("Slurm job %s already finished during cancel.", sid)
                elif resp.status_code >= 400 or err_msg:
                    logger.warning(
                        "Failed to cancel Slurm job %s (HTTP %s): %s",
                        sid,
                        resp.status_code,
                        err_msg or (resp.text or "").strip(),
                    )
                else:
                    logger.info("Cancelled Slurm job %s via REST API.", sid)
            except Exception as e:
                logger.warning("Error cancelling Slurm job %s via REST API: %s", sid, e)
            return True

        worker_count = max(1, min(max_workers, len(valid_ids)))
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=worker_count)
        try:
            futures = {executor.submit(_cancel_one, sid): sid for sid in valid_ids}
            wait_timeout = (
                max(0.0, deadline - time.monotonic())
                if deadline is not None
                else None
            )
            done, not_done = concurrent.futures.wait(futures, timeout=wait_timeout)
            timed_out_ids: List[str] = []
            for fut in done:
                try:
                    if not fut.result():
                        timed_out_ids.append(futures[fut])
                except Exception as e:
                    logger.warning(
                        "Error cancelling Slurm job %s via REST API: %s",
                        futures[fut],
                        e,
                    )
            for fut in not_done:
                fut.cancel()
                timed_out_ids.append(futures[fut])
            if timed_out_ids:
                logger.warning(
                    "Timed out after %.1fs cancelling %d Slurm job(s): %s",
                    total_timeout_seconds or 0.0,
                    len(timed_out_ids),
                    ", ".join(timed_out_ids),
                )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def forget_job(self, job_id: str) -> None:
        """Removes a completed AlphaEvolve job_id from the in-memory lookup map."""
        with self._lock:
            self.job_id_to_slurm_id.pop(job_id, None)

    def delete_job(self, job_name: str) -> None:
        """No-op for JobClient parity; Slurm jobs exit natively."""
        del job_name
        return None

    delete_batch_job = delete_job

    @staticmethod
    def _safe_json(response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return None
