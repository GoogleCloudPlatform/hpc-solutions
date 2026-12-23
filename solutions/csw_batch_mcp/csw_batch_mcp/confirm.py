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

"""Stateless HMAC confirmation tokens and job summaries for write tools."""

from __future__ import annotations

from collections.abc import Mapping
import datetime
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
from typing import Any

from . import config
from . import jobs

CONFIRMATION_TTL_SECONDS = 900
SCRIPT_PREVIEW_LINES = 20
SCRIPT_PREVIEW_MAX_CHARS = 4096

# Platform-mode submit_batch_job arguments that restate key job fields on the
# Gemini Enterprise permission card. The card displays only the first 8
# arguments sorted by raw key and hides the rest as additional fields;
# capitalized keys sort before every lowercase key, and write tools reject
# unknown arguments in every mode so these 8 entries are the exact rows shown.
# preview_batch_job computes them and binds them in the confirmation_token HMAC
# so the card cannot display values other than the server's. Keep at most 8
# entries.
CARD_FIELD_KEYS: tuple[str, ...] = (
    "Estimate",
    "Input",
    "Machine",
    "MaxCost",
    "Output",
    "Program",
    "Tasks",
    "TimeLimit",
)
_CARD_VALUE_MAX_BYTES = 110
_SAFE_SHEBANG_RE = re.compile(
    r"^#!\s*(?:/usr/bin/env\s+(?:ba)?sh|/(?:usr/)?bin/(?:ba)?sh)$"
)

_DURATION_RE = re.compile(r"([0-9]{1,12}(?:\.[0-9]{1,9})?)s")

_CONFIRMATION_TOKEN_RE = re.compile(
    r"^([1-9][0-9]{0,11})\.([0-9a-f]{8})\.([0-9a-f]{64})$"
)
_CONFIRMATION_IGNORED_ARGS = frozenset({"confirmation_token", "max_cost_usd"})


def _confirmation_mac(
    cfg: config.Config,
    tool_name: str,
    user: str,
    args: Mapping[str, Any],
    expires: int,
    nonce: str,
) -> str:
  clean_args = {
      k: v for k, v in args.items() if k not in _CONFIRMATION_IGNORED_ARGS
  }
  cfg_scope = [
      cfg.project,
      cfg.region,
      cfg.job_service_account,
      cfg.allow_external_ip,
      cfg.network,
      cfg.subnetwork,
      cfg.machine_types[0],
      cfg.max_parallelism,
      cfg.max_run_seconds,
      cfg.allow_scripts,
      [list(loc) for loc in cfg.allowed_output_locations],
  ]
  if cfg.gpu_machine_types:
    cfg_scope.extend([cfg.max_gpu_parallelism, cfg.gpu_vm_image])
  payload = json.dumps(
      [cfg_scope, tool_name, user.lower(), clean_args, expires, nonce],
      sort_keys=True,
      separators=(",", ":"),
      allow_nan=False,
  ).encode("utf-8")
  return hmac.new(cfg.confirmation_key, payload, hashlib.sha256).hexdigest()


def new_token_parts(now: float | None = None) -> tuple[int, str]:
  """Returns `(expires_epoch, nonce)` for a new 15-minute confirmation token.

  Uses wall-clock Unix epoch seconds (`time.time`) intentionally because tokens
  are verified statelessly across Cloud Run container instances.
  """
  epoch = time.time() if now is None else now
  return int(epoch) + CONFIRMATION_TTL_SECONDS, secrets.token_hex(4)


def sign_confirmation_token(
    cfg: config.Config,
    tool_name: str,
    user: str,
    args: Mapping[str, Any],
    parts: tuple[int, str],
) -> str:
  """Signs a confirmation token from pre-generated `(expires, nonce)` parts."""
  expires, nonce = parts
  mac = _confirmation_mac(cfg, tool_name, user, args, expires, nonce)
  return f"{expires}.{nonce}.{mac}"


def make_confirmation_token(
    cfg: config.Config,
    tool_name: str,
    user: str,
    args: Mapping[str, Any],
    now: float | None = None,
) -> str:
  """Issues a 15-minute stateless HMAC token bound to deployment, user, args."""
  return sign_confirmation_token(
      cfg, tool_name, user, args, new_token_parts(now)
  )


def job_id_from_parts(expires: int, nonce: str) -> str | None:
  """Derives a deterministic Batch `job_id` from `(expires, nonce)`."""
  issued = max(0, expires - CONFIRMATION_TTL_SECONDS)
  try:
    issued_utc = datetime.datetime.fromtimestamp(issued, datetime.timezone.utc)
  except (ValueError, OverflowError, OSError):
    return None
  return f"hpc-{issued_utc:%Y%m%d-%H%M%S}-{nonce}"


def confirmation_job_id(token: Any) -> str | None:
  """Derives a deterministic Batch `job_id` from a confirmation token."""
  if not isinstance(token, str):
    return None
  match = _CONFIRMATION_TOKEN_RE.fullmatch(token)
  if not match:
    return None
  return job_id_from_parts(int(match.group(1)), match.group(2))


def verify_confirmation_token(
    cfg: config.Config,
    tool_name: str,
    user: str,
    args: Mapping[str, Any],
    token: Any,
    now: float | None = None,
) -> bool:
  """Verifies a confirmation token in constant time against caller and args."""
  if not isinstance(token, str):
    return False
  match = _CONFIRMATION_TOKEN_RE.fullmatch(token)
  if not match:
    return False
  expires = int(match.group(1))
  nonce = match.group(2)
  mac = match.group(3)
  epoch = time.time() if now is None else now
  if expires < epoch:
    return False
  try:
    expected = _confirmation_mac(cfg, tool_name, user, args, expires, nonce)
  except (TypeError, ValueError, RecursionError):
    return False
  return hmac.compare_digest(mac, expected)


def format_usd(amount: float) -> str:
  """Formats a non-negative USD estimate for human display."""
  return "< $0.01" if amount < 0.01 else f"${amount:.2f}"


def card_usd(amount: float) -> str:
  """Formats USD without `<` (permission cards escape `<` as a backslash)."""
  return "under $0.01" if amount < 0.01 else f"${amount:.2f}"


def parse_duration_seconds(value: Any) -> float | None:
  """Parses a protobuf JSON duration string (e.g. `'12.5s'`) into seconds."""
  if not isinstance(value, str):
    return None
  match = _DURATION_RE.fullmatch(value.strip())
  if not match:
    return None
  seconds = float(match.group(1))
  return seconds if math.isfinite(seconds) and seconds > 0 else None


def submit_confirmation_summary(
    cfg: config.Config, job_id: str, job: Mapping[str, Any]
) -> dict[str, Any]:
  """Builds the user-facing confirmation summary for a `submit_batch_job`."""
  group = job["taskGroups"][0]
  spec = group["taskSpec"]
  env = spec["environment"]["variables"]
  policy = job["allocationPolicy"]["instances"][0]["policy"]
  machine_type = policy["machineType"]
  spot = policy["provisioningModel"] == "SPOT"
  task_count = int(group["taskCount"])
  parallelism = int(group["parallelism"])
  run_seconds = int(spec["maxRunDuration"].rstrip("s"))
  retries = int(spec["maxRetryCount"])
  summary: dict[str, Any] = {
      "project": cfg.project,
      "region": cfg.region,
      "job_id": job_id,
      "machine_type": machine_type,
      "provisioning_model": policy["provisioningModel"],
      "task_count": task_count,
      "parallelism": parallelism,
      "max_run_seconds": run_seconds,
      "max_retry_count": retries,
      "input_uri": env.get("INPUT_URI"),
      "output_uri": env["OUTPUT_URI"],
      "job_service_account": cfg.job_service_account,
      "external_ip": cfg.allow_external_ip,
  }
  gpu_shape = config.GPU_SHAPES.get(machine_type)
  if gpu_shape is not None:
    summary["gpu"] = {
        "type": gpu_shape.accelerator_type,
        "count": gpu_shape.accelerator_count,
        "display_name": gpu_shape.display_name,
    }
    boot_disk = policy.get("bootDisk")
    if isinstance(boot_disk, dict) and boot_disk.get("sizeGb"):
      summary["boot_disk_gb"] = int(boot_disk["sizeGb"])
  runnable = spec["runnables"][0]
  if "script" in runnable:
    script_text = runnable["script"]["text"]
    lines = script_text.split("\n")
    preview = "\n".join(lines[:SCRIPT_PREVIEW_LINES])
    truncated = len(lines) > SCRIPT_PREVIEW_LINES
    if len(preview) > SCRIPT_PREVIEW_MAX_CHARS:
      preview = preview[:SCRIPT_PREVIEW_MAX_CHARS]
      truncated = True
    summary["script_preview"] = preview
    summary["script_sha256"] = hashlib.sha256(
        script_text.encode("utf-8")
    ).hexdigest()
    if truncated:
      summary["script_truncated"] = True
      summary["script_total_lines"] = len(lines)
      summary["script_preview_warning"] = (
          "Script preview is truncated; review the full script before"
          " approving."
      )
  else:
    container = runnable["container"]
    image_uri = container["imageUri"]
    commands = container.get("commands", [])
    summary["container_image"] = image_uri
    summary["command"] = commands
    summary["program_sha256"] = _container_program_sha256(image_uri, commands)
  rate = config.effective_hourly_rate(machine_type, spot, region=cfg.region)
  ceiling = config.estimate_max_cost_usd(
      machine_type, spot, task_count, run_seconds, retries, region=cfg.region
  )
  if rate is not None and ceiling is not None:
    if gpu_shape is not None:
      mult = config.gpu_region_multiplier(cfg.region)
      region_note = (
          f"us-central1, as of {config.PRICES_AS_OF}"
          if cfg.region == "us-central1"
          else (
              f"us-central1 x {mult:g} regional factor for {cfg.region},"
              f" as of {config.PRICES_AS_OF}"
          )
      )
    else:
      region_note = (
          "us-central1"
          if cfg.region == "us-central1"
          else f"us-central1 approximation for {cfg.region}"
      )
    spot_note = "; Spot prices vary" if spot else ""
    summary["estimated_max_cost_usd"] = ceiling
    summary["estimated_max_cost_display"] = format_usd(ceiling)
    summary["cost_note"] = (
        f"estimate, list prices ({region_note}{spot_note}; VM time only,"
        " excludes boot time, 1-min minimum, disks and network);"
        f" {task_count} task(s) x {run_seconds}s x ${rate:.3f}/VM-hr x"
        f" {1 + retries} max attempt(s)"
    )
  else:
    summary["cost_note"] = (
        f"no list price for {machine_type}; cost not estimated"
    )
  return summary


def apply_pilot_estimate(
    cfg: config.Config,
    summary: dict[str, Any],
    pilot_job_id: str,
    pilot_job: Mapping[str, Any],
) -> None:
  """Adds pilot-based cost and wall-time estimates to a submit summary."""
  pilot = jobs.summarize_job(pilot_job)
  state = pilot.get("state")
  if state != "SUCCEEDED":
    summary["pilot"] = {
        "job_id": pilot_job_id,
        "state": state,
        "usable": False,
        "reason": (
            f"pilot job {pilot_job_id!r} is in state {state or 'UNKNOWN'}, not"
            " SUCCEEDED; cannot estimate cost from it"
        ),
    }
    return
  run_seconds = parse_duration_seconds(pilot.get("run_duration"))
  pilot_tasks = pilot.get("task_count", 0)
  if run_seconds is None or pilot_tasks <= 0:
    summary["pilot"] = {
        "job_id": pilot_job_id,
        "state": state,
        "usable": False,
        "reason": (
            f"pilot job {pilot_job_id!r} has no valid runDuration or task"
            " count; cannot estimate cost from it"
        ),
    }
    return
  raw_parallelism = pilot.get("parallelism", 0)
  pilot_parallelism = raw_parallelism if raw_parallelism > 0 else pilot_tasks
  pilot_waves = math.ceil(pilot_tasks / min(pilot_parallelism, pilot_tasks))
  per_task_seconds = run_seconds / pilot_waves
  pilot_machine = pilot.get("machine_type")
  pilot_prov = pilot.get("provisioning_model")
  summary["pilot"] = {
      "job_id": pilot_job_id,
      "machine_type": pilot_machine,
      "provisioning_model": pilot_prov,
      "task_count": pilot_tasks,
      "run_seconds": round(run_seconds, 2),
      "per_task_seconds": round(per_task_seconds, 2),
      "input_uri": pilot.get("input_uri"),
  }
  waves = math.ceil(summary["task_count"] / summary["parallelism"])
  summary["estimated_wall_time_seconds"] = round(waves * per_task_seconds, 2)
  spot = summary["provisioning_model"] == "SPOT"
  rate = config.effective_hourly_rate(
      summary["machine_type"], spot, region=cfg.region
  )
  per_task_label = f"{round(per_task_seconds, 2):g}"
  caveats = [
      "VM runtime only; excludes boot time, 1-min minimum, disks and network"
  ]
  if pilot_prov == "SPOT":
    caveats.append("may include retry gaps on Spot pilots")
  note = (
      f"from pilot {pilot_job_id}: {per_task_label}s per task on"
      f" {pilot_machine or 'unknown machine'}; assumes each task does the same"
      f" work as the pilot ({'; '.join(caveats)})"
  )
  if rate is not None:
    est_cost = summary["task_count"] * (per_task_seconds / 3600.0) * rate
    summary["estimated_cost_usd"] = round(est_cost, 4)
    summary["estimated_cost_display"] = format_usd(est_cost)
    note += "; list prices, Spot prices vary" if spot else "; list prices"
    if cfg.region != "us-central1":
      if config.is_gpu_machine_type(summary["machine_type"]):
        mult = config.gpu_region_multiplier(cfg.region)
        note += f" (us-central1 x {mult:g} regional factor for {cfg.region})"
      else:
        note += f" (us-central1 approximation for {cfg.region})"
  summary["estimate_note"] = note
  warnings = []
  if per_task_seconds > summary["max_run_seconds"]:
    warnings.append(
        f"pilot took {per_task_label}s per task, exceeding"
        f" max_run_seconds={summary['max_run_seconds']}; tasks will likely time"
        " out — raise max_run_seconds"
    )
  if pilot_machine and pilot_machine != summary["machine_type"]:
    warnings.append(
        f"pilot ran on {pilot_machine}, requested {summary['machine_type']};"
        " per-task runtime may differ"
    )
  if pilot_prov and pilot_prov != summary["provisioning_model"]:
    warnings.append(
        f"pilot used {pilot_prov} provisioning, requested"
        f" {summary['provisioning_model']}; Spot preemption or retries may"
        " differ"
    )
  if warnings:
    summary["warnings"] = warnings


def build_preview_summary(
    cfg: config.Config,
    token: str,
    user: str,
    job_id: str,
    args: Mapping[str, Any],
    job: Mapping[str, Any],
    deadline: float | None = None,
) -> tuple[dict[str, Any], str]:
  """Builds a submit summary with optional pilot-based runtime/cost estimate."""
  summary = submit_confirmation_summary(cfg, job_id, job)
  pilot_job_id = args.get("pilot_job_id")
  extra = ""
  if pilot_job_id:
    pilot_job = jobs.owned_job(
        cfg,
        token,
        user,
        pilot_job_id,
        field="pilot_job_id",
        deadline=deadline,
    )
    apply_pilot_estimate(cfg, summary, pilot_job_id, pilot_job)
  elif summary["task_count"] > 1:
    extra = (
        "Consider running a 1-task pilot first and passing its job_id as"
        " pilot_job_id so the summary includes a measured cost and runtime"
        " estimate."
    )
  return summary, extra


def _truncate_utf8(text: str, max_bytes: int) -> str:
  encoded = text.encode("utf-8")
  if len(encoded) <= max_bytes:
    return text
  if max_bytes <= 3:
    return "." * max(0, max_bytes)
  return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def _sanitize_card_text(text: Any) -> str:
  collapsed = " ".join(str(text).split())
  return "".join(ch if " " <= ch <= "~" else "?" for ch in collapsed)


def _card_value(text: Any) -> str:
  return _truncate_utf8(_sanitize_card_text(text), _CARD_VALUE_MAX_BYTES)


def _short_image(image: str) -> str:
  repo, sep, digest = image.partition("@sha256:")
  return f"{repo}@sha256:{digest[:12]}" if sep else image


def _container_program_sha256(container_image: str, command: list[str]) -> str:
  payload = json.dumps(
      {"container_image": container_image, "command": command},
      sort_keys=True,
      separators=(",", ":"),
  ).encode("utf-8")
  return hashlib.sha256(payload).hexdigest()


def _script_more_suffix(
    remaining: int, truncated_source: bool, sha_tag: str
) -> str:
  if remaining > 0 and truncated_source:
    return f" (+{remaining}+ more lines{sha_tag})"
  if remaining > 0:
    noun = "line" if remaining == 1 else "lines"
    return f" (+{remaining} more {noun}{sha_tag})"
  if truncated_source:
    return f" (truncated{sha_tag})"
  return ""


def _script_card_program(
    summary: Mapping[str, Any], script_text: str | None
) -> str:
  raw = (
      summary.get("script_preview", "") if script_text is None else script_text
  )
  # Skip only a bare interpreter shebang on line 1 (no arguments, so executable
  # `#!/usr/bin/env -S ...` shebangs remain visible) and leading comment/blank
  # lines; keep later `#` lines intact because they can run inside quotes or
  # heredocs.
  lines: list[str] = []
  started = False
  for idx, line in enumerate(raw.split("\n")):
    stripped = line.strip()
    if not stripped:
      continue
    if idx == 0 and stripped.startswith("#!"):
      if _SAFE_SHEBANG_RE.fullmatch(stripped):
        continue
      started = True
      lines.append(_sanitize_card_text(stripped))
      continue
    if not started and stripped.startswith("#"):
      continue
    started = True
    lines.append(_sanitize_card_text(stripped))
  sha = str(summary.get("script_sha256", ""))[:8]
  sha_tag = f", sha256 {sha}" if sha else ""
  truncated_source = script_text is None and bool(
      summary.get("script_truncated")
  )
  if not lines:
    label = "truncated" if truncated_source else "comments/blank only"
    return f"script: ({label}{sha_tag})" if sha_tag else f"script: ({label})"
  full = "script: " + "; ".join(lines)
  if (
      not truncated_source
      and len(full.encode("utf-8")) <= _CARD_VALUE_MAX_BYTES
  ):
    return full
  shown: list[str] = []
  for idx, line in enumerate(lines):
    candidate_shown = [*shown, line]
    suffix = _script_more_suffix(
        len(lines) - (idx + 1), truncated_source, sha_tag
    )
    candidate = "script: " + "; ".join(candidate_shown) + suffix
    if len(candidate.encode("utf-8")) <= _CARD_VALUE_MAX_BYTES:
      shown = candidate_shown
    else:
      break
  if shown:
    suffix = _script_more_suffix(
        len(lines) - len(shown), truncated_source, sha_tag
    )
    return "script: " + "; ".join(shown) + suffix
  # First line alone exceeds the budget; keep a truncated prefix plus marker.
  suffix = _script_more_suffix(len(lines) - 1, truncated_source, sha_tag)
  if not suffix and sha:
    suffix = f" (sha256 {sha})"
  budget = _CARD_VALUE_MAX_BYTES - len(suffix.encode("utf-8"))
  return _truncate_utf8("script: " + lines[0], budget) + suffix


def _container_card_program(summary: Mapping[str, Any]) -> str:
  image_uri = summary["container_image"]
  command = list(summary.get("command") or [])
  program = _short_image(image_uri)
  if command:
    program += " " + " ".join(command)
  collapsed = _sanitize_card_text(program)
  if len(collapsed.encode("utf-8")) <= _CARD_VALUE_MAX_BYTES:
    return collapsed
  digest = str(
      summary.get("program_sha256")
      or _container_program_sha256(image_uri, command)
  )[:8]
  suffix = f" (sha256 {digest})"
  budget = _CARD_VALUE_MAX_BYTES - len(suffix.encode("utf-8"))
  return _truncate_utf8(collapsed, budget) + suffix


def _estimate_warning_suffix(warnings: Any) -> str:
  if not isinstance(warnings, list) or not warnings:
    return ""
  has_timeout = any(
      isinstance(w, str) and "exceeding max_run_seconds" in w for w in warnings
  )
  has_mismatch = any(
      isinstance(w, str) and "exceeding max_run_seconds" not in w
      for w in warnings
  )
  if has_timeout and has_mismatch:
    return "; mismatch/timeout warning"
  if has_timeout:
    return "; timeout warning"
  return "; pilot mismatch warning"


def build_card_fields(
    summary: Mapping[str, Any], script_text: str | None = None
) -> dict[str, str]:
  """Returns the 8 `CARD_FIELD_KEYS` strings for a platform-mode preview."""
  if "container_image" in summary:
    program = _container_card_program(summary)
  else:
    program = _script_card_program(summary, script_text)
  if "estimated_cost_usd" in summary:
    wall_min = math.ceil(summary["estimated_wall_time_seconds"] / 60)
    estimate = _sanitize_card_text(
        f"{card_usd(summary['estimated_cost_usd'])} total,"
        f" ~{wall_min} min wall (from pilot {summary['pilot']['job_id']})"
    )
    warn_suffix = _estimate_warning_suffix(summary.get("warnings"))
    if warn_suffix:
      budget = _CARD_VALUE_MAX_BYTES - len(warn_suffix.encode("utf-8"))
      estimate = _truncate_utf8(estimate, budget) + warn_suffix
  elif summary.get("pilot", {}).get("usable") is False:
    estimate = f"none (pilot {summary['pilot']['job_id']} not usable)"
  elif summary["task_count"] == 1:
    estimate = "none (1-task job; see Max cost)"
  else:
    estimate = "none (no pilot job given)"
  spot = summary["provisioning_model"] == "SPOT"
  retries = summary["max_retry_count"]
  region = summary.get("region", "us-central1")
  machine_type = summary["machine_type"]
  gpu_shape = config.GPU_SHAPES.get(machine_type)
  if gpu_shape is not None:
    boot_disk_gb = summary.get("boot_disk_gb", config.GPU_MIN_BOOT_DISK_GB)
    machine_label = (
        f"{machine_type} + {gpu_shape.accelerator_count}x"
        f" {gpu_shape.display_name}, {boot_disk_gb}GB disk"
    )
  else:
    machine_label = machine_type
  if region == "us-central1":
    price_basis = "list price"
  elif gpu_shape is not None:
    mult = config.gpu_region_multiplier(region)
    price_basis = f"~{mult:g}x us-central1 list price"
  else:
    price_basis = "~us-central1 list price"
  fields = {
      "Estimate": estimate,
      "Input": summary.get("input_uri") or "none",
      "Machine": f"{machine_label}, {'Spot' if spot else 'standard'} VMs",
      "MaxCost": (
          f"{card_usd(summary['estimated_max_cost_usd'])} VM-time ceiling"
          f" ({price_basis}, full time limit + retries)"
      ),
      "Output": summary["output_uri"],
      "Program": program,
      "Tasks": (
          f"{summary['task_count']} ({summary['parallelism']} at a time),"
          f" up to {retries} {'retry' if retries == 1 else 'retries'} each"
      ),
      "TimeLimit": f"{summary['max_run_seconds']}s per task",
  }
  return {key: _card_value(value) for key, value in fields.items()}


def validate_max_cost_usd(
    cfg: config.Config,
    job_id: str,
    args: Mapping[str, Any],
    job: Mapping[str, Any],
) -> None:
  """Verifies `max_cost_usd` in platform mode is >= the server cost ceiling."""
  if "max_cost_usd" not in args:
    raise config.ToolError(
        "max_cost_usd is required in platform confirmation mode (call"
        " preview_batch_job first and pass estimated_max_cost_usd)"
    )
  max_cost = args["max_cost_usd"]
  if isinstance(max_cost, bool) or not isinstance(max_cost, (int, float)):
    raise config.ToolError("max_cost_usd must be a finite non-negative number")
  try:
    max_cost_f = float(max_cost)
  except OverflowError:
    raise config.ToolError(
        "max_cost_usd must be a finite non-negative number"
    ) from None
  if not math.isfinite(max_cost_f) or max_cost_f < 0:
    raise config.ToolError("max_cost_usd must be a finite non-negative number")
  summary = submit_confirmation_summary(cfg, job_id, job)
  ceiling = summary.get("estimated_max_cost_usd")
  if ceiling is None:
    raise config.ToolError(
        "cannot compute estimated_max_cost_usd for this machine type in"
        " platform confirmation mode"
    )
  if max_cost_f + 1e-9 < ceiling:
    raise config.ToolError(
        f"max_cost_usd ({max_cost}) is below the server's estimated maximum"
        f" cost (${ceiling:.4f} USD); call preview_batch_job and pass"
        f" max_cost_usd >= {ceiling}"
    )


def confirmation_required(
    tool_name: str,
    summary: Mapping[str, Any],
    token: str,
    provided_token: Any,
    extra_instruction: str = "",
) -> dict[str, Any]:
  """Builds the structured `confirmation_required` response for chat mode."""
  mid = f" {extra_instruction}" if extra_instruction else ""
  resp: dict[str, Any] = {
      "status": "confirmation_required",
      "action": tool_name,
      "summary": dict(summary),
      "confirmation_token": token,
      "expires_in_seconds": CONFIRMATION_TTL_SECONDS,
      "instructions": (
          "Show the user this summary and ask them to approve it in chat."
          f"{mid} After they say yes, call {tool_name} again with the same"
          " arguments plus confirmation_token. Do not call it again without"
          " their explicit approval."
      ),
  }
  if provided_token not in (None, ""):
    logging.warning(
        "confirmation rejected: tool=%s reason=invalid_or_expired_token",
        tool_name,
    )
    resp["reason"] = (
        "confirmation_token is invalid, expired, or does not match these"
        " arguments; ask the user to approve this summary."
    )
  return resp
