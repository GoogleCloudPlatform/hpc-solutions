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

"""Batch MCP server configuration and shared validators."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import dataclasses
import math
import os
import re
import secrets
import types
from typing import Any

CONFIRMATION_KEY_MIN_LENGTH = 16
PRICES_AS_OF = "2026-10"
GPU_OUTSIDE_US_CENTRAL1_MULTIPLIER = 1.25
# Conservative per-region multipliers relative to us-central1 GPU list prices
# for regions whose Compute Engine GPU rates exceed 1.25x us-central1.
GPU_REGION_MULTIPLIERS: Mapping[str, float] = types.MappingProxyType({
    "us-central1": 1.0,
    "asia-northeast1": 1.3,
    "asia-northeast3": 1.3,
    "europe-west6": 1.4,
    "me-central2": 1.65,
})
GPU_MIN_BOOT_DISK_GB = 100
GPU_MAX_BOOT_DISK_GB = 2000
GPU_VM_IMAGES = frozenset({"cos", "batch-debian"})


@dataclasses.dataclass(frozen=True)
class GpuShape:
  """Hardware profile for a supported accelerator-optimized machine type.

  Attributes:
    accelerator_type: Compute Engine / Cloud Batch accelerator type name (for
      example `"nvidia-l4"` or `"nvidia-tesla-a100"`).
    accelerator_count: Fixed number of GPUs attached to this machine type.
    display_name: Short printable-ASCII GPU label for summaries and approval
      cards (for example `"NVIDIA L4"` or `"NVIDIA A100 40GB"`).
    cpu_milli: Cloud Batch task `computeResource.cpuMilli` allocation.
    memory_mib: Cloud Batch task `computeResource.memoryMib` allocation.
    shm_size_gb: Docker `--shm-size` allocation in GB for `/dev/shm`.
  """

  accelerator_type: str
  accelerator_count: int
  display_name: str
  cpu_milli: int
  memory_mib: int
  shm_size_gb: int


# Supported accelerator-optimized GPU shapes where the GPU is bundled with the
# machine type: L4 (g2-standard-*) and A100 40GB (a2-highgpu-*).
GPU_SHAPES: Mapping[str, GpuShape] = types.MappingProxyType({
    "g2-standard-4": GpuShape("nvidia-l4", 1, "NVIDIA L4", 3500, 12288, 8),
    "g2-standard-8": GpuShape("nvidia-l4", 1, "NVIDIA L4", 7500, 24576, 16),
    "g2-standard-12": GpuShape("nvidia-l4", 1, "NVIDIA L4", 11500, 36864, 16),
    "g2-standard-16": GpuShape("nvidia-l4", 1, "NVIDIA L4", 15500, 49152, 16),
    "g2-standard-24": GpuShape("nvidia-l4", 2, "NVIDIA L4", 23500, 73728, 16),
    "g2-standard-32": GpuShape("nvidia-l4", 1, "NVIDIA L4", 31500, 98304, 16),
    "g2-standard-48": GpuShape("nvidia-l4", 4, "NVIDIA L4", 47500, 147456, 16),
    "g2-standard-96": GpuShape("nvidia-l4", 8, "NVIDIA L4", 95500, 294912, 16),
    "a2-highgpu-1g": GpuShape(
        "nvidia-tesla-a100", 1, "NVIDIA A100 40GB", 11500, 77824, 16
    ),
    "a2-highgpu-2g": GpuShape(
        "nvidia-tesla-a100", 2, "NVIDIA A100 40GB", 23500, 155648, 16
    ),
    "a2-highgpu-4g": GpuShape(
        "nvidia-tesla-a100", 4, "NVIDIA A100 40GB", 47500, 311296, 16
    ),
    "a2-highgpu-8g": GpuShape(
        "nvidia-tesla-a100", 8, "NVIDIA A100 40GB", 95500, 622592, 16
    ),
})

# Compute Engine us-central1 on-demand (STANDARD) GPU VM list prices (machine +
# attached GPUs, USD/VM-hour, as of 2026-10). Spot GPUs are not supported.
# Reference: https://cloud.google.com/compute/gpus-pricing
US_CENTRAL1_GPU_PRICES: Mapping[str, float] = types.MappingProxyType({
    "g2-standard-4": 0.707,
    "g2-standard-8": 0.854,
    "g2-standard-12": 1.001,
    "g2-standard-16": 1.147,
    "g2-standard-24": 2.001,
    "g2-standard-32": 1.735,
    "g2-standard-48": 4.002,
    "g2-standard-96": 8.003,
    "a2-highgpu-1g": 3.673,
    "a2-highgpu-2g": 7.347,
    "a2-highgpu-4g": 14.694,
    "a2-highgpu-8g": 29.387,
})

# Compute Engine us-central1 list prices (USD/VM-hour, as of 2026-10):
# (spot, standard).
# Reference: https://cloud.google.com/compute/vm-instance-pricing
US_CENTRAL1_PRICES: dict[str, tuple[float, float]] = {
    "e2-standard-2": (0.040, 0.067),
    "e2-standard-4": (0.080, 0.134),
    "e2-standard-8": (0.161, 0.268),
    "e2-standard-16": (0.322, 0.536),
    "n2d-standard-2": (0.039, 0.085),
    "n2d-standard-4": (0.078, 0.169),
    "n2d-standard-8": (0.155, 0.338),
    "n2d-standard-16": (0.311, 0.676),
    "n2d-standard-32": (0.621, 1.352),
    "n2d-standard-48": (0.932, 2.028),
    "n2d-standard-64": (1.242, 2.704),
    "n2-standard-2": (0.058, 0.097),
    "n2-standard-4": (0.117, 0.194),
    "n2-standard-8": (0.233, 0.389),
    "n2-standard-16": (0.466, 0.777),
    "c2d-standard-8": (0.176, 0.363),
    "c2d-standard-16": (0.351, 0.726),
}

# Per-vCPU us-central1 rates (vCPU + 4 GiB RAM per vCPU, Spot / standard) used
# to price other `-standard-N` sizes in these families.
_US_CENTRAL1_STANDARD_VCPU_RATES: dict[str, tuple[float, float]] = {
    "e2": (0.020106, 0.033506),
    "n2d": (0.019412, 0.042244),
    "n2": (0.029128, 0.048558),
    "c2d": (0.021940, 0.045396),
}
_STANDARD_SHAPE_RE = re.compile(r"^([a-z0-9]+)-standard-([1-9][0-9]*)$")

_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9.:-]{0,62}$")
_REGION_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")
# Standard x86 CPU-only machine families whose vCPU-to-memory ratio matches the
# job builder's resource derivation (excludes GPU g2-standard-* and ARM64).
_MACHINE_TYPE_RE = re.compile(
    r"^(?:e2|n2|n2d|c2d|c3|c3d|n4)-standard-[1-9][0-9]*$"
)
_GROUP_EMAIL_RE = re.compile(r"^[a-z0-9._+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
_EMAIL_RE = re.compile(
    r"^[^@\s/\"\\\x00-\x1f\x7f]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$"
)
_DOMAIN_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
# Cloud Batch GCS volume remotePath subdirectory allowlist.
_GCS_PREFIX_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.+=:@,-]+$")
_NETWORK_RE = re.compile(
    r"^(?:projects/(?P<project>[a-z0-9][a-z0-9.:-]{0,62})/)?"
    r"global/networks/(?P<name>[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?)$"
)
_SUBNETWORK_RE = re.compile(
    r"^(?:projects/(?P<project>[a-z0-9][a-z0-9.:-]{0,62})/)?"
    r"regions/(?P<region>[a-z]+-[a-z]+[0-9]+)/"
    r"subnetworks/(?P<name>[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?)$"
)

_DEFAULT_MACHINE_TYPES = (
    "e2-standard-2,e2-standard-4,e2-standard-8,"
    "n2-standard-2,n2-standard-4,n2-standard-8"
)


class ToolError(Exception):
  """An error reported to the agent as a tool result with isError set."""


class AuthError(Exception):
  """A request refused before any tool runs.

  `str(e)` is returned to the caller. `reason` names the failed check and goes
  to the server log only, so a caller cannot probe which check failed.

  Attributes:
    status: HTTP status code (401, 403, or 503).
    reason: Internal reason recorded in server logs only.
    www_authenticate: Optional `WWW-Authenticate` response header value.
  """

  def __init__(
      self,
      status: int,
      message: str,
      reason: str,
      www_authenticate: str | None = None,
  ):
    """Initializes an authentication or authorization error."""
    super().__init__(message)
    self.status = status
    self.reason = reason
    self.www_authenticate = www_authenticate


def is_valid_email(email: str) -> bool:
  """Returns whether `email` is a well-formed non-control email address."""
  return bool(_EMAIL_RE.fullmatch(email))


def is_valid_group_email(email: str) -> bool:
  """Returns whether `email` matches the safe Cloud Identity group format."""
  return bool(_GROUP_EMAIL_RE.fullmatch(email))


def _has_control_char(text: str) -> bool:
  return any(not ch.isprintable() for ch in text)


def parse_gcs_prefix(uri: object, field: str) -> tuple[str, str]:
  """Splits `gs://bucket/prefix` into `(bucket, prefix)` with trailing slash.

  Args:
    uri: Candidate GCS URI value.
    field: Parameter or environment variable name for error messages.

  Returns:
    A `(bucket, prefix)` tuple where `prefix` is empty or ends with `/`.

  Raises:
    ToolError: If `uri` is not a valid safe `gs://` URI.
  """
  if not isinstance(uri, str) or not uri.startswith("gs://"):
    raise ToolError(f"{field} must be a gs://bucket/prefix URI")
  if (
      len(uri) > 1024
      or any(ch in uri for ch in "*?[]#\\")
      or _has_control_char(uri)
  ):
    raise ToolError(
        f"{field} must be at most 1024 characters, with no wildcards or"
        " control characters"
    )
  bucket, _, prefix = uri[5:].partition("/")
  if not _BUCKET_RE.fullmatch(bucket) or ".." in bucket:
    raise ToolError(f"{field}: {bucket!r} is not a valid bucket name")
  parts = [part for part in prefix.split("/") if part]
  if any(part in (".", "..") for part in parts):
    raise ToolError(f"{field} must not contain '.' or '..' segments")
  if any(not _GCS_PREFIX_SEGMENT_RE.fullmatch(part) for part in parts):
    raise ToolError(
        f"{field} path segments may only contain ASCII letters, digits, and"
        " _.+=:@,-"
    )
  normalized = "/".join(parts)
  if normalized.startswith("-"):
    raise ToolError(f"{field} path must not start with '-'")
  return bucket, (normalized + "/") if normalized else ""


def _split(value: str) -> list[str]:
  return [item.strip() for item in value.split(",") if item.strip()]


def _bool(
    getter: Callable[[str, str], str], name: str, default: bool = False
) -> bool:
  value = getter(name, "").lower()
  if not value:
    return default
  if value not in ("true", "false"):
    raise ValueError(f"{name} must be true or false, got {value!r}")
  return value == "true"


def is_gpu_machine_type(machine_type: str) -> bool:
  """Returns whether `machine_type` is a supported GPU machine shape."""
  return machine_type in GPU_SHAPES


def gpu_region_multiplier(region: str) -> float:
  """Returns the conservative regional GPU list-price multiplier for `region`."""
  return GPU_REGION_MULTIPLIERS.get(region, GPU_OUTSIDE_US_CENTRAL1_MULTIPLIER)


def machine_hourly_rates(machine_type: str) -> tuple[float, float] | None:
  """Returns `(spot_usd_hr, standard_usd_hr)` for CPU `machine_type`, or `None`."""
  exact = US_CENTRAL1_PRICES.get(machine_type)
  if exact is not None:
    return exact
  match = _STANDARD_SHAPE_RE.fullmatch(machine_type)
  if not match:
    return None
  family_rates = _US_CENTRAL1_STANDARD_VCPU_RATES.get(match.group(1))
  if family_rates is None:
    return None
  vcpus = int(match.group(2))
  return (
      round(family_rates[0] * vcpus, 3),
      round(family_rates[1] * vcpus, 3),
  )


def effective_hourly_rate(
    machine_type: str, spot: bool, region: str = "us-central1"
) -> float | None:
  """Returns the USD/VM-hour rate used for cost ceilings, or `None`."""
  gpu_rate = US_CENTRAL1_GPU_PRICES.get(machine_type)
  if gpu_rate is not None:
    if spot:
      return None
    return gpu_rate * gpu_region_multiplier(region)
  prices = machine_hourly_rates(machine_type)
  if prices is None:
    return None
  return prices[0 if spot else 1]


def estimate_max_cost_usd(
    machine_type: str,
    spot: bool,
    task_count: int,
    run_seconds: int,
    retries: int,
    region: str = "us-central1",
) -> float | None:
  """Computes the worst-case VM-time cost ceiling in USD, or `None`."""
  rate = effective_hourly_rate(machine_type, spot, region=region)
  if rate is None:
    return None
  return round(task_count * (run_seconds / 3600.0) * rate * (1 + retries), 4)


def reject_json_constant(constant: str) -> Any:
  """Rejects non-standard JSON constants (`NaN`, `Infinity`, `-Infinity`)."""
  raise ValueError(f"unsupported JSON constant: {constant}")


def parse_finite_float(raw: str) -> float:
  """Parses a JSON float and rejects values that overflow to infinity."""
  value = float(raw)
  if not math.isfinite(value):
    raise ValueError(f"non-finite float: {raw}")
  return value


def _positive_int(
    getter: Callable[[str, str], str], name: str, default: int
) -> int:
  value = getter(name, str(default))
  if not value.isascii() or not value.isdigit():
    raise ValueError(f"{name} must be a positive integer, got {value!r}")
  number = int(value)
  if number <= 0:
    raise ValueError(f"{name} must be positive, got {number}")
  return number


_POSITIVE_FLOAT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")


def _optional_positive_float(
    getter: Callable[[str, str], str], name: str
) -> float | None:
  value = getter(name, "")
  if not value:
    return None
  if not _POSITIVE_FLOAT_RE.fullmatch(value):
    raise ValueError(f"{name} must be a positive number, got {value!r}")
  number = parse_finite_float(value)
  if number <= 0:
    raise ValueError(f"{name} must be positive, got {value!r}")
  return number


def _parse_location(
    entry: str, field: str = "ALLOWED_BUCKETS"
) -> tuple[str, str]:
  """Turns a bucket allowlist entry into `(bucket, prefix)`."""
  uri = entry if entry.startswith("gs://") else f"gs://{entry}"
  try:
    return parse_gcs_prefix(uri, field)
  except ToolError as e:
    raise ValueError(str(e)) from None


def _validate_network(value: str) -> None:
  match = _NETWORK_RE.fullmatch(value)
  if not match or ".." in (match.group("project") or ""):
    raise ValueError(
        f"BATCH_NETWORK {value!r} must match"
        " [projects/<project>/]global/networks/<name>"
    )


def _validate_subnetwork(value: str, expected_region: str) -> None:
  match = _SUBNETWORK_RE.fullmatch(value)
  if not match or ".." in (match.group("project") or ""):
    raise ValueError(
        f"BATCH_SUBNETWORK {value!r} must match"
        " [projects/<project>/]regions/<region>/subnetworks/<name>"
    )
  subnet_region = match.group("region")
  if subnet_region != expected_region:
    raise ValueError(
        f"BATCH_SUBNETWORK region {subnet_region!r} does not match"
        f" BATCH_REGION {expected_region!r}"
    )


@dataclasses.dataclass(frozen=True)
class Config:
  """Immutable deployment settings parsed from environment variables.

  Use `Config.from_env()` to parse and validate environment variables. It
  validates required settings, allowlists, buckets, x86 standard machine types,
  caps, and Compute Engine network/subnetwork resource paths (supporting Shared
  VPC host projects while requiring the subnetwork region to match
  `BATCH_REGION`). Explicitly empty values on defaulted non-boolean variables
  (such as `BATCH_REGION=""`) fail closed rather than falling back to defaults.

  Attributes:
    project: GCP project where Cloud Batch jobs run.
    region: Cloud Batch region (default `us-central1`).
    job_service_account: Service account email attached to Batch job VMs.
    allowed_client_ids: OAuth client IDs accepted in token `azp`.
    allowed_users: Lowercased allowlisted caller emails.
    allowed_domains: Lowercased allowlisted Google Workspace domains.
    allowed_groups: Lowercased, deduplicated allowlisted Google Group emails.
    allowed_locations: Allowed `(bucket, prefix)` pairs for GCS access.
    allowed_input_locations: Allowed `(bucket, prefix)` pairs for `input_uri`
      (defaults to `allowed_locations` when `ALLOWED_INPUT_BUCKETS` is unset).
    allowed_output_locations: Allowed `(bucket, prefix)` pairs for `output_uri`
      and output read tools (defaults to `allowed_locations` when
      `ALLOWED_OUTPUT_BUCKETS` is unset).
    allowed_image_prefixes: Optional container image prefixes jobs may use
      (matched on segment boundaries by the job builder).
    allow_scripts: Whether host `script` jobs are permitted (defaults to `False`
      when `ALLOWED_IMAGE_PREFIXES` is set, else `True`).
    max_tasks: Maximum tasks allowed per Batch job.
    max_parallelism: Maximum concurrent tasks allowed per Batch job.
    max_run_seconds: Maximum per-task duration in seconds (>= 60).
    read_only_tools: Whether write tools are hidden.
    machine_types: Allowed x86 `<family>-standard-<vCPUs>` machine types.
    allow_external_ip: Whether job VMs may receive external IP addresses.
    network: VPC network resource path for job VMs, or empty string.
    subnetwork: VPC subnetwork resource path for job VMs, or empty string.
    require_confirmation: Whether write tools require a confirmation token.
    confirmation_mode: `"chat"` (default) or `"platform"`.
    confirmation_key: Secret HMAC key bytes for confirmation tokens (redacted).
    confirmation_key_configured: Whether `CONFIRMATION_KEY` was explicitly set.
    gpu_machine_types: Optional allowlisted GPU machine shapes (off by default).
    max_gpu_tasks: Maximum tasks per GPU job (combined with `max_tasks`).
    max_gpu_parallelism: Maximum concurrent tasks per GPU job (combined with
      `max_parallelism`).
    max_gpu_cost_usd: Optional per-job USD cost ceiling cap for GPU jobs, or
      `None` when unset.
    gpu_vm_image: VM image mode for GPU jobs (`"cos"` or `"batch-debian"`), or
      `""` when `gpu_machine_types` is empty.
  """

  project: str
  region: str
  job_service_account: str
  allowed_client_ids: tuple[str, ...]
  allowed_users: tuple[str, ...]
  allowed_domains: tuple[str, ...]
  allowed_groups: tuple[str, ...]
  allowed_locations: tuple[tuple[str, str], ...]
  allowed_input_locations: tuple[tuple[str, str], ...]
  allowed_output_locations: tuple[tuple[str, str], ...]
  allowed_image_prefixes: tuple[str, ...]
  allow_scripts: bool
  max_tasks: int
  max_parallelism: int
  max_run_seconds: int
  read_only_tools: bool
  machine_types: tuple[str, ...]
  allow_external_ip: bool
  network: str
  subnetwork: str
  require_confirmation: bool
  confirmation_mode: str
  confirmation_key: bytes = dataclasses.field(repr=False)
  confirmation_key_configured: bool
  gpu_machine_types: tuple[str, ...] = ()
  max_gpu_tasks: int = 4
  max_gpu_parallelism: int = 2
  max_gpu_cost_usd: float | None = None
  gpu_vm_image: str = ""

  @property
  def all_machine_types(self) -> tuple[str, ...]:
    """All allowed CPU and GPU machine types."""
    return self.machine_types + self.gpu_machine_types

  @property
  def effective_max_gpu_tasks(self) -> int:
    """Effective per-job task cap for GPU jobs."""
    return min(self.max_tasks, self.max_gpu_tasks)

  @property
  def effective_max_gpu_parallelism(self) -> int:
    """Effective per-job parallelism cap for GPU jobs."""
    return min(self.max_parallelism, self.max_gpu_parallelism)

  @classmethod
  def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
    """Parses and validates deployment settings from `env` (or `os.environ`).

    Args:
      env: Environment mapping to read; defaults to `os.environ` when `None`.

    Returns:
      An immutable validated `Config` instance.

    Raises:
      ValueError: If any setting is missing, malformed, or unsafe.
    """
    source: Mapping[str, str] = os.environ if env is None else env

    def get(name: str, default: str = "") -> str:
      return source.get(name, default).strip()

    project = get("BATCH_PROJECT")
    region = get("BATCH_REGION", "us-central1")
    job_service_account = get("JOB_SERVICE_ACCOUNT")
    if not project or not job_service_account:
      raise ValueError("BATCH_PROJECT and JOB_SERVICE_ACCOUNT must be set")
    if not _PROJECT_RE.fullmatch(project) or ".." in project:
      raise ValueError(f"BATCH_PROJECT {project!r} is not a project ID")
    if not _EMAIL_RE.fullmatch(job_service_account.lower()):
      raise ValueError(
          f"JOB_SERVICE_ACCOUNT {job_service_account!r} is not an email address"
      )
    if not _REGION_RE.fullmatch(region):
      raise ValueError(f"BATCH_REGION {region!r} is not a region name")

    # OAuth clients whose tokens are accepted, matched against tokeninfo's azp.
    allowed_client_ids = tuple(_split(get("ALLOWED_CLIENT_IDS")))
    if not allowed_client_ids:
      raise ValueError(
          "ALLOWED_CLIENT_IDS is empty; set it to the connector's OAuth client"
          " ID"
      )
    for client_id in allowed_client_ids:
      if _has_control_char(client_id) or any(ch.isspace() for ch in client_id):
        raise ValueError(
            f"ALLOWED_CLIENT_IDS: {client_id!r} contains whitespace or control"
            " characters"
        )

    # Callers allowed by exact email, Workspace domain (userinfo's hd, which
    # consumer accounts lack), or Cloud Identity group membership. Because the
    # server calls Google Cloud APIs as its own service account, at least one
    # allowlist is always required.
    allowed_users = tuple(user.lower() for user in _split(get("ALLOWED_USERS")))
    for user in allowed_users:
      if not _EMAIL_RE.fullmatch(user):
        raise ValueError(f"ALLOWED_USERS: {user!r} is not an email address")
    allowed_domains = tuple(
        domain
        for domain in (
            raw.lower().lstrip("@") for raw in _split(get("ALLOWED_DOMAINS"))
        )
        if domain
    )
    for domain in allowed_domains:
      if not _DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"ALLOWED_DOMAINS: {domain!r} is not a domain name")
    allowed_groups = tuple(
        dict.fromkeys(group.lower() for group in _split(get("ALLOWED_GROUPS")))
    )
    for group in allowed_groups:
      if not is_valid_group_email(group):
        raise ValueError(
            f"ALLOWED_GROUPS: {group!r} is not a group email address"
        )
    if not (allowed_users or allowed_domains or allowed_groups):
      raise ValueError(
          "at least one of ALLOWED_USERS, ALLOWED_DOMAINS or ALLOWED_GROUPS"
          " must be set"
      )

    # Locations jobs may read and write and tools may list or read, as
    # gs://bucket/ or gs://bucket/prefix/ (a bare bucket name also works).
    allowed_locations = tuple(
        _parse_location(entry) for entry in _split(get("ALLOWED_BUCKETS"))
    )
    if not allowed_locations:
      raise ValueError(
          "ALLOWED_BUCKETS is empty; list the buckets jobs may use"
      )
    raw_input_buckets = _split(get("ALLOWED_INPUT_BUCKETS"))
    allowed_input_locations = (
        tuple(
            _parse_location(entry, "ALLOWED_INPUT_BUCKETS")
            for entry in raw_input_buckets
        )
        if raw_input_buckets
        else allowed_locations
    )
    raw_output_buckets = _split(get("ALLOWED_OUTPUT_BUCKETS"))
    allowed_output_locations = (
        tuple(
            _parse_location(entry, "ALLOWED_OUTPUT_BUCKETS")
            for entry in raw_output_buckets
        )
        if raw_output_buckets
        else allowed_locations
    )
    allowed_image_prefixes = tuple(_split(get("ALLOWED_IMAGE_PREFIXES")))
    for prefix in allowed_image_prefixes:
      if (
          _has_control_char(prefix)
          or any(ch.isspace() for ch in prefix)
          or any(part in (".", "..") for part in prefix.split("/"))
      ):
        raise ValueError(
            f"ALLOWED_IMAGE_PREFIXES: {prefix!r} is not a valid image prefix"
        )
    allow_scripts = _bool(
        get, "ALLOW_SCRIPTS", default=not allowed_image_prefixes
    )
    max_tasks = _positive_int(get, "MAX_TASKS", 64)
    max_parallelism = _positive_int(get, "MAX_PARALLELISM", 16)
    max_run_seconds = _positive_int(get, "MAX_RUN_SECONDS", 3600)
    if max_run_seconds < 60:
      raise ValueError("MAX_RUN_SECONDS must be at least 60")
    read_only_tools = _bool(get, "READ_ONLY_TOOLS")

    machine_types = tuple(_split(get("MACHINE_TYPES", _DEFAULT_MACHINE_TYPES)))
    if not machine_types:
      raise ValueError("MACHINE_TYPES is empty")
    for machine_type in machine_types:
      # vCPUs and memory are derived from the name, so only standard x86 shapes.
      if not _MACHINE_TYPE_RE.fullmatch(machine_type):
        raise ValueError(
            f"MACHINE_TYPES: {machine_type!r} is not a supported standard"
            " machine type"
        )

    gpu_machine_types = tuple(dict.fromkeys(_split(get("GPU_MACHINE_TYPES"))))
    for gpu_type in gpu_machine_types:
      if gpu_type not in GPU_SHAPES or gpu_type not in US_CENTRAL1_GPU_PRICES:
        raise ValueError(
            f"GPU_MACHINE_TYPES: {gpu_type!r} is not a supported GPU machine"
            f" type (supported: {', '.join(GPU_SHAPES)})"
        )
    if gpu_machine_types and not allowed_image_prefixes:
      raise ValueError(
          "GPU_MACHINE_TYPES requires ALLOWED_IMAGE_PREFIXES to be set (GPU"
          " jobs must run an allowlisted CUDA container image)"
      )
    max_gpu_tasks = _positive_int(get, "MAX_GPU_TASKS", 4)
    max_gpu_parallelism = _positive_int(get, "MAX_GPU_PARALLELISM", 2)
    max_gpu_cost_usd = _optional_positive_float(get, "MAX_GPU_COST_USD")
    raw_gpu_vm_image = get("GPU_VM_IMAGE")
    if raw_gpu_vm_image and raw_gpu_vm_image not in GPU_VM_IMAGES:
      raise ValueError(
          "GPU_VM_IMAGE must be 'cos' or 'batch-debian', got"
          f" {raw_gpu_vm_image!r}"
      )
    if gpu_machine_types:
      if not raw_gpu_vm_image:
        raise ValueError(
            "GPU_MACHINE_TYPES requires GPU_VM_IMAGE to be set explicitly"
            " ('cos' for no-NAT Container-Optimized OS where Batch runs GPU"
            " containers with --privileged and overrides ENTRYPOINT, or"
            " 'batch-debian' for non-privileged Batch Debian requiring"
            " internet egress or Cloud NAT)"
        )
      gpu_vm_image = raw_gpu_vm_image
    else:
      gpu_vm_image = ""

    allow_external_ip = _bool(get, "ALLOW_EXTERNAL_IP")
    network = get("BATCH_NETWORK")
    subnetwork = get("BATCH_SUBNETWORK")
    if bool(network) != bool(subnetwork):
      raise ValueError(
          "set both BATCH_NETWORK and BATCH_SUBNETWORK, or neither"
      )
    if not allow_external_ip and not network:
      raise ValueError(
          "BATCH_NETWORK and BATCH_SUBNETWORK must both be set when"
          " ALLOW_EXTERNAL_IP is false (Cloud Batch requires both with"
          " noExternalIpAddress)"
      )
    if network:
      _validate_network(network)
      _validate_subnetwork(subnetwork, region)

    require_confirmation = _bool(get, "REQUIRE_CONFIRMATION", default=True)
    confirmation_mode = get("CONFIRMATION_MODE", "chat")
    if confirmation_mode not in ("chat", "platform"):
      raise ValueError(
          "CONFIRMATION_MODE must be chat or platform, got"
          f" {confirmation_mode!r}"
      )
    if confirmation_mode == "platform" and not require_confirmation:
      raise ValueError(
          "CONFIRMATION_MODE=platform requires REQUIRE_CONFIRMATION=true; unset"
          " REQUIRE_CONFIRMATION or use CONFIRMATION_MODE=chat"
      )
    if confirmation_mode == "platform":
      unpriced = [
          m
          for m in (*machine_types, *gpu_machine_types)
          if effective_hourly_rate(m, False, region=region) is None
      ]
      if unpriced:
        raise ValueError(
            "CONFIRMATION_MODE=platform requires every configured machine type"
            f" to have a list price; missing prices for {unpriced}"
        )
    raw_key = get("CONFIRMATION_KEY")
    if raw_key:
      if (
          _has_control_char(raw_key)
          or len(raw_key.encode("utf-8")) < CONFIRMATION_KEY_MIN_LENGTH
      ):
        raise ValueError(
            "CONFIRMATION_KEY must be at least"
            f" {CONFIRMATION_KEY_MIN_LENGTH} printable bytes"
        )
      confirmation_key = raw_key.encode("utf-8")
      confirmation_key_configured = True
    else:
      confirmation_key = secrets.token_bytes(32)
      confirmation_key_configured = False

    return cls(
        project=project,
        region=region,
        job_service_account=job_service_account,
        allowed_client_ids=allowed_client_ids,
        allowed_users=allowed_users,
        allowed_domains=allowed_domains,
        allowed_groups=allowed_groups,
        allowed_locations=allowed_locations,
        allowed_input_locations=allowed_input_locations,
        allowed_output_locations=allowed_output_locations,
        allowed_image_prefixes=allowed_image_prefixes,
        allow_scripts=allow_scripts,
        max_tasks=max_tasks,
        max_parallelism=max_parallelism,
        max_run_seconds=max_run_seconds,
        read_only_tools=read_only_tools,
        machine_types=machine_types,
        allow_external_ip=allow_external_ip,
        network=network,
        subnetwork=subnetwork,
        require_confirmation=require_confirmation,
        confirmation_mode=confirmation_mode,
        confirmation_key=confirmation_key,
        confirmation_key_configured=confirmation_key_configured,
        gpu_machine_types=gpu_machine_types,
        max_gpu_tasks=max_gpu_tasks,
        max_gpu_parallelism=max_gpu_parallelism,
        max_gpu_cost_usd=max_gpu_cost_usd,
        gpu_vm_image=gpu_vm_image,
    )
