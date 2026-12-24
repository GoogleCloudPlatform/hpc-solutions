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

"""MCP tool implementations and JSON Schema definitions."""

from __future__ import annotations

import base64
import codecs
from collections.abc import Mapping
import json
import logging
import time
from typing import Any
import urllib.parse

from . import auth
from . import config
from . import confirm
from . import jobs

_MAX_JOB_LIST_PAGES = 10
_JOB_LIST_PAGE_SIZE = 100
_MAX_LIST_PAGES = 20
_MAX_LOG_PAGES = 5
_PAGINATION_DEADLINE_SECONDS = 60.0
_MAX_LOG_TEXT_CHARS = 2000
_CONNECTOR_READ_LIMIT_MIB = jobs.CONNECTOR_READ_LIMIT // (1024 * 1024)
# Cap serialized tool arguments comfortably below the 50 KiB platform
# permission-card request body parser limit across all tools and confirmation
# modes so large scripts, commands, or unknown keys cannot blank card fields.
MAX_TOOL_ARGS_BYTES = 44 * 1024

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}


def _has_binary_control_chars(text: str) -> bool:
  return any(
      (ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127 for ch in text
  )


def _effective_deadline(deadline: float | None) -> float:
  local = time.monotonic() + _PAGINATION_DEADLINE_SECONDS
  return local if deadline is None else min(local, deadline)


def tool_get(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Returns a status summary for one Cloud Batch job owned by `user`."""
  _check_args_size(args)
  _reject_unknown_args(args, frozenset({"job_id"}), "get_batch_job")
  job = jobs.owned_job(cfg, token, user, args.get("job_id"), deadline=deadline)
  summary = jobs.attach_next_step(jobs.summarize_job(job))
  hint = jobs.capacity_error_hint(
      job, cfg.region, allow_cancel=not cfg.read_only_tools
  )
  if hint:
    summary["error_hint"] = hint
    if summary.get("state") in ("QUEUED", "SCHEDULED"):
      if cfg.read_only_tools:
        summary["next_step"] = (
            "Job is blocked on quota or capacity (see error_hint). Stop"
            " polling and report error_hint to the user."
        )
      else:
        summary["next_step"] = (
            "Job is blocked on quota or capacity (see error_hint). Stop"
            " polling, report error_hint to the user, do not submit a"
            " duplicate job, and offer to cancel this job with"
            " cancel_batch_job."
        )
  return summary


def tool_list(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Lists recent Cloud Batch jobs created through this server by `user`."""
  _check_args_size(args)
  _reject_unknown_args(args, frozenset({"limit"}), "list_batch_jobs")
  limit = jobs.int_arg(args, "limit", 10, 1, 50)
  flt = (
      f'labels.created-via="{jobs.JOB_LABEL}"'
      f' AND labels.requested-by="{jobs.user_label(user)}"'
  )
  matched: list[dict[str, Any]] = []
  page: str | None = None
  seen_pages: set[str] = set()
  eff_deadline = _effective_deadline(deadline)
  for _ in range(_MAX_JOB_LIST_PAGES):
    if len(matched) >= limit:
      break
    remaining_time = eff_deadline - time.monotonic()
    if remaining_time <= 0:
      if page is None:
        raise config.ToolError("request time budget exceeded; try again")
      break
    params: dict[str, Any] = {
        "filter": flt,
        "pageSize": _JOB_LIST_PAGE_SIZE,
        "orderBy": "create_time desc",
    }
    if page:
      params["pageToken"] = page
    resp = jobs.google_request(
        "GET",
        f"{jobs.BATCH_API}/projects/{cfg.project}/locations/{cfg.region}/jobs"
        f"?{urllib.parse.urlencode(params)}",
        token,
        timeout=min(30.0, remaining_time),
    )
    raw_jobs = resp.get("jobs", [])
    if not isinstance(raw_jobs, list):
      raise config.ToolError("Cloud Batch jobs list returned a non-list 'jobs'")
    for job in raw_jobs:
      if isinstance(job, dict) and jobs.is_owned_by(job, user):
        matched.append(job)
    next_page = resp.get("nextPageToken")
    if (
        not isinstance(next_page, str)
        or not next_page
        or next_page in seen_pages
    ):
      page = None
      break
    seen_pages.add(next_page)
    page = next_page

  summaries = [jobs.summarize_job(job) for job in matched[:limit]]
  return {
      "jobs": [
          {
              key: summary[key]
              for key in (
                  "job_id",
                  "state",
                  "task_count",
                  "task_states",
                  "create_time",
                  "output_uri",
              )
          }
          for summary in summaries
      ],
      "truncated": bool(page) or len(matched) > limit,
  }


def tool_outputs(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Lists GCS objects written under one of `user`'s jobs' output prefix."""
  _check_args_size(args)
  _reject_unknown_args(args, frozenset({"job_id", "limit"}), "list_job_outputs")
  limit = jobs.int_arg(args, "limit", 200, 1, 1000)
  eff_deadline = _effective_deadline(deadline)
  bucket, prefix = jobs.job_output_location(
      cfg, token, user, args.get("job_id"), deadline=eff_deadline
  )
  objects: list[dict[str, Any]] = []
  page: str | None = None
  seen_pages: set[str] = set()
  for _ in range(_MAX_LIST_PAGES):
    if len(objects) >= limit:
      break
    remaining_time = eff_deadline - time.monotonic()
    if remaining_time <= 0:
      if page is None:
        raise config.ToolError("request time budget exceeded; try again")
      break
    params: dict[str, Any] = {
        "prefix": prefix,
        "maxResults": min(1000, limit - len(objects)),
        "fields": "items(name,size,updated),nextPageToken",
    }
    if page:
      params["pageToken"] = page
    resp = jobs.google_request(
        "GET",
        f"{jobs.STORAGE_API}/b/{bucket}/o?{urllib.parse.urlencode(params)}",
        token,
        timeout=min(30.0, remaining_time),
    )
    items = resp.get("items", [])
    if not isinstance(items, list):
      raise config.ToolError("Cloud Storage listing returned non-list 'items'")
    objects.extend(item for item in items if isinstance(item, dict))
    next_page = resp.get("nextPageToken")
    if (
        not isinstance(next_page, str)
        or not next_page
        or next_page in seen_pages
    ):
      page = None
      break
    seen_pages.add(next_page)
    page = next_page

  out: list[dict[str, Any]] = []
  too_big: list[str] = []
  for item in objects[:limit]:
    name = item.get("name")
    if not isinstance(name, str) or not name:
      raise config.ToolError("Cloud Storage listing item missing 'name'")
    try:
      raw_size = item.get("size", 0)
      if isinstance(raw_size, bool):
        raise ValueError("bool size")
      size = int(raw_size)
      if size < 0:
        raise ValueError("negative size")
    except (TypeError, ValueError, OverflowError):
      raise config.ToolError(
          "Cloud Storage listing item has invalid 'size'"
      ) from None
    fetchable = size <= jobs.CONNECTOR_READ_LIMIT
    entry: dict[str, Any] = {
        "uri": f"gs://{bucket}/{name}",
        "size_bytes": size,
        "updated": item.get("updated"),
        "fetchable_with_gcs_connector": fetchable,
    }
    if fetchable:
      entry["read_object"] = {
          "bucketName": bucket,
          "objectName": name,
      }
    else:
      too_big.append(entry["uri"])
    out.append(entry)

  result: dict[str, Any] = {
      "output_uri": f"gs://{bucket}/{prefix}",
      "objects": out,
      "truncated": bool(page) or len(objects) > limit,
  }
  if too_big:
    result["warning"] = (
        f"{len(too_big)} object(s) exceed {_CONNECTOR_READ_LIMIT_MIB} MiB,"
        " which the Cloud Storage connector's read_object refuses. Keep them in"
        " the bucket, or have the job split them into parts of at most"
        f" {_CONNECTOR_READ_LIMIT_MIB} MiB."
    )
  return result


def tool_read(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Reads up to `max_bytes` from an object under `user`'s job output prefix."""
  _check_args_size(args)
  _reject_unknown_args(
      args, frozenset({"job_id", "uri", "max_bytes"}), "read_output_text"
  )
  bucket, name = jobs.parse_gcs_object_uri(args.get("uri"), "uri")
  limit = jobs.int_arg(args, "max_bytes", 64 * 1024, 1, jobs.MAX_INLINE_READ)
  out_bucket, out_prefix = jobs.job_output_location(
      cfg, token, user, args.get("job_id"), deadline=deadline
  )
  if bucket != out_bucket or not name.startswith(out_prefix):
    raise config.ToolError(
        "uri must be an object under the job's output location"
        f" gs://{out_bucket}/{out_prefix}"
    )
  quoted = urllib.parse.quote(name, safe="")
  meta = jobs.google_request(
      "GET",
      f"{jobs.STORAGE_API}/b/{bucket}/o/{quoted}?fields=size",
      token,
      timeout=jobs.remaining_timeout(deadline),
  )
  try:
    raw_size = meta.get("size", 0)
    if isinstance(raw_size, bool):
      raise ValueError("bool size")
    size = int(raw_size)
    if size < 0:
      raise ValueError("negative size")
  except (TypeError, ValueError, OverflowError):
    raise config.ToolError(
        "Cloud Storage metadata returned invalid 'size'"
    ) from None
  # A Range request on an empty object fails with HTTP 416. Read limit + 1
  # bytes so truncation is still detected when GCS decompressively transcodes
  # gzip objects or an object grows after the metadata check.
  raw = (
      jobs.google_get_bytes(
          f"{jobs.STORAGE_API}/b/{bucket}/o/{quoted}?alt=media",
          token,
          limit + 1,
          timeout=jobs.remaining_timeout(deadline),
      )
      if size
      else b""
  )
  truncated = len(raw) > limit or len(raw) < size
  data = raw[:limit]
  try:
    if truncated:
      # Incremental decode drops only an incomplete trailing multi-byte UTF-8
      # sequence rather than turning valid truncated text into base64.
      text = codecs.getincrementaldecoder("utf-8")().decode(data, final=False)
    else:
      text = data.decode("utf-8")
    if _has_binary_control_chars(text):
      # Fall back to base64 for NUL/control-heavy binary payloads so JSON
      # serialization cannot blow up with 6x \u00XX escapes.
      text, encoding = base64.b64encode(data).decode("ascii"), "base64"
    else:
      encoding = "utf-8"
  except UnicodeDecodeError:
    text, encoding = base64.b64encode(data).decode("ascii"), "base64"
  return {
      "uri": f"gs://{bucket}/{name}",
      "size_bytes": size,
      "returned_bytes": len(data),
      "truncated": truncated,
      "encoding": encoding,
      "content": text,
  }


def tool_logs(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Reads task logs from Cloud Logging for a Cloud Batch job owned by user."""
  _check_args_size(args)
  _reject_unknown_args(
      args,
      frozenset({"job_id", "task_index", "errors_only", "limit"}),
      "get_job_logs",
  )
  limit = jobs.int_arg(args, "limit", 50, 1, 200)
  task_index: int | None = None
  raw_task_index = args.get("task_index")
  if raw_task_index is not None:
    if (
        isinstance(raw_task_index, bool)
        or not isinstance(raw_task_index, int)
        or raw_task_index < 0
    ):
      raise config.ToolError("task_index must be a non-negative integer")
    task_index = raw_task_index
  raw_errors_only = args.get("errors_only")
  errors_only = False if raw_errors_only is None else raw_errors_only
  if not isinstance(errors_only, bool):
    raise config.ToolError("errors_only must be true or false")

  eff_deadline = _effective_deadline(deadline)
  job_id = args.get("job_id")
  job = jobs.owned_job(cfg, token, user, job_id, deadline=eff_deadline)
  if task_index is not None:
    task_count = jobs.summarize_job(job)["task_count"]
    if task_count <= 0 or task_index >= task_count:
      raise config.ToolError(
          f"task_index must be between 0 and {max(task_count - 1, 0)},"
          f" got {task_index}"
      )
  uid = jobs.valid_job_uid(job, str(job_id))
  task_prefix = f"{uid}-group0-"
  expected_task_id = (
      f"{task_prefix}{task_index}" if task_index is not None else None
  )
  flt = (
      f'logName="projects/{cfg.project}/logs/batch_task_logs"'
      f' AND labels.job_uid="{uid}"'
  )
  create_time = jobs.valid_timestamp(job.get("createTime"))
  if create_time:
    flt += f' AND timestamp>="{create_time}"'
  if expected_task_id is not None:
    flt += f' AND labels.task_id="{expected_task_id}"'
  if errors_only:
    flt += " AND severity>=ERROR"

  raw_entries: list[dict[str, Any]] = []
  page_token: str | None = None
  seen_pages: set[str] = set()
  for _ in range(_MAX_LOG_PAGES):
    remaining = limit - len(raw_entries)
    if remaining <= 0:
      break
    remaining_time = eff_deadline - time.monotonic()
    if remaining_time <= 0:
      if page_token is None:
        raise config.ToolError("request time budget exceeded; try again")
      break
    body: dict[str, Any] = {
        "resourceNames": [f"projects/{cfg.project}"],
        "filter": flt,
        "orderBy": "timestamp desc",
        "pageSize": remaining,
    }
    if page_token:
      body["pageToken"] = page_token
    resp = jobs.google_request(
        "POST",
        f"{jobs.LOGGING_API}/entries:list",
        token,
        body,
        timeout=min(30.0, remaining_time),
    )
    page_entries = resp.get("entries", [])
    if not isinstance(page_entries, list):
      raise config.ToolError("Cloud Logging returned a non-list 'entries'")
    for entry in page_entries:
      if not isinstance(entry, dict):
        continue
      labels = entry.get("labels")
      task_id = labels.get("task_id") if isinstance(labels, dict) else None
      if not isinstance(task_id, str) or not task_id.startswith(task_prefix):
        continue
      if expected_task_id is not None and task_id != expected_task_id:
        continue
      raw_entries.append(entry)
    next_page = resp.get("nextPageToken")
    if (
        not isinstance(next_page, str)
        or not next_page
        or next_page in seen_pages
    ):
      break
    seen_pages.add(next_page)
    page_token = next_page

  lines = []
  for entry in raw_entries[:limit]:
    labels = entry.get("labels")
    task_id = labels.get("task_id", "") if isinstance(labels, dict) else ""
    task = task_id.rsplit("-", 1)[-1] if isinstance(task_id, str) else ""
    text_payload = entry.get("textPayload")
    if isinstance(text_payload, str) and text_payload:
      text = text_payload
    elif "jsonPayload" in entry and entry["jsonPayload"] is not None:
      text = json.dumps(entry["jsonPayload"])
    else:
      text = ""
    lines.append({
        "time": entry.get("timestamp"),
        "task": task,
        "severity": entry.get("severity"),
        "text": text[:_MAX_LOG_TEXT_CHARS],
    })
  return {"job_id": job_id, "entries": list(reversed(lines))}


def _check_input_uri(
    token: str, args: Mapping[str, Any], deadline: float | None = None
) -> None:
  raw_input = args.get("input_uri")
  if raw_input is not None and not isinstance(raw_input, str):
    raise config.ToolError("input_uri must be a string")
  if not raw_input:
    return
  bucket, prefix = config.parse_gcs_prefix(raw_input, "input_uri")
  query = urllib.parse.urlencode(
      {"prefix": prefix, "maxResults": 1, "fields": "items/name"}
  )
  found = jobs.google_request(
      "GET",
      f"{jobs.STORAGE_API}/b/{bucket}/o?{query}",
      token,
      timeout=jobs.remaining_timeout(deadline),
  )
  if not found.get("items"):
    raise config.ToolError(f"input_uri gs://{bucket}/{prefix} has no objects")


def _validate_id_args(args: Mapping[str, Any]) -> bool:
  """Validates optional `job_id`/`pilot_job_id` types; returns has job_id."""
  raw_job_id = args.get("job_id")
  if raw_job_id is not None and not isinstance(raw_job_id, str):
    raise config.ToolError("job_id must be a string")
  raw_pilot_id = args.get("pilot_job_id")
  if raw_pilot_id is not None and not isinstance(raw_pilot_id, str):
    raise config.ToolError("pilot_job_id must be a string")
  return bool(raw_job_id)


def _reject_unknown_args(
    args: Mapping[str, Any], allowed: frozenset[str], tool_name: str
) -> None:
  unknown = sorted(key for key in args if key not in allowed)
  if unknown:
    shown = ", ".join(repr(key) for key in unknown[:5])
    raise config.ToolError(f"{tool_name}: unexpected argument(s): {shown}")


def _check_args_size(args: Mapping[str, Any]) -> None:
  """Rejects oversized tool arguments that could blank the permission card."""
  try:
    size = len(
        json.dumps(
            args, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    )
  except (TypeError, ValueError, RecursionError):
    raise config.ToolError("invalid tool arguments") from None
  if size > MAX_TOOL_ARGS_BYTES:
    raise config.ToolError(
        "this server limits serialized job arguments to"
        f" {MAX_TOOL_ARGS_BYTES} bytes so the permission card can"
        " display all fields; store large scripts or inputs in Cloud Storage"
        " instead"
    )


def tool_preview(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Validates a platform-mode job and returns preview, card fields, token."""
  # Check size before unknown-argument checks so oversized keys cannot be echoed
  # back, and reject unknown arguments so extra keys cannot displace card rows.
  _check_args_size(args)
  _reject_unknown_args(
      args, frozenset(_submit_job_properties(cfg)), "preview_batch_job"
  )
  has_explicit_job_id = _validate_id_args(args)
  parts = confirm.new_token_parts()
  default_job_id = (
      None if has_explicit_job_id else confirm.job_id_from_parts(*parts)
  )
  job_id, job = jobs.build_job(cfg, args, user, default_job_id=default_job_id)
  _check_input_uri(token, args, deadline=deadline)
  summary, extra = confirm.build_preview_summary(
      cfg, token, user, job_id, args, job, deadline=deadline
  )
  ceiling = summary.get("estimated_max_cost_usd")
  # Defensive: Config.from_env already requires priced MACHINE_TYPES in
  # platform mode, so this only trips if Config is constructed directly.
  if ceiling is None:
    raise config.ToolError(
        "cannot compute estimated_max_cost_usd for this machine type in"
        " platform confirmation mode"
    )
  runnable = job["taskGroups"][0]["taskSpec"]["runnables"][0]
  normalized_script = (
      runnable["script"]["text"] if "script" in runnable else None
  )
  card_fields = confirm.build_card_fields(
      summary, script_text=normalized_script
  )
  # The token covers the card fields too, so submit_batch_job only accepts the
  # values the server computed here.
  try:
    confirm_token = confirm.sign_confirmation_token(
        cfg,
        "submit_batch_job:platform",
        user,
        dict(args, **card_fields),
        parts,
    )
  except (TypeError, ValueError, RecursionError):
    raise config.ToolError("invalid tool arguments") from None
  _check_args_size(
      dict(
          args,
          **card_fields,
          confirmation_token=confirm_token,
          max_cost_usd=ceiling,
      )
  )
  cost_arg = f"max_cost_usd={ceiling}"
  lead = (
      "If you have not run a 1-task pilot yet, consider running one first and"
      " passing its job_id as pilot_job_id to preview_batch_job; otherwise show"
      if extra
      else "Show"
  )
  return {
      "status": "preview_ready",
      "action": "submit_batch_job",
      "summary": summary,
      "card_fields": card_fields,
      "confirmation_token": confirm_token,
      "expires_in_seconds": confirm.CONFIRMATION_TTL_SECONDS,
      "instructions": (
          f"{lead} the user this summary in chat, then immediately call"
          " submit_batch_job with the exact same job arguments plus"
          f" confirmation_token, {cost_arg} and every card_fields entry"
          " copied verbatim as a top-level argument (the permission card"
          " shows them). Do not wait for a separate chat 'yes'; the platform"
          " permission card is the user's approval."
      ),
  }


def tool_submit(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Validates, optionally confirms, and submits a Cloud Batch job."""
  provided = args.get("confirmation_token")

  if cfg.require_confirmation and cfg.confirmation_mode == "platform":
    _check_args_size(args)
    allowed = frozenset(_submit_job_properties(cfg)) | {
        "confirmation_token",
        "max_cost_usd",
        *confirm.CARD_FIELD_KEYS,
    }
    _reject_unknown_args(args, allowed, "submit_batch_job")
    confirmed = confirm.verify_confirmation_token(
        cfg, "submit_batch_job:platform", user, args, provided
    )
    if not confirmed:
      logging.warning(
          "confirmation rejected: tool=submit_batch_job mode=platform"
          " user_hash=%s reason=invalid_or_expired_token",
          auth.user_audit_hash(user),
      )
      raise config.ToolError(
          "submit_batch_job requires a valid confirmation_token from"
          " preview_batch_job matching these exact arguments, card_fields"
          " values and caller; call preview_batch_job first and pass its"
          " card_fields entries verbatim."
      )
    has_explicit_job_id = _validate_id_args(args)
    default_job_id = (
        None if has_explicit_job_id else confirm.confirmation_job_id(provided)
    )
    job_id, job = jobs.build_job(cfg, args, user, default_job_id=default_job_id)
    confirm.validate_max_cost_usd(cfg, job_id, args, job)
    _check_input_uri(token, args, deadline=deadline)
  else:
    _check_args_size(args)
    allowed = frozenset(_submit_job_properties(cfg))
    if cfg.require_confirmation:
      allowed |= {"confirmation_token"}
    _reject_unknown_args(args, allowed, "submit_batch_job")
    has_explicit_job_id = _validate_id_args(args)
    confirmed = cfg.require_confirmation and confirm.verify_confirmation_token(
        cfg, "submit_batch_job", user, args, provided
    )
    confirm_token: str | None = None
    default_job_id = None
    if cfg.require_confirmation and not confirmed:
      try:
        confirm_token = confirm.make_confirmation_token(
            cfg, "submit_batch_job", user, args
        )
      except (TypeError, ValueError, RecursionError):
        raise config.ToolError("invalid tool arguments") from None
      _check_args_size(dict(args, confirmation_token=confirm_token))
      if not has_explicit_job_id:
        default_job_id = confirm.confirmation_job_id(confirm_token)
    elif confirmed and not has_explicit_job_id:
      default_job_id = confirm.confirmation_job_id(provided)

    job_id, job = jobs.build_job(cfg, args, user, default_job_id=default_job_id)
    _check_input_uri(token, args, deadline=deadline)
    if confirm_token is not None:
      summary, extra = confirm.build_preview_summary(
          cfg, token, user, job_id, args, job, deadline=deadline
      )
      return confirm.confirmation_required(
          "submit_batch_job",
          summary,
          confirm_token,
          provided,
          extra_instruction=extra,
      )
  parent = f"projects/{cfg.project}/locations/{cfg.region}"
  try:
    created = jobs.google_request(
        "POST",
        f"{jobs.BATCH_API}/{parent}/jobs?jobId={job_id}",
        token,
        job,
        timeout=jobs.remaining_timeout(deadline),
    )
  except jobs.HttpToolError as e:
    if e.status == 409:
      if confirmed and not has_explicit_job_id:
        existing = jobs.owned_job(cfg, token, user, job_id, deadline=deadline)
        summary = jobs.summarize_job(existing)
        summary["note"] = (
            "Job already exists (idempotent retry); once SUCCEEDED, call"
            " list_job_outputs."
        )
        return jobs.attach_next_step(summary)
      raise config.ToolError(
          f"job_id {job_id!r} already exists; choose another job_id"
      ) from None
    if e.status == 429 or e.err_status == "RESOURCE_EXHAUSTED":
      raise config.ToolError(
          f"Quota or capacity exhausted in {cfg.region} (HTTP {e.status}). Do"
          " not retry automatically; ask the administrator to request quota in"
          f" {cfg.region} or try again later."
      ) from None
    raise
  summary = jobs.summarize_job(created)
  summary["note"] = "Job created; once SUCCEEDED, call list_job_outputs."
  return jobs.attach_next_step(summary)


def tool_cancel(
    cfg: config.Config,
    token: str,
    user: str,
    args: Mapping[str, Any],
    deadline: float | None = None,
) -> dict[str, Any]:
  """Cancels a Cloud Batch job owned by `user`, with optional confirmation."""
  _check_args_size(args)
  allowed_cancel = (
      frozenset({"job_id", "confirmation_token"})
      if cfg.require_confirmation and cfg.confirmation_mode == "chat"
      else frozenset({"job_id"})
  )
  _reject_unknown_args(args, allowed_cancel, "cancel_batch_job")
  job_id = args.get("job_id")
  job = jobs.owned_job(cfg, token, user, job_id, deadline=deadline)
  if cfg.require_confirmation and cfg.confirmation_mode == "chat":
    # Bind the cancel token to the immutable job uid as well as job_id so
    # deleting and recreating a job with the same id cannot reuse an old token.
    cancel_args = dict(args, job_uid=jobs.valid_job_uid(job, str(job_id)))
    provided = args.get("confirmation_token")
    if not confirm.verify_confirmation_token(
        cfg, "cancel_batch_job", user, cancel_args, provided
    ):
      job_summary = jobs.summarize_job(job)
      summary = {
          "job_id": job_summary["job_id"],
          "state": job_summary["state"],
          "create_time": job_summary["create_time"],
          "task_count": job_summary["task_count"],
          "task_states": job_summary["task_states"],
      }
      try:
        confirm_token = confirm.make_confirmation_token(
            cfg, "cancel_batch_job", user, cancel_args
        )
      except (TypeError, ValueError, RecursionError):
        raise config.ToolError("invalid tool arguments") from None
      return confirm.confirmation_required(
          "cancel_batch_job", summary, confirm_token, provided
      )
  resource_name = jobs.job_name(cfg, job_id)
  jobs.google_request(
      "POST",
      f"{jobs.BATCH_API}/{resource_name}:cancel",
      token,
      {},
      timeout=jobs.remaining_timeout(deadline),
  )
  return {
      "job_id": job_id,
      "result": (
          "cancel requested; get_batch_job shows CANCELLATION_IN_PROGRESS, then"
          " CANCELLED"
      ),
  }


def _submit_job_properties(cfg: config.Config) -> dict[str, Any]:
  default_run = min(1800, cfg.max_run_seconds)
  props: dict[str, Any] = {}
  if cfg.allow_scripts:
    props["script"] = dict(
        _STR,
        description="Bash script each task runs. Give this or container_image.",
    )
  if cfg.gpu_machine_types:
    task_desc = (
        f"Number of tasks (1-{cfg.max_tasks}; GPU jobs:"
        f" 1-{cfg.effective_max_gpu_tasks})."
    )
    par_desc = (
        f"Tasks running at once (1-{cfg.max_parallelism}; GPU jobs:"
        f" 1-{cfg.effective_max_gpu_parallelism}). Default: min(task_count,"
        " cap)."
    )
    machine_desc = (
        f"VM type. CPU: {', '.join(cfg.machine_types)}. GPU (container_image"
        f" required): {', '.join(cfg.gpu_machine_types)}. Default"
        f" {cfg.machine_types[0]}."
    )
  else:
    task_desc = f"Number of tasks (1-{cfg.max_tasks})."
    par_desc = (
        f"Tasks running at once (1-{cfg.max_parallelism}). Default:"
        f" min(task_count, {cfg.max_parallelism})."
    )
    machine_desc = (
        f"VM type, one of {', '.join(cfg.machine_types)} (default"
        f" {cfg.machine_types[0]})."
    )
  props.update({
      "container_image": dict(
          _STR,
          description=(
              "Container image to run instead of a script."
              if cfg.allow_scripts
              else "Allowlisted container image to run."
          ),
      ),
      "command": {
          "type": "array",
          "items": _STR,
          "description": (
              "Container command and arguments. For GPU jobs on"
              " Container-Optimized OS (GPU_VM_IMAGE=cos), must be non-empty"
              " and start with an executable (for example ['/bin/bash', '-c',"
              " '...'])."
              if cfg.gpu_machine_types and cfg.gpu_vm_image == "cos"
              else "Container command and arguments."
          ),
      },
      "task_count": dict(_INT, description=task_desc),
      "parallelism": dict(_INT, description=par_desc),
      "machine_type": dict(_STR, description=machine_desc),
      "spot": dict(
          _BOOL,
          description=(
              "Use Spot VMs (CPU default true; GPU jobs are standard/on-demand"
              " only and reject spot=true)."
              if cfg.gpu_machine_types
              else (
                  "Use Spot VMs (default true; cheaper, may be preempted and"
                  " retried)."
              )
          ),
      ),
      "max_run_seconds": dict(
          _INT,
          description=(
              f"Per-task time limit, 60-{cfg.max_run_seconds} (default"
              f" {default_run})."
          ),
      ),
      "max_retry_count": dict(
          _INT,
          description="Retries per failed task, 0-3 (default 1).",
      ),
      "input_uri": dict(
          _STR,
          description=(
              "Optional gs://bucket/prefix mounted read-only at $INPUT_DIR."
          ),
      ),
      "output_uri": dict(
          _STR,
          description=(
              "gs://bucket/prefix; outputs go under the allowed output root as"
              " <allowed_output_prefix><user_hash>/<subpath>/<job_id>/."
          ),
      ),
      "job_id": dict(
          _STR,
          description=(
              "Optional job id (lowercase, digits, hyphens). Default"
              " hpc-<time>-<rand>."
          ),
      ),
  })
  if cfg.gpu_machine_types:
    props["boot_disk_gb"] = dict(
        _INT,
        description=(
            "Optional boot disk size in GB for GPU jobs"
            f" ({config.GPU_MIN_BOOT_DISK_GB}-{config.GPU_MAX_BOOT_DISK_GB},"
            f" values below {config.GPU_MIN_BOOT_DISK_GB} are raised to"
            f" {config.GPU_MIN_BOOT_DISK_GB}, default"
            f" {config.GPU_MIN_BOOT_DISK_GB})."
        ),
    )
  if cfg.require_confirmation:
    props["pilot_job_id"] = dict(
        _STR,
        description=(
            "Optional job_id of a completed pilot job you ran; used to"
            " estimate runtime and cost in the confirmation summary."
        ),
    )
  return props


def _submit_task_env_doc(cfg: config.Config) -> str:
  lead = (
      "Runs task_count copies of a bash script (on Batch's default VM image) or"
      " of a container."
      if cfg.allow_scripts
      else "Runs task_count copies of an allowlisted container."
  )
  gpu_cap = (
      f" GPU jobs are capped at a ${cfg.max_gpu_cost_usd:.2f} USD VM-time cost"
      " ceiling (excludes driver/image setup time and disks)."
      if cfg.gpu_machine_types and cfg.max_gpu_cost_usd is not None
      else ""
  )
  return (
      f"{lead} Each task gets BATCH_TASK_INDEX (0-based) and BATCH_TASK_COUNT,"
      " INPUT_DIR (read-only mount of input_uri) and OUTPUT_DIR (writable mount"
      " under the allowed output root at"
      " <allowed_output_prefix><user_hash>/<subpath>/<job_id>/). Write results"
      f" under $OUTPUT_DIR, one file of at most {_CONNECTOR_READ_LIMIT_MIB} MiB"
      f" each so the Cloud Storage connector can fetch them.{gpu_cap}"
  )


def _no_ext_ip_doc(cfg: config.Config) -> str:
  if cfg.allow_external_ip:
    return ""
  return (
      " Job VMs have no external IP (no internet access unless Cloud NAT is"
      " configured; Cloud Storage, Cloud Logging, and *.pkg.dev / gcr.io"
      " work via Private Google Access)."
  )


def _preview_tool_spec(cfg: config.Config) -> tuple[str, dict[str, Any]]:
  props = _submit_job_properties(cfg)
  task_env_doc = _submit_task_env_doc(cfg)
  no_ext_ip = _no_ext_ip_doc(cfg)
  desc = (
      "Dry-run a Cloud Batch job without creating it: validates arguments,"
      " checks input_uri, computes the maximum cost ceiling (and runtime/cost"
      " estimates when pilot_job_id is given), and returns summary (including"
      " estimated_max_cost_usd), card_fields, and confirmation_token."
      f" {task_env_doc}{no_ext_ip} Call this before submit_batch_job; show the"
      " summary in chat and pass confirmation_token, max_cost_usd, and every"
      " card_fields entry verbatim to submit_batch_job."
  )
  required = (
      ["output_uri"] if cfg.allow_scripts else ["container_image", "output_uri"]
  )
  return desc, {
      "type": "object",
      "properties": props,
      "required": required,
      "additionalProperties": False,
  }


def _submit_tool_spec(cfg: config.Config) -> tuple[str, dict[str, Any]]:
  props = _submit_job_properties(cfg)
  task_env_doc = _submit_task_env_doc(cfg)
  no_ext_ip = _no_ext_ip_doc(cfg)
  required = (
      ["output_uri"] if cfg.allow_scripts else ["container_image", "output_uri"]
  )
  schema: dict[str, Any] = {
      "type": "object",
      "properties": props,
      "required": required,
      "additionalProperties": False,
  }
  if cfg.require_confirmation and cfg.confirmation_mode == "platform":
    props["confirmation_token"] = dict(
        _STR,
        description=(
            "Token returned by preview_batch_job for these exact job arguments"
            " and card_fields."
        ),
    )
    props["max_cost_usd"] = {
        "type": "number",
        "description": (
            "Maximum estimated cost in USD from preview_batch_job"
            " (summary.estimated_max_cost_usd)."
        ),
    }
    for key in confirm.CARD_FIELD_KEYS:
      props[key] = dict(
          _STR,
          description=(
              f"card_fields.{key} from preview_batch_job, copied verbatim;"
              " shown on the permission card."
          ),
      )
    schema["required"] = [
        *required,
        "confirmation_token",
        "max_cost_usd",
        *confirm.CARD_FIELD_KEYS,
    ]
    desc = (
        "Submit a parallel Cloud Batch job in the configured GCP project."
        f" {task_env_doc}{no_ext_ip} Always call preview_batch_job first (for"
        " multi-task jobs, run a 1-task pilot first and pass its job_id as"
        " pilot_job_id), show the preview summary in chat, then immediately"
        " call submit_batch_job with the exact same job arguments plus"
        " confirmation_token, max_cost_usd (>= estimated_max_cost_usd from"
        " preview_batch_job), and each card_fields entry from preview_batch_job"
        " as a top-level argument. Do not wait for a separate chat 'yes'; the"
        " platform permission card is the user's approval. Returns the job id"
        " (poll get_batch_job)."
    )
  elif cfg.require_confirmation and cfg.confirmation_mode == "chat":
    props["confirmation_token"] = dict(
        _STR,
        description=(
            "Token returned by the first call after validating the job. Omit on"
            " the first call; pass it only after the user has explicitly"
            " approved the summary in chat."
        ),
    )
    desc = (
        "Submit a parallel Cloud Batch job in the configured GCP project."
        f" {task_env_doc}{no_ext_ip} Two-step confirmation: omit"
        " confirmation_token on the first call to validate and receive a"
        " summary and confirmation_token; show the summary to the user in chat"
        " and re-call with confirmation_token only after their explicit"
        " approval. Returns the job id (poll get_batch_job)."
    )
  else:
    desc = (
        "Submit a parallel Cloud Batch job in the configured GCP project."
        f" {task_env_doc}{no_ext_ip} Returns the job id (poll"
        " get_batch_job)."
    )
  return desc, schema


def _cancel_tool_spec(cfg: config.Config) -> tuple[str, dict[str, Any]]:
  if cfg.require_confirmation and cfg.confirmation_mode == "platform":
    return (
        (
            "Cancel a running or queued Batch job in a single call (the"
            " platform permission card is the user's approval). Finished"
            " tasks' outputs stay in the bucket."
        ),
        {
            "type": "object",
            "properties": {"job_id": _STR},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    )
  if cfg.require_confirmation and cfg.confirmation_mode == "chat":
    return (
        (
            "Cancel a running or queued Batch job. Finished tasks' outputs stay"
            " in the bucket. Two-step confirmation: omit confirmation_token on"
            " the first call to receive the job summary and confirmation_token;"
            " ask the user in chat and re-call with confirmation_token only"
            " after their explicit approval."
        ),
        {
            "type": "object",
            "properties": {
                "job_id": _STR,
                "confirmation_token": dict(
                    _STR,
                    description=(
                        "Token returned by the first call. Omit on the first"
                        " call; pass it only after the user has explicitly"
                        " approved cancelling this job in chat."
                    ),
                ),
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    )
  return (
      (
          "Cancel a running or queued Batch job. Finished tasks' outputs stay"
          " in the bucket."
      ),
      {
          "type": "object",
          "properties": {"job_id": _STR},
          "required": ["job_id"],
          "additionalProperties": False,
      },
  )


TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "preview_batch_job",
        "fn": tool_preview,
        "read_only": True,
        "destructive": False,
        "platform_only": True,
        "spec_fn": _preview_tool_spec,
    },
    {
        "name": "submit_batch_job",
        "fn": tool_submit,
        "read_only": False,
        "destructive": True,
        "spec_fn": _submit_tool_spec,
    },
    {
        "name": "get_batch_job",
        "fn": tool_get,
        "read_only": True,
        "destructive": False,
        "description": (
            "Get a Batch job's state (QUEUED, SCHEDULED, RUNNING, SUCCEEDED,"
            " FAILED, ...), per-state task counts, recent events and its"
            " output_uri. While the state is non-terminal (QUEUED, SCHEDULED,"
            " RUNNING, CANCELLATION_IN_PROGRESS), keep calling get_batch_job"
            " every 15-30 s until it reaches SUCCEEDED, FAILED or CANCELLED"
            " before reporting to the user."
        ),
        "schema": {
            "type": "object",
            "properties": {"job_id": _STR},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_batch_jobs",
        "fn": tool_list,
        "read_only": True,
        "destructive": False,
        "description": (
            "List your recent Batch jobs created through this server, newest"
            " first."
        ),
        "schema": {
            "type": "object",
            "properties": {"limit": _INT},
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_batch_job",
        "fn": tool_cancel,
        "read_only": False,
        "destructive": True,
        "spec_fn": _cancel_tool_spec,
    },
    {
        "name": "list_job_outputs",
        "fn": tool_outputs,
        "read_only": True,
        "destructive": False,
        "description": (
            "List the objects one of your jobs wrote, with sizes. Marks which"
            " ones the Cloud Storage connector can fetch"
            f" (<= {_CONNECTOR_READ_LIMIT_MIB} MiB) and gives the Cloud Storage"
            " connector read_object arguments (bucketName, objectName) for"
            " each."
        ),
        "schema": {
            "type": "object",
            "properties": {"job_id": _STR, "limit": _INT},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_output_text",
        "fn": tool_read,
        "read_only": True,
        "destructive": False,
        "description": (
            "Return the first bytes (default 64 KiB, at most 512 KiB) of one"
            " object one of your jobs wrote, inline: give the job_id and the"
            " object's uri from list_job_outputs. For small summaries; use the"
            " Cloud Storage connector for whole files."
        ),
        "schema": {
            "type": "object",
            "properties": {"job_id": _STR, "uri": _STR, "max_bytes": _INT},
            "required": ["job_id", "uri"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_job_logs",
        "fn": tool_logs,
        "read_only": True,
        "destructive": False,
        "description": (
            "Read a job's task logs (stdout/stderr) from Cloud Logging,"
            " optionally for one task_index or errors only."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "job_id": _STR,
                "task_index": _INT,
                "errors_only": _BOOL,
                "limit": _INT,
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
)

TOOLS_BY_NAME: dict[str, dict[str, Any]] = {
    tool["name"]: tool for tool in TOOLS
}


def write_tools_disabled(cfg: config.Config) -> bool:
  """Returns whether write tools are hidden/disabled for `cfg`."""
  return cfg.read_only_tools


def enabled_tools(cfg: config.Config) -> list[dict[str, Any]]:
  """Returns the list of tools enabled by `cfg`."""
  hide_writes = write_tools_disabled(cfg)
  platform_mode = (
      not hide_writes
      and cfg.require_confirmation
      and cfg.confirmation_mode == "platform"
  )
  return [
      tool
      for tool in TOOLS
      if (not tool.get("platform_only") or platform_mode)
      and (tool["read_only"] or not hide_writes)
  ]


def _tool_spec(cfg: config.Config, tool: Mapping[str, Any]) -> dict[str, Any]:
  spec_fn = tool.get("spec_fn")
  if spec_fn is not None:
    desc, schema = spec_fn(cfg)
  else:
    desc, schema = tool["description"], tool["schema"]
  return {
      "name": tool["name"],
      "description": desc,
      "inputSchema": schema,
      "annotations": {
          "readOnlyHint": tool["read_only"],
          "destructiveHint": tool["destructive"],
      },
  }


def tools_list_result(cfg: config.Config) -> dict[str, Any]:
  """Returns the MCP `tools/list` response payload for `cfg`."""
  return {"tools": [_tool_spec(cfg, tool) for tool in enabled_tools(cfg)]}
