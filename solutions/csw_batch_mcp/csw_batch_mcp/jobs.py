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

"""Google Cloud API helpers, job ownership checks, and path guardrails."""

from __future__ import annotations

from collections.abc import Mapping
import datetime
import http.client
import json
import re
import secrets
import time
from typing import Any
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from . import auth
from . import config

BATCH_API = "https://batch.googleapis.com/v1"
STORAGE_API = "https://storage.googleapis.com/storage/v1"
LOGGING_API = "https://logging.googleapis.com/v2"

JOB_LABEL = "hpc-mcp"
INPUT_MOUNT = "/mnt/disks/input"
OUTPUT_MOUNT = "/mnt/disks/output"
ACTIVE_STATES = frozenset(
    {"QUEUED", "SCHEDULED", "RUNNING", "CANCELLATION_IN_PROGRESS"}
)
# The GCS connector's read_object refuses objects larger than this.
CONNECTOR_READ_LIMIT = 8 * 1024 * 1024
MAX_INLINE_READ = 512 * 1024

_MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_ERROR_BYTES = 16384
_MAX_SCRIPT_BYTES = 64 * 1024
_MAX_IMAGE_LENGTH = 512
_MAX_COMMAND_ARGS = 64
_MAX_COMMAND_ARG_BYTES = 4096

_JOB_ID_RE = re.compile(r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_JOB_UID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
# Explicit registry host (must contain '.' or ':port', starting/ending with
# alnum), repository path, and optional :tag and/or @sha256 digest.
_IMAGE_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+(?::[0-9]+)?"
    r"|[a-z0-9](?:[a-z0-9-]*[a-z0-9])?:[0-9]+)/"
    r"[A-Za-z0-9._/-]+(?::[A-Za-z0-9._-]+)?(?:@sha256:[0-9a-f]{64})?$"
)
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_ERROR_STATUS_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_QUOTA_EVENT_RE = re.compile(
    r"\b(?:CODE_GCE_QUOTA_EXCEEDED|(?:REGION_)?QUOTA[ _]EXCEEDED"
    r"|LIMIT_EXCEEDED|RESOURCE_EXHAUSTED|inadequate quotas?"
    r"|quota\s+'[^']+'\s+exceeded)\b",
    re.IGNORECASE,
)
_CAPACITY_EVENT_RE = re.compile(
    r"\b(?:(?:CODE_GCE_)?(?:(?:ZONE|REGION)_)?RESOURCE_POOL_EXHAUSTED"
    r"(?:_WITH_DETAILS)?|OUT_OF_RESOURCES|STOCKOUT)\b",
    re.IGNORECASE,
)
_ZONE_STOCKOUT_RE = re.compile(
    r"\b(?:CODE_GCE_)?ZONE_RESOURCE_POOL_EXHAUSTED(?:_WITH_DETAILS)?\b",
    re.IGNORECASE,
)
_REGION_STOCKOUT_RE = re.compile(
    r"\b(?:CODE_GCE_)?REGION_RESOURCE_POOL_EXHAUSTED(?:_WITH_DETAILS)?\b",
    re.IGNORECASE,
)
_TO_RUNNING_RE = re.compile(r"\bfrom \w+ to RUNNING\b")
_TO_SCHEDULED_RE = re.compile(r"\bfrom \w+ to SCHEDULED\b")
_CAPACITY_HINT_STATES = frozenset({"FAILED", "QUEUED", "SCHEDULED"})
_ALLOWED_GOOGLE_HOSTS: dict[str, str] = {
    "batch.googleapis.com": "Cloud Batch",
    "storage.googleapis.com": "Cloud Storage",
    "logging.googleapis.com": "Cloud Logging",
}


class HttpToolError(config.ToolError):
  """`ToolError` carrying the upstream HTTP status code and RPC status."""

  def __init__(self, status: int, message: str, err_status: str = ""):
    """Initializes an HTTP-backed tool error with its status code."""
    super().__init__(message)
    self.status = status
    self.err_status = err_status


def _validate_google_url(url: str) -> str:
  """Verifies `url` targets an allowed HTTPS Google API host; returns label."""
  parsed = urllib.parse.urlsplit(url)
  api_name = _ALLOWED_GOOGLE_HOSTS.get(parsed.hostname or "")
  if (
      parsed.scheme != "https"
      or api_name is None
      or parsed.port is not None
      or parsed.username is not None
      or parsed.password is not None
  ):
    raise ValueError("refusing to send service-account token to untrusted URL")
  return api_name


def remaining_timeout(deadline: float | None, default: float = 30.0) -> float:
  """Returns the remaining timeout before `deadline`, or raises `ToolError`."""
  if deadline is None:
    return default
  remaining = deadline - time.monotonic()
  if remaining <= 0:
    raise config.ToolError("request time budget exceeded; try again")
  return min(default, remaining)


def google_request(
    method: str,
    url: str,
    token: str,
    body: Any = None,
    timeout: float = 30,
) -> dict[str, Any]:
  """Sends one JSON Google Cloud API request and returns the response object."""
  api_name = _validate_google_url(url)
  data = None if body is None else json.dumps(body).encode("utf-8")
  req = urllib.request.Request(url, data=data, method=method)
  req.add_header("Authorization", f"Bearer {token}")
  if data is not None:
    req.add_header("Content-Type", "application/json")
  where = f"{api_name} {method}"
  try:
    with auth.open_no_redirect(req, timeout=timeout) as resp:
      status = getattr(resp, "status", 200)
      raw = resp.read(_MAX_JSON_RESPONSE_BYTES + 1)
  except urllib.error.HTTPError as e:
    code = e.code
    try:
      raw_err = e.read(_MAX_ERROR_BYTES)
    except (OSError, http.client.HTTPException):
      raw_err = b""
    finally:
      e.close()
    err_status = ""
    try:
      parsed_err = json.loads(
          raw_err.decode(errors="replace"),
          parse_constant=config.reject_json_constant,
          parse_float=config.parse_finite_float,
      )
      raw_status = parsed_err["error"]["status"]
      if isinstance(raw_status, str) and _ERROR_STATUS_RE.fullmatch(raw_status):
        err_status = raw_status
    except (ValueError, KeyError, TypeError, RecursionError):
      pass
    suffix = f" ({err_status})" if err_status else ""
    raise HttpToolError(
        code, f"{where} failed: HTTP {code}{suffix}", err_status=err_status
    ) from None
  except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
    raise config.ToolError(
        f"{where} failed: {type(e).__name__}; try again"
    ) from None
  if len(raw) > _MAX_JSON_RESPONSE_BYTES:
    raise config.ToolError(f"{where} response too large")
  if status == 204 and not raw:
    return {}
  try:
    payload = json.loads(
        raw,
        parse_constant=config.reject_json_constant,
        parse_float=config.parse_finite_float,
    )
  except (ValueError, RecursionError):
    raise config.ToolError(f"{where} returned a non-JSON response") from None
  if not isinstance(payload, dict):
    raise config.ToolError(f"{where} returned a non-object response")
  return payload


def google_get_bytes(
    url: str, token: str, limit: int, timeout: float = 30
) -> bytes:
  """Returns at most the first `limit` bytes at `url`."""
  if limit <= 0:
    raise ValueError("limit must be positive")
  api_name = _validate_google_url(url)
  req = urllib.request.Request(url)
  req.add_header("Authorization", f"Bearer {token}")
  req.add_header("Range", f"bytes=0-{limit - 1}")
  where = f"{api_name} GET"
  try:
    with auth.open_no_redirect(req, timeout=timeout) as resp:
      return resp.read(limit)
  except urllib.error.HTTPError as e:
    code = e.code
    e.close()
    raise HttpToolError(code, f"{where} failed: HTTP {code}") from None
  except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
    raise config.ToolError(
        f"{where} failed: {type(e).__name__}; try again"
    ) from None


def check_location(
    cfg: config.Config,
    bucket: str,
    prefix: str,
    field: str,
    locations: tuple[tuple[str, str], ...] | None = None,
    env_var: str = "ALLOWED_BUCKETS",
) -> str:
  """Returns longest matching allowed prefix or raises `ToolError`."""
  allowed_entries = cfg.allowed_locations if locations is None else locations
  matches = [
      allowed_prefix
      for allowed_bucket, allowed_prefix in allowed_entries
      if bucket == allowed_bucket and prefix.startswith(allowed_prefix)
  ]
  if not matches:
    allowed = ", ".join(
        f"gs://{allowed_bucket}/{allowed_prefix}"
        for allowed_bucket, allowed_prefix in allowed_entries
    )
    raise config.ToolError(
        f"{field}: gs://{bucket}/{prefix} is not enabled for this server."
        f" Allowed: {allowed}. Ask the admin to add it to {env_var} and grant"
        " the job service account on it."
    )
  return max(matches, key=len)


def _matching_output_prefix(
    cfg: config.Config, bucket: str, prefix: str
) -> str | None:
  """Returns the longest allowed output prefix matching `gs://bucket/prefix`."""
  matches = [
      out_prefix
      for out_bucket, out_prefix in cfg.allowed_output_locations
      if bucket == out_bucket and prefix.startswith(out_prefix)
  ]
  return max(matches, key=len) if matches else None


def _check_input_location(
    cfg: config.Config, bucket: str, prefix: str, user_email: str
) -> None:
  """Allows `input_uri` under `allowed_input_locations` or caller's outputs."""
  if any(
      bucket == allowed_bucket and prefix.startswith(allowed_prefix)
      for allowed_bucket, allowed_prefix in cfg.allowed_input_locations
  ):
    return
  # Allow multi-stage pipelines to read the caller's own prior job outputs
  # anchored at <allowed_output_prefix><user_hash>/ without opening other users'
  # outputs when ALLOWED_INPUT_BUCKETS and ALLOWED_OUTPUT_BUCKETS are split.
  matched_out_prefix = _matching_output_prefix(cfg, bucket, prefix)
  if matched_out_prefix is not None:
    rel = prefix[len(matched_out_prefix) :]
    if rel.startswith(f"{auth.user_audit_hash(user_email)}/"):
      return
  env_var = (
      "ALLOWED_INPUT_BUCKETS"
      if cfg.allowed_input_locations != cfg.allowed_locations
      else "ALLOWED_BUCKETS"
  )
  check_location(
      cfg,
      bucket,
      prefix,
      "input_uri",
      locations=cfg.allowed_input_locations,
      env_var=env_var,
  )


def int_arg(
    args: Mapping[str, Any], name: str, default: int, low: int, high: int
) -> int:
  """Extracts and bounds an integer tool argument, rejecting booleans."""
  value = args.get(name, default)
  if isinstance(value, bool) or not isinstance(value, int):
    raise config.ToolError(f"{name} must be an integer")
  if not low <= value <= high:
    raise config.ToolError(
        f"{name} must be between {low} and {high}, got {value}"
    )
  return value


def job_name(cfg: config.Config, job_id: Any, field: str = "job_id") -> str:
  """Validates `job_id` and returns its Cloud Batch resource name."""
  if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
    raise config.ToolError(
        f"{field} must be 1-63 lowercase letters, digits or hyphens, starting"
        " with a letter"
    )
  return f"projects/{cfg.project}/locations/{cfg.region}/jobs/{job_id}"


def label_value(text: str) -> str:
  """Normalizes `text` into a valid Cloud Batch label value (<=63 chars)."""
  return re.sub(r"[^a-z0-9_-]", "_", text.lower())[:63]


def user_label(email: str) -> str:
  """Returns the Cloud Batch `requested-by` label for `email`.

  Combines a readable prefix with the 12-char SHA-256 hash so emails that
  normalize identically (e.g. `a.b@corp.example` vs `a_b@corp.example`) still
  produce distinct labels.
  """
  return f"{label_value(email)[:50]}-{auth.user_audit_hash(email)}"


def parse_gcs_object_uri(uri: Any, field: str) -> tuple[str, str]:
  """Splits a `gs://bucket/object` URI without altering object path characters.

  Unlike `config.parse_gcs_prefix`, preserves characters such as `[ ] * ? #`
  and repeated slashes so any object returned by `list_job_outputs` can be read,
  while still rejecting control characters, backslashes, and `.`/`..` segments.
  """
  if not isinstance(uri, str) or not uri.startswith("gs://"):
    raise config.ToolError(f"{field} must be a gs://bucket/object URI")
  if len(uri) > 1024 or "\\" in uri or any(not ch.isprintable() for ch in uri):
    raise config.ToolError(
        f"{field} must be at most 1024 printable characters with no backslashes"
    )
  bucket, sep, name = uri[5:].partition("/")
  if not _BUCKET_RE.fullmatch(bucket) or ".." in bucket:
    raise config.ToolError(f"{field}: {bucket!r} is not a valid bucket name")
  if not sep or not name or name.endswith("/"):
    raise config.ToolError(f"{field} must name an object, not a prefix")
  if any(segment in (".", "..") for segment in name.split("/")):
    raise config.ToolError(f"{field} must not contain '.' or '..' segments")
  return bucket, name


def valid_timestamp(value: Any) -> str:
  """Returns `value` if it is a safe RFC 3339 timestamp string, else `""`."""
  if isinstance(value, str) and _TIMESTAMP_RE.fullmatch(value):
    return value
  return ""


def valid_job_uid(job: Mapping[str, Any], job_id: str) -> str:
  """Extracts and validates a Batch job's `uid` before filter interpolation."""
  uid = job.get("uid")
  if not isinstance(uid, str) or not _JOB_UID_RE.fullmatch(uid):
    raise config.ToolError(f"job {job_id!r} has an invalid or missing uid")
  return uid


def _safe_int(value: Any, default: int = 0) -> int:
  if isinstance(value, bool):
    return default
  try:
    return int(value)
  except (TypeError, ValueError, OverflowError):
    return default


def poll_next_step(state: Any) -> str | None:
  """Returns polling guidance for known active Cloud Batch job states."""
  if not isinstance(state, str) or state not in ACTIVE_STATES:
    return None
  return (
      f"Job is {state}. Keep calling get_batch_job every 15-30 s until state is"
      " SUCCEEDED, FAILED or CANCELLED, then report to the user; don't end your"
      " turn while it's running."
  )


def attach_next_step(summary: dict[str, Any]) -> dict[str, Any]:
  """Attaches `next_step` polling guidance when `summary` is non-terminal."""
  next_step = poll_next_step(summary.get("state"))
  if next_step:
    summary["next_step"] = next_step
  return summary


def summarize_job(job: Mapping[str, Any]) -> dict[str, Any]:
  """Builds a compact, caller-safe summary dict from a Cloud Batch job."""
  raw_groups = job.get("taskGroups")
  group = (
      raw_groups[0]
      if isinstance(raw_groups, list)
      and raw_groups
      and isinstance(raw_groups[0], dict)
      else {}
  )
  task_spec = group.get("taskSpec")
  task_spec = task_spec if isinstance(task_spec, dict) else {}
  env_block = task_spec.get("environment")
  env_block = env_block if isinstance(env_block, dict) else {}
  env = env_block.get("variables")
  env = env if isinstance(env, dict) else {}

  status = job.get("status")
  status = status if isinstance(status, dict) else {}
  counts: dict[str, Any] = {}
  status_groups = status.get("taskGroups")
  if isinstance(status_groups, dict):
    for group_status in status_groups.values():
      if isinstance(group_status, dict) and isinstance(
          group_status.get("counts"), dict
      ):
        counts.update(group_status["counts"])

  raw_events = status.get("statusEvents")
  events = [
      {"time": event.get("eventTime"), "description": event.get("description")}
      for event in (raw_events[-5:] if isinstance(raw_events, list) else [])
      if isinstance(event, dict)
  ]

  alloc = job.get("allocationPolicy")
  alloc = alloc if isinstance(alloc, dict) else {}
  raw_instances = alloc.get("instances")
  instance = (
      raw_instances[0]
      if isinstance(raw_instances, list)
      and raw_instances
      and isinstance(raw_instances[0], dict)
      else {}
  )
  policy = instance.get("policy")
  policy = policy if isinstance(policy, dict) else {}

  network = alloc.get("network")
  network = network if isinstance(network, dict) else {}
  raw_interfaces = network.get("networkInterfaces")
  interfaces = (
      [nic for nic in raw_interfaces if isinstance(nic, dict)]
      if isinstance(raw_interfaces, list)
      else []
  )
  external_ip = not (
      interfaces and all(nic.get("noExternalIpAddress") for nic in interfaces)
  )

  name = job.get("name")
  job_id = name.rsplit("/", 1)[-1] if isinstance(name, str) else ""
  labels = job.get("labels")
  summary: dict[str, Any] = {
      "job_id": job_id,
      "uid": job.get("uid"),
      "state": status.get("state"),
      "task_count": _safe_int(group.get("taskCount", 0)),
      "parallelism": _safe_int(group.get("parallelism", 0)),
      "task_states": counts,
      "machine_type": policy.get("machineType"),
      "provisioning_model": policy.get("provisioningModel"),
      "external_ip": external_ip,
      "run_duration": status.get("runDuration"),
      "create_time": job.get("createTime"),
      "update_time": job.get("updateTime"),
      "labels": labels if isinstance(labels, dict) else {},
      "input_uri": env.get("INPUT_URI"),
      "output_uri": env.get("OUTPUT_URI"),
      "recent_events": events,
  }
  raw_accelerators = policy.get("accelerators")
  if isinstance(raw_accelerators, list):
    accelerators = [
        {"type": acc.get("type"), "count": _safe_int(acc.get("count", 0))}
        for acc in raw_accelerators
        if isinstance(acc, dict) and acc.get("type")
    ]
    if accelerators:
      summary["accelerators"] = accelerators
  return summary


def _is_regional_allocation(alloc: Mapping[str, Any]) -> bool:
  """Returns whether `alloc` lets Cloud Batch fail over across zones."""
  location = alloc.get("location")
  if not isinstance(location, dict):
    return False
  allowed = location.get("allowedLocations")
  if not isinstance(allowed, list):
    return False
  return any(
      isinstance(loc, str) and loc.startswith("regions/") for loc in allowed
  )


def capacity_error_hint(
    job: Mapping[str, Any], region: str, *, allow_cancel: bool = True
) -> str | None:
  """Maps Batch quota/stockout status events to an agent-facing hint, or `None`.

  Inspects `status.statusEvents` only while `state` is `FAILED`, `QUEUED`, or
  `SCHEDULED`, stopping at any task-failure event or transition `to RUNNING` so
  container stderr snippets (such as CUDA OOM `RESOURCE_EXHAUSTED`) and stale
  pre-run stockouts are never misreported as GCP quota or capacity failures.
  For active regional jobs (`allowedLocations` containing `regions/...`),
  single-zone stockouts (`ZONE_RESOURCE_POOL_EXHAUSTED` without a region-wide
  exhaustion code) are ignored while `QUEUED` or `SCHEDULED` so Cloud Batch can
  fail over to another zone in the same region.
  """
  status = job.get("status")
  if not isinstance(status, dict):
    return None
  state = status.get("state")
  if not isinstance(state, str) or state not in _CAPACITY_HINT_STATES:
    return None
  raw_events = status.get("statusEvents")
  if not isinstance(raw_events, list):
    return None
  alloc = job.get("allocationPolicy")
  alloc = alloc if isinstance(alloc, dict) else {}
  raw_instances = alloc.get("instances")
  instance = (
      raw_instances[0]
      if isinstance(raw_instances, list)
      and raw_instances
      and isinstance(raw_instances[0], dict)
      else {}
  )
  policy = instance.get("policy")
  policy = policy if isinstance(policy, dict) else {}
  machine_type = policy.get("machineType")
  target = (
      f" for {machine_type}"
      if isinstance(machine_type, str) and machine_type
      else ""
  )
  raw_accelerators = policy.get("accelerators")
  has_gpu = bool(
      isinstance(raw_accelerators, list)
      and any(isinstance(a, dict) and a.get("type") for a in raw_accelerators)
  ) or (
      isinstance(machine_type, str) and config.is_gpu_machine_type(machine_type)
  )
  reduce_hint = "parallelism or GPU count" if has_gpu else "parallelism"
  is_active = state in ("QUEUED", "SCHEDULED")
  is_regional = _is_regional_allocation(alloc)
  dict_events = [e for e in raw_events if isinstance(e, dict)]
  if dict_events and all(
      valid_timestamp(e.get("eventTime")) for e in dict_events
  ):
    try:
      dict_events.sort(
          key=lambda e: datetime.datetime.fromisoformat(
              re.sub(r"(\.\d{6})\d+", r"\1", str(e["eventTime"])).replace(
                  "Z", "+00:00"
              )
          )
      )
    except ValueError:
      pass
  for event in reversed(dict_events):
    event_type = str(event.get("type") or "")
    description = str(event.get("description") or "")
    if event_type == "RUNNING_EVENT":
      continue
    if (
        "Job failed due to task failure" in description
        or _TO_RUNNING_RE.search(description)
        or (state != "QUEUED" and _TO_SCHEDULED_RE.search(description))
    ):
      break
    text = f"{event_type} {description}"
    if _CAPACITY_EVENT_RE.search(text):
      if (
          is_active
          and is_regional
          and _ZONE_STOCKOUT_RE.search(text)
          and not _REGION_STOCKOUT_RE.search(text)
      ):
        continue
      action_hint = (
          f"reduce {reduce_hint}"
          if has_gpu
          else "change provisioning (for example Spot vs standard)"
      )
      if is_active:
        cancel_clause = (
            f", or cancel this job with cancel_batch_job and {action_hint}"
            if allow_cancel
            else ""
        )
        return (
            f"No capacity currently available in {region}{target}. Cloud Batch"
            " is still waiting for capacity; do not submit another job — ask"
            f" the user whether to keep waiting, try later{cancel_clause}."
        )
      return (
          f"No capacity currently available in {region}{target}. Do not retry"
          " automatically; try again later or ask the user whether to"
          f" {action_hint}."
      )
    if _QUOTA_EVENT_RE.search(text):
      if is_active:
        cancel_clause = (
            ", or cancel this job with cancel_batch_job and reduce"
            f" {reduce_hint}"
            if allow_cancel
            else ""
        )
        return (
            f"Quota exceeded in {region}{target}. Cloud Batch cannot allocate"
            " VMs until quota is available; do not submit another job — ask the"
            f" administrator to request quota in {region}{cancel_clause}."
        )
      return (
          f"Quota exceeded in {region}{target}. Do not retry automatically; ask"
          f" the administrator to request quota in {region} or reduce"
          f" {reduce_hint}."
      )
  return None


def is_owned_by(job: Mapping[str, Any], user: str) -> bool:
  """Returns whether `job` carries both ownership labels for `user`."""
  labels = job.get("labels")
  return (
      isinstance(labels, dict)
      and labels.get("created-via") == JOB_LABEL
      and labels.get("requested-by") == user_label(user)
  )


def owned_job(
    cfg: config.Config,
    token: str,
    user: str,
    job_id: Any,
    field: str = "job_id",
    deadline: float | None = None,
) -> dict[str, Any]:
  """Returns the Batch job if this server created it for `user`, else raises.

  Batch IAM is project-wide, so without this label check any authenticated user
  could read or cancel jobs belonging to other users or created outside this
  server. Missing jobs (HTTP 404) return the same error as unowned jobs so
  callers cannot probe whether arbitrary job IDs exist in the project.
  """
  not_owned_msg = f"job {job_id!r} is not one of your hpc-mcp jobs"
  try:
    job = google_request(
        "GET",
        f"{BATCH_API}/{job_name(cfg, job_id, field=field)}",
        token,
        timeout=remaining_timeout(deadline),
    )
  except HttpToolError as e:
    if e.status == 404:
      raise config.ToolError(not_owned_msg) from None
    raise
  if not is_owned_by(job, user):
    raise config.ToolError(not_owned_msg)
  return job


def valid_image(image: Any) -> bool:
  """Returns whether `image` is a safe full container image reference."""
  if (
      not isinstance(image, str)
      or len(image) > _MAX_IMAGE_LENGTH
      or not _IMAGE_RE.fullmatch(image)
  ):
    return False
  registry, repo = image.split("/", 1)
  if ".." in registry:
    return False
  path = re.split(r"[:@]", repo, maxsplit=1)[0]
  return all(part not in ("", ".", "..") for part in path.split("/"))


def image_has_prefix(image: str, prefix: str) -> bool:
  """Matches whole segments: `a/b` allows `a/b/c` and `a/b:t`, not `a/bc`."""
  if not prefix or not image.startswith(prefix):
    return False
  if len(image) == len(prefix):
    return True
  if "/" not in prefix:
    # Registry-only prefix like `reg.example` must match `/` so it cannot match
    # `reg.example:5000/...`.
    return image[len(prefix)] == "/"
  repo_prefix = prefix.split("/", 1)[1]
  # A tag- or digest-pinned prefix (e.g. `.../img:v1`) must match exactly so
  # callers cannot override the tag by appending an arbitrary `@sha256:` digest.
  if (":" in repo_prefix and not repo_prefix.endswith(":")) or (
      "@" in repo_prefix and not repo_prefix.endswith("@")
  ):
    return False
  return prefix[-1] in "/:@" or image[len(prefix)] in "/:@"


_UNSAFE_UNICODE_CATEGORIES = frozenset({"Mn", "Mc", "Me", "Cf"})


def _has_unsafe_script_chars(script: str) -> bool:
  return any(
      ch in ("\r", "\u2028", "\u2029")
      or unicodedata.category(ch) in _UNSAFE_UNICODE_CATEGORIES
      or (not ch.isprintable() and ch not in ("\n", "\t"))
      for ch in script
  )


def build_job(
    cfg: config.Config,
    args: Mapping[str, Any],
    user_email: str,
    now: datetime.datetime | None = None,
    default_job_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
  """Validates `args` and returns `(job_id, job_resource)` for submission."""
  script = args.get("script")
  image = args.get("container_image")
  if script is not None and not isinstance(script, str):
    raise config.ToolError("script must be a string")
  if image is not None and not isinstance(image, str):
    raise config.ToolError("container_image must be a string")
  has_script = bool(script)
  has_image = bool(image)
  if has_script == has_image:
    raise config.ToolError("give exactly one of script or container_image")

  allowed_machines = cfg.all_machine_types
  machine_type = args.get("machine_type", cfg.machine_types[0])
  if not isinstance(machine_type, str) or machine_type not in allowed_machines:
    raise config.ToolError(
        f"machine_type must be one of {', '.join(allowed_machines)}"
    )
  gpu_shape = config.GPU_SHAPES.get(machine_type)
  if gpu_shape is not None and cfg.gpu_vm_image not in config.GPU_VM_IMAGES:
    raise config.ToolError(
        "GPU_VM_IMAGE must be one of "
        f"{', '.join(config.GPU_VM_IMAGES)} when GPU jobs are enabled"
    )

  if has_script:
    if gpu_shape is not None:
      raise config.ToolError(
          "GPU jobs require container_image (an allowlisted CUDA image), not"
          " script"
      )
    if not cfg.allow_scripts:
      raise config.ToolError(
          "script jobs are disabled on this server; pass container_image"
      )
    assert isinstance(script, str)
    script = script.replace("\r\n", "\n")
    if _has_unsafe_script_chars(script):
      raise config.ToolError(
          "script must contain only printable UTF-8 (plus newlines and tabs)"
          " without combining marks or formatting characters"
      )
    if len(script.encode("utf-8")) > _MAX_SCRIPT_BYTES:
      raise config.ToolError("script must be at most 64 KiB")
    if script.startswith("#!"):
      first_line = script.split("\n", 1)[0]
      if not first_line[2:].strip():
        raise config.ToolError(
            "script shebang line (#!) must name an interpreter"
        )
    if args.get("command"):
      raise config.ToolError("command is only valid with container_image")

  boot_disk_gb: int | None = None
  if args.get("boot_disk_gb") is not None:
    if gpu_shape is None:
      raise config.ToolError(
          "boot_disk_gb is only supported for GPU machine types"
      )
    requested_boot_disk = int_arg(
        args,
        "boot_disk_gb",
        config.GPU_MIN_BOOT_DISK_GB,
        1,
        config.GPU_MAX_BOOT_DISK_GB,
    )
    boot_disk_gb = max(config.GPU_MIN_BOOT_DISK_GB, requested_boot_disk)
  elif gpu_shape is not None:
    boot_disk_gb = config.GPU_MIN_BOOT_DISK_GB

  max_tasks = (
      cfg.effective_max_gpu_tasks if gpu_shape is not None else cfg.max_tasks
  )
  max_parallelism = (
      cfg.effective_max_gpu_parallelism
      if gpu_shape is not None
      else cfg.max_parallelism
  )
  task_count = int_arg(args, "task_count", 1, 1, max_tasks)
  parallelism = int_arg(
      args,
      "parallelism",
      min(task_count, max_parallelism),
      1,
      max_parallelism,
  )
  run_seconds = int_arg(
      args,
      "max_run_seconds",
      min(1800, cfg.max_run_seconds),
      60,
      cfg.max_run_seconds,
  )
  retries = int_arg(args, "max_retry_count", 1, 0, 3)
  spot = args.get("spot", gpu_shape is None)
  if not isinstance(spot, bool):
    raise config.ToolError("spot must be true or false")
  if gpu_shape is not None and spot:
    raise config.ToolError(
        "Spot VMs are not supported for GPU machine types; omit spot or set"
        " spot=false for standard (on-demand) GPU VMs"
    )
  if gpu_shape is not None and cfg.max_gpu_cost_usd is not None:
    ceiling = config.estimate_max_cost_usd(
        machine_type, spot, task_count, run_seconds, retries, region=cfg.region
    )
    if ceiling is None or ceiling > cfg.max_gpu_cost_usd + 1e-9:
      ceiling_str = f"${ceiling:.4f}" if ceiling is not None else "unpriced"
      raise config.ToolError(
          f"estimated GPU job ceiling ({ceiling_str} USD) exceeds"
          f" MAX_GPU_COST_USD (${cfg.max_gpu_cost_usd:.4f} USD); reduce"
          " task_count, max_run_seconds, max_retry_count, or GPU size"
      )

  out_bucket, out_prefix = config.parse_gcs_prefix(
      args.get("output_uri"), "output_uri"
  )
  out_env = (
      "ALLOWED_OUTPUT_BUCKETS"
      if cfg.allowed_output_locations != cfg.allowed_locations
      else "ALLOWED_BUCKETS"
  )
  matched_out_prefix = check_location(
      cfg,
      out_bucket,
      out_prefix,
      "output_uri",
      locations=cfg.allowed_output_locations,
      env_var=out_env,
  )
  in_uri = args.get("input_uri")
  if in_uri is not None and not isinstance(in_uri, str):
    raise config.ToolError("input_uri must be a string")
  in_bucket: str | None = None
  in_prefix = ""
  if in_uri:
    in_bucket, in_prefix = config.parse_gcs_prefix(in_uri, "input_uri")
    _check_input_location(cfg, in_bucket, in_prefix, user_email)

  raw_job_id = args.get("job_id")
  if raw_job_id is not None and not isinstance(raw_job_id, str):
    raise config.ToolError("job_id must be a string")
  now = now or datetime.datetime.now(datetime.timezone.utc)
  job_id = (
      raw_job_id
      or default_job_id
      or f"hpc-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
  )
  job_name(cfg, job_id)
  caller_subpath = out_prefix[len(matched_out_prefix) :]
  out_prefix = (
      f"{matched_out_prefix}{auth.user_audit_hash(user_email)}/"
      f"{caller_subpath}{job_id}/"
  )
  output_uri = f"gs://{out_bucket}/{out_prefix}"
  if len(output_uri) > 1024:
    raise config.ToolError("output_uri with job suffix exceeds 1024 characters")

  env: dict[str, str] = {
      "OUTPUT_DIR": OUTPUT_MOUNT,
      "OUTPUT_URI": output_uri,
      "BATCH_MCP_JOB_ID": job_id,
  }
  volumes: list[dict[str, Any]] = [{
      "gcs": {"remotePath": f"{out_bucket}/{out_prefix}"},
      "mountPath": OUTPUT_MOUNT,
  }]
  if in_bucket:
    env["INPUT_DIR"] = INPUT_MOUNT
    env["INPUT_URI"] = f"gs://{in_bucket}/{in_prefix}"
    # Cloud Batch rejects a trailing slash on bucket-root remotePath.
    in_remote = f"{in_bucket}/{in_prefix}" if in_prefix else in_bucket
    volumes.append({
        "gcs": {"remotePath": in_remote},
        "mountPath": INPUT_MOUNT,
        # Setting mountOptions replaces Batch's defaults, so include allow_other
        # so non-root container images can read $INPUT_DIR.
        "mountOptions": ["-o ro,allow_other", "--implicit-dirs"],
    })

  if script:
    # Batch executes script.text with /bin/sh unless it starts with a shebang,
    # whereas submit_batch_job promises a bash script.
    if not script.startswith("#!"):
      script = "#!/bin/bash\n" + script
    runnable: dict[str, Any] = {"script": {"text": script}}
  else:
    if not valid_image(image):
      raise config.ToolError(
          "container_image must be a full image reference such as"
          " us-docker.pkg.dev/p/r/img:tag"
      )
    if gpu_shape is not None and not cfg.allowed_image_prefixes:
      raise config.ToolError(
          "GPU jobs require ALLOWED_IMAGE_PREFIXES to be configured"
      )
    if cfg.allowed_image_prefixes and not any(
        image_has_prefix(image, p) for p in cfg.allowed_image_prefixes
    ):
      raise config.ToolError(
          "container_image must start with one of:"
          f" {', '.join(cfg.allowed_image_prefixes)}"
      )
    raw_command = args.get("command")
    command = [] if raw_command is None else raw_command
    if (
        not isinstance(command, list)
        or len(command) > _MAX_COMMAND_ARGS
        or not all(
            isinstance(part, str)
            and not _has_unsafe_script_chars(part)
            and len(part.encode("utf-8")) <= _MAX_COMMAND_ARG_BYTES
            for part in command
        )
    ):
      raise config.ToolError(
          f"command must be a list of at most {_MAX_COMMAND_ARGS} printable"
          " UTF-8 strings (<= 4 KiB each) without combining marks or formatting"
          " characters"
      )
    if gpu_shape is not None and cfg.gpu_vm_image == "cos":
      if (
          not command
          or not command[0].strip()
          or command[0] != command[0].strip()
          or command[0].startswith("-")
      ):
        raise config.ToolError(
            "GPU jobs on Container-Optimized OS (GPU_VM_IMAGE=cos) require a"
            " non-empty command starting with an executable without leading or"
            " trailing whitespace (for example ['/bin/bash', '-c', '...'], not"
            " flag-only args)"
        )
    container: dict[str, Any] = {
        "imageUri": image,
        "commands": command,
        "volumes": [
            (
                f"{v['mountPath']}:{v['mountPath']}:ro"
                if v["mountPath"] == INPUT_MOUNT
                else f"{v['mountPath']}:{v['mountPath']}"
            )
            for v in volumes
        ],
    }
    if gpu_shape is not None:
      # Cloud Batch Agent attaches GPUs automatically on both COS and
      # batch-debian (and rejects `--gpus` under BYOSA security hardening).
      # Raise `/dev/shm` above Docker's 64 MB default for PyTorch DataLoader
      # workers and multi-GPU NCCL.
      container["options"] = f"--shm-size={gpu_shape.shm_size_gb}g"
    runnable = {"container": container}

  instance: dict[str, Any] = {
      "machineType": machine_type,
      "provisioningModel": "SPOT" if spot else "STANDARD",
  }
  instance_entry: dict[str, Any] = {"policy": instance}
  if gpu_shape is not None:
    assert boot_disk_gb is not None
    instance["accelerators"] = [{
        "type": gpu_shape.accelerator_type,
        "count": str(gpu_shape.accelerator_count),
    }]
    boot_disk: dict[str, Any] = {
        "image": "batch-cos" if cfg.gpu_vm_image == "cos" else "batch-debian",
        "sizeGb": str(boot_disk_gb),
    }
    instance["bootDisk"] = boot_disk
    instance_entry["installGpuDrivers"] = True
    cpu_milli = gpu_shape.cpu_milli
    memory_mib = gpu_shape.memory_mib
  else:
    vcpus = int(machine_type.rsplit("-", 1)[1])
    cpu_milli = vcpus * 1000 - 500
    memory_mib = vcpus * 3072

  allocation: dict[str, Any] = {
      "instances": [instance_entry],
      "serviceAccount": {"email": cfg.job_service_account},
      "labels": {"created-via": JOB_LABEL},
  }
  if gpu_shape is not None:
    allocation["location"] = {"allowedLocations": [f"regions/{cfg.region}"]}
  if cfg.network:
    interface: dict[str, Any] = {
        "network": cfg.network,
        "subnetwork": cfg.subnetwork,
    }
    if not cfg.allow_external_ip:
      interface["noExternalIpAddress"] = True
    allocation["network"] = {"networkInterfaces": [interface]}

  job: dict[str, Any] = {
      "taskGroups": [{
          "taskCount": str(task_count),
          "parallelism": str(parallelism),
          "taskSpec": {
              "runnables": [runnable],
              "computeResource": {
                  "cpuMilli": str(cpu_milli),
                  "memoryMib": str(memory_mib),
              },
              "maxRunDuration": f"{run_seconds}s",
              "maxRetryCount": retries,
              "volumes": volumes,
              "environment": {"variables": env},
          },
      }],
      "allocationPolicy": allocation,
      "labels": {
          "created-via": JOB_LABEL,
          "requested-by": user_label(user_email),
      },
      "logsPolicy": {"destination": "CLOUD_LOGGING"},
  }
  return job_id, job


def job_output_location(
    cfg: config.Config,
    token: str,
    user: str,
    job_id: Any,
    deadline: float | None = None,
) -> tuple[str, str]:
  """Returns `(bucket, prefix)` for one of `user`'s jobs' output location.

  Verifies job ownership, checks `ALLOWED_OUTPUT_BUCKETS` / `ALLOWED_BUCKETS`,
  and enforces that the output prefix is anchored at `<user_hash>/` as the
  first segment under the matched allowed output prefix and ends with
  `/<job_id>/` so deleted `job_id` reuse or attacker-chosen subpaths cannot nest
  outputs under another user's tree and forged jobs cannot point `OUTPUT_URI`
  at arbitrary prefixes or unallowed buckets. Because all job VMs run under one
  shared `JOB_SERVICE_ACCOUNT`, this is a control-plane guardrail rather than
  VM-to-VM isolation.
  """
  summary = summarize_job(
      owned_job(cfg, token, user, job_id, deadline=deadline)
  )
  bucket, prefix = config.parse_gcs_prefix(
      summary.get("output_uri"), "job output_uri"
  )
  out_env = (
      "ALLOWED_OUTPUT_BUCKETS"
      if cfg.allowed_output_locations != cfg.allowed_locations
      else "ALLOWED_BUCKETS"
  )
  matched_out_prefix = check_location(
      cfg,
      bucket,
      prefix,
      "job output_uri",
      locations=cfg.allowed_output_locations,
      env_var=out_env,
  )
  rel = prefix[len(matched_out_prefix) :]
  user_segment = f"{auth.user_audit_hash(user)}/"
  if not rel.startswith(user_segment) or not rel.endswith(f"/{job_id}/"):
    raise config.ToolError(f"job {job_id!r} has no output location of its own")
  return bucket, prefix
