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

"""Configuration data class and validation for AlphaEvolve Controller."""

from dataclasses import dataclass
import logging
import os
import re
from typing import Any, Dict, Optional, Set
from urllib.parse import urlparse

from .utils import create_full_programs_path

logger = logging.getLogger(__name__)


_SUPPORTED_EVALUATION_MODES: Set[str] = {"batch", "slurm"}
_SUPPORTED_PROVISIONING_MODELS: Set[str] = {"STANDARD", "SPOT", "FLEX_START"}
_SUPPORTED_SLURM_RUNTIMES: Set[str] = {"auto", "apptainer", "docker", "local"}
_SUPPORTED_FLEX_START_PREFIXES = (
    "g2-",
    "g4-",
    "a2-",
    "a3-",
    "a4-",
    "a4x-",
    "n1-",
    "h4d-",
)
_SUPPORTED_N1_ACCELERATORS: Set[str] = {
    "nvidia-tesla-t4",
    "nvidia-tesla-p4",
    "nvidia-tesla-v100",
    "nvidia-tesla-p100",
}
_SLURM_MEM_RE = re.compile(r"\A\d+[KMGTPkmgpt]?\Z")
_SLURM_NAME_RE = re.compile(r"\A[a-zA-Z0-9._-]+\Z")
_SLURM_API_VERSION_RE = re.compile(r"\Av\d+\.\d+\.\d+\Z")

_INVALID_PLACEHOLDERS = {
    "project_id": {
        "gcp-project-id",
        "## SET GCP PROJECT ID HERE ##",
        "your-gcp-project-id",
    },
    "bucket_name": {
        "my-bucket-name",
        "alpha-evolve-existing-bucket",
        "## SET GCS BUCKET NAME HERE ##",
    },
    "user_experiment_name": {"my-experiment-name"},
    "pubsub_subscription": {"my-pubsub-subscription"},
}


def _get_positive_int(value: Any, field_name: str) -> int:
    try:
        int_val = int(value)
    except (ValueError, TypeError) as e:
        raise ValueError(
            f"{field_name} must be a valid integer, got {value!r}"
        ) from e
    if int_val <= 0:
        raise ValueError(
            f"{field_name} must be strictly positive, got {int_val}"
        )
    return int_val


def _get_non_negative_int(value: Any, field_name: str) -> int:
    try:
        int_val = int(value)
    except (ValueError, TypeError) as e:
        raise ValueError(
            f"{field_name} must be a valid integer, got {value!r}"
        ) from e
    if int_val < 0:
        raise ValueError(f"{field_name} must be non-negative, got {int_val}")
    return int_val


def _get_bool(value: Any, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


def _is_safe_path_segment(value: str) -> bool:
    """Returns True when value is a safe single path/identifier segment."""
    return (
        bool(value)
        and value not in (".", "..")
        and bool(_SLURM_NAME_RE.match(value))
    )


@dataclass
class BaseExperimentConfig:
    """Base configuration shared by all AlphaEvolve execution (Controller & Evaluator)."""

    # --- Mandatory Common Fields ---
    project_id: str
    bucket_name: str
    user_experiment_name: str

    # --- Optional Common Fields ---
    mount_path: str = "/mnt/disks/share"
    programs_dir: str = "program_candidates"

    def __post_init__(self):
        """Validates that common mandatory fields are present and not default placeholders."""
        self._validate_mandatory_fields()

    def _validate_mandatory_fields(self):
        """Validates that common mandatory fields are present and not default placeholders."""
        if (
            not self.project_id
            or self.project_id.strip() in _INVALID_PLACEHOLDERS["project_id"]
        ):
            raise ValueError("Project ID not found in environment (_PROJECT_ID).")

        if (
            not self.bucket_name
            or self.bucket_name.strip() in _INVALID_PLACEHOLDERS["bucket_name"]
        ):
            raise ValueError(
                "Bucket name not found in environment (_CLOUD_BUCKET_NAME)."
            )

        if (
            not self.user_experiment_name
            or self.user_experiment_name.strip()
            in _INVALID_PLACEHOLDERS["user_experiment_name"]
        ):
            raise ValueError(
                "User experiment name not found in environment (_USER_EXPERIMENT_NAME)."
            )
        self.user_experiment_name = self.user_experiment_name.strip()
        if (
            self.user_experiment_name.startswith("/")
            or self.user_experiment_name.endswith("/")
            or "\\" in self.user_experiment_name
            or any(
                seg.strip() in ("", ".", "..")
                for seg in self.user_experiment_name.split("/")
            )
        ):
            raise ValueError(
                f"Invalid _USER_EXPERIMENT_NAME '{self.user_experiment_name}'. "
                "Must be a relative path without leading/trailing slashes, backslashes, or '.'/'..' segments."
            )

        self.programs_dir = (self.programs_dir or "").strip()
        if not _is_safe_path_segment(self.programs_dir):
            raise ValueError(
                f"Invalid _PROGRAMS_DIR '{self.programs_dir}'. "
                "Must be a single path segment matching ^[a-zA-Z0-9._-]+$ (excluding '.' and '..')."
            )

    @classmethod
    def _base_kwargs_from_env(cls, e: Dict[str, str]) -> Dict[str, Any]:
        """Extracts common base fields from environment dictionary."""
        kwargs: Dict[str, Any] = {
            "project_id": e.get("_PROJECT_ID", ""),
            "bucket_name": e.get("_CLOUD_BUCKET_NAME", ""),
            "user_experiment_name": e.get("_USER_EXPERIMENT_NAME", ""),
        }
        if e.get("_MOUNT_PATH"):
            kwargs["mount_path"] = e["_MOUNT_PATH"]
        if e.get("_PROGRAMS_DIR"):
            kwargs["programs_dir"] = e["_PROGRAMS_DIR"]
        return kwargs

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "BaseExperimentConfig":
        """Builds a BaseExperimentConfig by reading and parsing environment variables."""
        e = os.environ if env is None else env
        return cls(**cls._base_kwargs_from_env(e))


@dataclass
class ControllerConfig(BaseExperimentConfig):
    """Strongly-typed, validated configuration for AlphaEvolve Controller."""

    # --- Controller Specific Mandatory Fields ---
    pubsub_subscription: str = ""
    pubsub_topic: str = ""

    # --- Discovery Engine API Fields ---
    location: str = "global"
    collection: str = "default_collection"
    engine: str = "alpha-evolve-infra-experiment-engine"
    assistant: str = "default_assistant"
    base_url: str = "discoveryengine.googleapis.com"

    # --- Execution & Cloud Batch / Slurm Fields ---
    evaluation_mode: str = "batch"
    evaluation_provisioning_model: str = "STANDARD"
    evaluation_machine_type: str = "n2-standard-4"
    accelerator_count: int = 1
    accelerator_type: str = "nvidia-tesla-t4"
    region: str = "us-central1"
    zone: str = "us-central1-a"
    evaluator_image_uri: str = ""
    evaluator_sif_path: str = ""

    # --- Slurm Specific Fields ---
    slurm_partition: str = "evalcpu"
    slurm_nodes: int = 1
    slurm_ntasks_per_node: int = 1
    slurm_cpus_per_task: int = 2
    slurm_mem: str = "8G"
    slurm_gpus: int = 0
    slurm_rest_url: str = ""
    slurm_allow_insecure_http: bool = False
    slurm_rest_api_version: str = ""
    slurm_jwt: str = ""
    slurm_jwt_file: str = ""
    slurm_user_name: str = ""
    slurm_container_runtime: str = "auto"
    max_duration_seconds: int = 3600

    # --- Worker Tuning Fields ---
    max_programs_generated: int = 100
    max_programs_evaluated: int = 20
    concurrency: int = 4
    num_samplers: int = 4
    poll_interval: int = 4
    delete_succeeded_jobs: bool = True
    model: str = "GEMINI_V3P8_FLASH"
    deployment_name: str = "alpha-evolve"

    # --- Experiment Duration Settings (in Hours, valid range: 1 to 24) ---
    max_duration: int = 6
    idle_timeout: int = 5

    def __post_init__(self):
        """Validates all mandatory fields, allowed values, and constraints."""
        super().__post_init__()
        self._validate_controller_mandatory_fields()
        self._validate_evaluation_mode()
        if self.evaluation_mode == "batch":
            self._validate_provisioning_and_machine()
            self._validate_accelerators()
        else:
            self._validate_slurm_fields()
        self._validate_numeric_fields()

    def _validate_controller_mandatory_fields(self):
        """Validates controller-specific mandatory fields."""
        if (
            not self.pubsub_subscription
            or self.pubsub_subscription.strip()
            in _INVALID_PLACEHOLDERS["pubsub_subscription"]
        ):
            raise ValueError(
                "Pub/Sub subscription not found in environment (_PUBSUB_SUBSCRIPTION)."
            )

    def _validate_evaluation_mode(self):
        """Ensures evaluation mode is supported ('batch' or 'slurm')."""
        mode = (self.evaluation_mode or "").strip().lower()
        if mode not in _SUPPORTED_EVALUATION_MODES:
            raise ValueError(
                f"Invalid evaluation mode: {self.evaluation_mode}. "
                f"Must be one of: {', '.join(sorted(_SUPPORTED_EVALUATION_MODES))}."
            )
        self.evaluation_mode = mode

    def _validate_provisioning_and_machine(self):
        """Validates Cloud Batch provisioning model and machine type compatibility."""
        prov_model = self.evaluation_provisioning_model.upper()
        if prov_model not in _SUPPORTED_PROVISIONING_MODELS:
            raise ValueError(
                f"Invalid _EVALUATION_PROVISIONING_MODEL '{self.evaluation_provisioning_model}'. "
                f"Valid values are: {', '.join(sorted(_SUPPORTED_PROVISIONING_MODELS))}."
            )
        self.evaluation_provisioning_model = prov_model

        if prov_model == "FLEX_START":
            if not self.evaluation_machine_type or not any(
                self.evaluation_machine_type.startswith(p)
                for p in _SUPPORTED_FLEX_START_PREFIXES
            ):
                raise ValueError(
                    f"Invalid _EVALUATION_MACHINE_TYPE '{self.evaluation_machine_type}' for DWS FLEX_START. "
                    f"FLEX_START on Cloud Batch requires GPU accelerator or H4D VM instances. "
                    f"Supported families include: G2, G4, A2, A3, A4, A4x, N1, and H4D."
                )

    def _validate_accelerators(self):
        """Validates GPU accelerator count and type for N1 machines."""
        self.accelerator_count = _get_positive_int(
            self.accelerator_count, "accelerator_count"
        )
        if self.evaluation_machine_type and self.evaluation_machine_type.startswith(
            "n1-"
        ):
            if self.accelerator_type not in _SUPPORTED_N1_ACCELERATORS:
                raise ValueError(
                    f"Invalid _ACCELERATOR_TYPE '{self.accelerator_type}' for N1 machine type. "
                    f"Supported types are: {', '.join(sorted(_SUPPORTED_N1_ACCELERATORS))}."
                )

    def _validate_slurm_fields(self):
        """Validates Slurm scheduler and REST API configuration fields."""
        if not _is_safe_path_segment(self.user_experiment_name):
            raise ValueError(
                f"Invalid _USER_EXPERIMENT_NAME '{self.user_experiment_name}'. "
                "In Slurm mode, must be a single path segment matching ^[a-zA-Z0-9._-]+$ (excluding '.' and '..')."
            )

        self.deployment_name = (self.deployment_name or "").strip()
        if not _is_safe_path_segment(self.deployment_name):
            raise ValueError(
                f"Invalid _DEPLOYMENT_NAME '{self.deployment_name}'. "
                "Must be a single identifier matching ^[a-zA-Z0-9._-]+$ (excluding '.' and '..')."
            )

        self.pubsub_topic = (self.pubsub_topic or "").strip()
        if not _is_safe_path_segment(self.pubsub_topic):
            raise ValueError(
                "Pub/Sub topic not found or invalid in Slurm mode (_PUBSUB_TOPIC). "
                "Must be a non-empty topic ID matching ^[a-zA-Z0-9._-]+$."
            )

        self.slurm_partition = (self.slurm_partition or "").strip()
        if not _is_safe_path_segment(self.slurm_partition):
            raise ValueError(
                f"Invalid _SLURM_PARTITION '{self.slurm_partition}'. "
                "Must match ^[a-zA-Z0-9._-]+$ (excluding '.' and '..')."
            )

        self.slurm_nodes = _get_positive_int(self.slurm_nodes, "slurm_nodes")
        self.slurm_ntasks_per_node = _get_positive_int(
            self.slurm_ntasks_per_node, "slurm_ntasks_per_node"
        )
        self.slurm_cpus_per_task = _get_positive_int(
            self.slurm_cpus_per_task, "slurm_cpus_per_task"
        )
        self.slurm_gpus = _get_non_negative_int(self.slurm_gpus, "slurm_gpus")

        mem = (self.slurm_mem or "").strip()
        if mem and not _SLURM_MEM_RE.match(mem):
            raise ValueError(
                f"Invalid _SLURM_MEM '{self.slurm_mem}'. "
                "Expected integer with optional unit suffix (K, M, G, T, P), e.g. '8G'."
            )
        self.slurm_mem = mem.upper() if mem else ""

        runtime = (self.slurm_container_runtime or "auto").strip().lower()
        if runtime not in _SUPPORTED_SLURM_RUNTIMES:
            raise ValueError(
                f"Invalid _SLURM_CONTAINER_RUNTIME '{self.slurm_container_runtime}'. "
                f"Must be one of: {', '.join(sorted(_SUPPORTED_SLURM_RUNTIMES))}."
            )
        self.slurm_container_runtime = runtime

        self.evaluator_image_uri = (self.evaluator_image_uri or "").strip()
        self.evaluator_sif_path = (self.evaluator_sif_path or "").strip()
        if runtime == "docker":
            if not self.evaluator_image_uri:
                raise ValueError(
                    "Missing _EVALUATOR_IMAGE_URI: required when "
                    "_SLURM_CONTAINER_RUNTIME is 'docker'."
                )
            if self.slurm_nodes * self.slurm_ntasks_per_node > 1:
                raise ValueError(
                    "Multi-task/multi-node Slurm allocations "
                    "(slurm_nodes * slurm_ntasks_per_node > 1) are not supported "
                    "with _SLURM_CONTAINER_RUNTIME='docker'; use 'apptainer' instead."
                )
        elif runtime in ("auto", "apptainer") and not (
            self.evaluator_image_uri or self.evaluator_sif_path
        ):
            raise ValueError(
                "Missing evaluator container image: set _EVALUATOR_IMAGE_URI or "
                f"_EVALUATOR_SIF_PATH when _SLURM_CONTAINER_RUNTIME is '{runtime}'."
            )

        rest_url = (self.slurm_rest_url or "").strip().rstrip("/")
        if not rest_url:
            raise ValueError(
                "Slurm REST API URL not found in environment (_SLURM_REST_URL)."
            )
        parsed = urlparse(rest_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"Invalid _SLURM_REST_URL '{self.slurm_rest_url}'. "
                "Must be an http:// or https:// URL including host."
            )
        self.slurm_allow_insecure_http = _get_bool(
            self.slurm_allow_insecure_http, default=False
        )
        if parsed.scheme == "http" and (parsed.hostname or "").lower() not in (
            "localhost",
            "127.0.0.1",
            "::1",
        ):
            if not self.slurm_allow_insecure_http:
                raise ValueError(
                    f"Insecure non-loopback _SLURM_REST_URL '{rest_url}' uses plaintext http://. "
                    "Use https:// with TLS termination, or explicitly opt in by setting "
                    "_SLURM_ALLOW_INSECURE_HTTP=true for private VPC-only slurmrestd."
                )
            logger.warning(
                "_SLURM_REST_URL '%s' uses plaintext http:// on a non-loopback host "
                "(_SLURM_ALLOW_INSECURE_HTTP=true); configure https:// when TLS termination is enabled.",
                rest_url,
            )
        self.slurm_rest_url = rest_url

        api_ver = (self.slurm_rest_api_version or "").strip()
        if api_ver and not _SLURM_API_VERSION_RE.match(api_ver):
            raise ValueError(
                f"Invalid _SLURM_REST_API_VERSION '{self.slurm_rest_api_version}'. "
                "Expected format like 'v0.0.42'."
            )
        self.slurm_rest_api_version = api_ver

    def _validate_numeric_fields(self):
        """Validates worker tuning positive integer fields and duration settings."""
        self.max_programs_generated = _get_positive_int(
            self.max_programs_generated, "max_programs_generated"
        )
        self.max_programs_evaluated = _get_positive_int(
            self.max_programs_evaluated, "max_programs_evaluated"
        )
        self.concurrency = _get_positive_int(self.concurrency, "concurrency")
        self.num_samplers = _get_positive_int(self.num_samplers, "num_samplers")
        self.poll_interval = _get_positive_int(self.poll_interval, "poll_interval")
        self.max_duration = _get_positive_int(self.max_duration, "max_duration")
        self.idle_timeout = _get_positive_int(self.idle_timeout, "idle_timeout")
        self.max_duration_seconds = _get_positive_int(
            self.max_duration_seconds, "max_duration_seconds"
        )

        if self.max_duration < 1 or self.max_duration > 24:
            raise ValueError(
                f"max_duration must be between 1 and 24 hours inclusive, got {self.max_duration}."
            )

        if self.idle_timeout < 1 or self.idle_timeout > 24:
            raise ValueError(
                f"idle_timeout must be between 1 and 24 hours inclusive, got {self.idle_timeout}."
            )

        if self.idle_timeout > self.max_duration:
            raise ValueError(
                f"idle_timeout ({self.idle_timeout}) must be less than or equal to max_duration ({self.max_duration})."
            )

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "ControllerConfig":
        """Builds a ControllerConfig by reading and parsing environment variables."""
        e = os.environ if env is None else env

        kwargs = cls._base_kwargs_from_env(e)
        kwargs["pubsub_subscription"] = e.get("_PUBSUB_SUBSCRIPTION", "")

        env_mappings = {
            "_PUBSUB_TOPIC": "pubsub_topic",
            "_LOCATION": "location",
            "_COLLECTION": "collection",
            "_ENGINE": "engine",
            "_ASSISTANT": "assistant",
            "_BASE_URL": "base_url",
            "_EVALUATION_MODE": "evaluation_mode",
            "_EVALUATION_PROVISIONING_MODEL": "evaluation_provisioning_model",
            "_EVALUATION_MACHINE_TYPE": "evaluation_machine_type",
            "_ACCELERATOR_COUNT": "accelerator_count",
            "_ACCELERATOR_TYPE": "accelerator_type",
            "_REGION": "region",
            "_ZONE": "zone",
            "_EVALUATOR_IMAGE_URI": "evaluator_image_uri",
            "_EVALUATOR_SIF_PATH": "evaluator_sif_path",
            "_SLURM_PARTITION": "slurm_partition",
            "_SLURM_NODES": "slurm_nodes",
            "_SLURM_NTASKS_PER_NODE": "slurm_ntasks_per_node",
            "_SLURM_CPUS_PER_TASK": "slurm_cpus_per_task",
            "_SLURM_MEM": "slurm_mem",
            "_SLURM_GPUS": "slurm_gpus",
            "_SLURM_REST_URL": "slurm_rest_url",
            "_SLURM_REST_API_VERSION": "slurm_rest_api_version",
            "_SLURM_JWT": "slurm_jwt",
            "_SLURM_JWT_FILE": "slurm_jwt_file",
            "_SLURM_USER_NAME": "slurm_user_name",
            "_SLURM_CONTAINER_RUNTIME": "slurm_container_runtime",
            "_MAX_DURATION_SECONDS": "max_duration_seconds",
            "_MAX_PROGRAMS_GENERATED": "max_programs_generated",
            "_MAX_PROGRAMS_EVALUATED": "max_programs_evaluated",
            "_CONCURRENCY": "concurrency",
            "_NUM_SAMPLERS": "num_samplers",
            "_POLL_INTERVAL": "poll_interval",
            "_MAX_DURATION": "max_duration",
            "_IDLE_TIMEOUT": "idle_timeout",
            "_MODEL": "model",
            "_DEPLOYMENT_NAME": "deployment_name",
        }

        for env_var, field_name in env_mappings.items():
            val = e.get(env_var)
            if val is not None and val != "":
                kwargs[field_name] = val

        # Fall back to standard Slurm environment variables when _SLURM_* wrappers are unset.
        if "slurm_jwt" not in kwargs and e.get("SLURM_JWT"):
            kwargs["slurm_jwt"] = e["SLURM_JWT"]
        if "slurm_user_name" not in kwargs:
            user = e.get("SLURM_JOB_USER") or e.get("USER")
            if user:
                kwargs["slurm_user_name"] = user

        del_jobs = e.get("_DELETE_SUCCEEDED_JOBS")
        if del_jobs is not None and del_jobs != "":
            kwargs["delete_succeeded_jobs"] = _get_bool(del_jobs)

        allow_http = e.get("_SLURM_ALLOW_INSECURE_HTTP")
        if allow_http is not None and allow_http != "":
            kwargs["slurm_allow_insecure_http"] = _get_bool(
                allow_http, default=False
            )

        return cls(**kwargs)


@dataclass
class EvaluatorConfig(BaseExperimentConfig):
    """Strongly-typed, validated configuration for AlphaEvolve Evaluator worker."""

    job_id: str = "0"
    candidate_program_id: str = ""
    candidate_dir: str = ""

    client_evaluator_script: str = ""
    client_evaluator_method: str = ""

    def __post_init__(self):
        """Resolves candidate directory and validates mandatory fields."""
        super().__post_init__()
        if not self.candidate_dir:
            base_dir = os.path.join(self.mount_path, self.user_experiment_name)
            self.candidate_dir = create_full_programs_path(
                base_dir, self.programs_dir, self.job_id
            )

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "EvaluatorConfig":
        """Builds an EvaluatorConfig by reading and parsing environment variables."""
        e = os.environ if env is None else env

        kwargs = cls._base_kwargs_from_env(e)

        env_mappings = {
            "_JOB_ID": "job_id",
            "_CANDIDATE_PROGRAM_ID": "candidate_program_id",
            "_CANDIDATE_DIR": "candidate_dir",
            "_CLIENT_EVALUATOR_SCRIPT": "client_evaluator_script",
            "_CLIENT_EVALUATOR_METHOD": "client_evaluator_method",
        }

        for env_var, field_name in env_mappings.items():
            val = e.get(env_var)
            if val is not None and val != "":
                kwargs[field_name] = val

        return cls(**kwargs)
