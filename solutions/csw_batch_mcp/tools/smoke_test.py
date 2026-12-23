#!/usr/bin/env python3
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

"""End-to-end MCP smoke test for a deployed Cloud Batch MCP server.

Uses only the Python standard library so it can run anywhere with Python 3.10+
against a Cloud Run or load-balanced `csw_batch_mcp` deployment.

Prerequisites and cost:
  - The server verifies every caller token's OAuth client ID (`azp`) against
    `ALLOWED_CLIENT_IDS`. Run this script against a dedicated test deployment
    whose `ALLOWED_CLIENT_IDS` includes the client ID for your `--token-cmd`
    (and for `--denied-token-cmd`, if used — for an impersonated service
    account, that is the service account's numeric unique ID); do not widen
    `ALLOWED_CLIENT_IDS` on a production deployment just to run smoke tests.
  - Each run submits two short billed Batch jobs (Spot by default, or
    on-demand GPU jobs when `--gpu` is set: one completes, one is cancelled)
    and leaves `ok.txt` (plus `gpu.txt` under `--gpu`) under the job's anchored
    `output_uri` (`<allowed_output_prefix><user_hash>/<subpath>/<job_id>/`) for
    you to clean up afterward.

Exercises:
  1. `GET /` health check
  2. Unauthenticated `POST /mcp` refusal (HTTP 401)
  3. Optional refused-user `POST /mcp` check (HTTP 403, not
     `insufficient_scope`)
  4. MCP `initialize` + `notifications/initialized`
  5. `tools/list` (8 tools in platform mode, 7 in chat mode)
  6. `preview_batch_job` (platform mode) + `submit_batch_job` for a 1-task
     job writing `ok.txt` (and `nvidia-smi` output to `gpu.txt` with `--gpu`)
  7. `list_batch_jobs` + `get_batch_job` poll to `SUCCEEDED`
  8. `list_job_outputs`
  9. `read_output_text` (verifying `"hello"`, plus `gpu.txt` with `--gpu`)
  10. `get_job_logs` (verifying task stdout marker)
  11. Second 1-task job + `cancel_batch_job` -> `CANCELLED`
  12. `DELETE /mcp` session close (HTTP 204)

Example (against a dedicated test deployment; pass the load balancer HTTPS URL
unless direct `*.run.app` ingress is enabled on the test service):
  python3 tools/smoke_test.py \\
    --url https://YOUR-LB-OR-TEST-SERVICE-HOST \\
    --output-uri gs://YOUR-OUTPUT-BUCKET/smoke/ \\
    --token-cmd "gcloud auth print-access-token" \\
    --denied-token-cmd "gcloud auth application-default print-access-token \\
      --impersonate-service-account=DENIED-SA@PROJECT.iam.gserviceaccount.com \\
      --scopes=openid,https://www.googleapis.com/auth/userinfo.email"
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import http.client
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from typing import Any, TypeVar
import urllib.error
import urllib.parse
import urllib.request

_T = TypeVar("_T")

EXPECTED_CHAT_TOOLS = frozenset({
    "submit_batch_job",
    "get_batch_job",
    "list_batch_jobs",
    "cancel_batch_job",
    "list_job_outputs",
    "read_output_text",
    "get_job_logs",
})
EXPECTED_PLATFORM_TOOLS = EXPECTED_CHAT_TOOLS | frozenset({"preview_batch_job"})
EXPECTED_CARD_FIELD_KEYS = frozenset({
    "Estimate",
    "Input",
    "Machine",
    "MaxCost",
    "Output",
    "Program",
    "Tasks",
    "TimeLimit",
})
ACTIVE_STATES = frozenset(
    {"QUEUED", "SCHEDULED", "RUNNING", "CANCELLATION_IN_PROGRESS"}
)
PROTOCOL_VERSIONS = frozenset({"2025-06-18", "2025-03-26", "2024-11-05"})
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# RFC 6750 b64token, bounded to match `csw_batch_mcp.auth.MAX_TOKEN_LENGTH`.
_BEARER_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_MAX_TOKEN_LENGTH = 4096

_OK_FILENAME = "ok.txt"
_OK_CONTENT = "hello"
_GPU_FILENAME = "gpu.txt"
_DEFAULT_GPU_MACHINE_TYPE = "g2-standard-4"
_DEFAULT_JOB_TIMEOUT_SECONDS = 600.0
_DEFAULT_GPU_JOB_TIMEOUT_SECONDS = 900.0
_LOG_MARKER = "csw-batch-mcp smoke ok"
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
# Exceeds the server's 60s request deadline so slow tool calls do not time out
# client-side before returning a created job_id.
_HTTP_TIMEOUT_SECONDS = 70.0
_TOKEN_CMD_TIMEOUT_SECONDS = 30.0
_MAX_ERROR_SNIPPET = 300


class SmokeError(Exception):
  """Raised when a smoke-test assertion or server interaction fails."""

  def __init__(self, message: str, *, http_status: int | None = None):
    super().__init__(message)
    self.http_status = http_status


def _build_opener() -> urllib.request.OpenerDirector:
  """Builds an HTTP(S)-only opener ignoring proxies and refusing redirects."""
  opener = urllib.request.OpenerDirector()
  for handler in (
      urllib.request.UnknownHandler(),
      urllib.request.HTTPHandler(),
      urllib.request.HTTPSHandler(),
      urllib.request.HTTPDefaultErrorHandler(),
      urllib.request.HTTPErrorProcessor(),
  ):
    opener.add_handler(handler)
  return opener


def _validate_token(token: str, label: str) -> str:
  """Validates a bearer token without echoing its value in errors."""
  if (
      not isinstance(token, str)
      or not token
      or len(token) > _MAX_TOKEN_LENGTH
      or not _BEARER_RE.fullmatch(token)
  ):
    raise SmokeError(
        f"{label} is not a valid single-line OAuth bearer token (check for"
        " whitespace, newlines, or extra command output)"
    )
  return token


def _validate_http_url(url: str, label: str) -> urllib.parse.SplitResult:
  """Validates an HTTP(S) URL without leaking embedded credentials in errors."""
  if not url or any(not ch.isprintable() or ch.isspace() for ch in url):
    raise SmokeError(
        f"invalid {label}: must not contain whitespace or control characters"
    )
  if "?" in url or "#" in url:
    raise SmokeError(f"{label} must not contain a query string or fragment")
  try:
    parsed = urllib.parse.urlsplit(url)
    _ = parsed.port
  except ValueError:
    raise SmokeError(f"invalid {label}: malformed URL or port") from None
  if parsed.username is not None or parsed.password is not None:
    raise SmokeError(f"{label} must not contain embedded credentials")
  if parsed.scheme not in ("https", "http") or not parsed.hostname:
    shown = "<redacted>" if "@" in url else repr(url[:_MAX_ERROR_SNIPPET])
    raise SmokeError(f"invalid {label} {shown}: expected https://<host>")
  return parsed


def normalize_urls(
    raw_url: str, *, allow_http: bool = False
) -> tuple[str, str]:
  """Validates `raw_url` and returns `(health_url, mcp_url)`.

  Uses `/` rather than `/healthz` because Cloud Run's Google Frontend reserves
  `*z` paths and returns HTTP 404 before forwarding them to the container.
  """
  cleaned = raw_url.strip()
  parsed = _validate_http_url(cleaned, "--url")
  cleaned = cleaned.rstrip("/")
  is_local = (parsed.hostname or "").lower() in _LOCAL_HOSTS
  if parsed.scheme != "https" and not (allow_http or is_local):
    raise SmokeError(
        "--url must use https:// (pass --allow-http only for local testing)"
    )
  if parsed.path.rstrip("/").endswith("/mcp"):
    base = cleaned[:-4]
    return f"{base}/", cleaned
  return f"{cleaned}/", f"{cleaned}/mcp"


def resolve_token(
    *,
    cmd: str | None,
    env_var: str,
    label: str,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
  """Obtains and validates a bearer token from `cmd` or `env_var`.

  Args:
    cmd: Optional shell-tokenized command to execute (`shell=False`) whose
      stdout prints a single bearer token. Takes precedence over `env_var` when
      not `None`.
    env_var: Environment variable name to read when `cmd` is `None`.
    label: Human-readable token label used in error messages (never includes
      token values).
    environ: Optional environment mapping overriding `os.environ`.
    runner: Subprocess runner callable (defaults to `subprocess.run`).

  Returns:
    The validated bearer token string, or `None` when `cmd` is `None` and
    `env_var` is unset or blank.

  Raises:
    SmokeError: If `cmd` has invalid syntax, is empty, fails to start, times
      out, exits non-zero, or produces empty or multi-line stdout; or if the
      resolved token from `cmd` or `env_var` is not a valid bearer token.
  """
  if cmd is not None:
    try:
      argv = shlex.split(cmd)
    except ValueError as e:
      raise SmokeError(f"invalid {label} command syntax: {e}") from None
    if not argv:
      raise SmokeError(f"{label} command is empty")
    try:
      proc = runner(
          argv,
          shell=False,
          capture_output=True,
          text=True,
          timeout=_TOKEN_CMD_TIMEOUT_SECONDS,
          check=False,
      )
    except OSError as e:
      raise SmokeError(f"failed to run {label} command: {e}") from None
    except subprocess.TimeoutExpired:
      raise SmokeError(
          f"{label} command timed out after {_TOKEN_CMD_TIMEOUT_SECONDS:.0f}s"
      ) from None
    if proc.returncode != 0:
      err_tail = (proc.stderr or "").strip().splitlines()[-1:] or ["no stderr"]
      raise SmokeError(
          f"{label} command exited {proc.returncode}: {err_tail[0][:200]}"
      )
    lines = [
        line.strip()
        for line in (proc.stdout or "").splitlines()
        if line.strip()
    ]
    if not lines:
      raise SmokeError(f"{label} command produced empty output")
    if len(lines) > 1:
      raise SmokeError(
          f"{label} command produced multiple lines; expected a single bearer"
          " token"
      )
    return _validate_token(lines[0], label)
  source = os.environ if environ is None else environ
  value = source.get(env_var, "").strip()
  if not value:
    return None
  return _validate_token(value, label)


def _parse_json_or_sse(
    content_type: str, raw: bytes, *, expected_id: int | None = None
) -> Any:
  text = raw.decode("utf-8", errors="replace")
  if "text/event-stream" in content_type.lower():
    events: list[Any] = []
    for block in re.split(r"\r?\n\r?\n", text):
      data_lines = [
          line[5:].lstrip()
          for line in block.splitlines()
          if line.startswith("data:")
      ]
      if not data_lines:
        continue
      try:
        events.append(json.loads("\n".join(data_lines)))
      except ValueError as e:
        raise SmokeError(f"SSE event was not valid JSON: {e}") from None
    if not events:
      raise SmokeError("SSE response contained no data lines")
    if expected_id is not None:
      for event in events:
        if (
            isinstance(event, dict)
            and not isinstance(event.get("id"), bool)
            and event.get("id") == expected_id
        ):
          return event
    return events[-1]
  try:
    return json.loads(text)
  except ValueError as e:
    raise SmokeError(f"response was not valid JSON: {e}") from None


@dataclasses.dataclass(frozen=True)
class HttpResponse:
  """Minimal HTTP response returned by `McpClient`."""

  status: int
  headers: dict[str, str]
  body: bytes


@dataclasses.dataclass(frozen=True)
class StepResult:
  """Outcome of one smoke-test step."""

  name: str
  status: str  # "PASS" or "SKIP"
  detail: str


@dataclasses.dataclass
class SmokeReport:
  """Collected outcomes and created resources from one smoke-test run."""

  mode: str
  steps: list[StepResult] = dataclasses.field(default_factory=list)
  job1_id: str | None = None
  job1_output_uri: str | None = None
  job2_id: str | None = None


@dataclasses.dataclass(frozen=True)
class SmokeConfig:
  """Runtime parameters for `run_smoke_test`."""

  url: str
  output_uri: str
  mode: str = "auto"  # "auto", "platform", or "chat"
  machine_type: str | None = None
  container_image: str | None = None
  gpu: bool = False
  poll_interval_seconds: float = 15.0
  job_timeout_seconds: float = _DEFAULT_JOB_TIMEOUT_SECONDS
  cancel_timeout_seconds: float = 180.0
  logs_timeout_seconds: float = 60.0
  logs_poll_interval_seconds: float = 5.0
  allow_http: bool = False
  require_denied_check: bool = False


class McpClient:
  """Minimal stdlib MCP Streamable HTTP JSON-RPC client."""

  def __init__(
      self,
      health_url: str,
      mcp_url: str,
      timeout: float = _HTTP_TIMEOUT_SECONDS,
  ):
    _validate_http_url(health_url, "health_url")
    _validate_http_url(mcp_url, "mcp_url")
    self._health_url = health_url
    self._mcp_url = mcp_url
    self._opener = _build_opener()
    self._timeout = timeout
    self._next_id = 1
    self.session_id: str | None = None
    self.protocol_version: str | None = None

  def _request(
      self,
      method: str,
      url: str,
      *,
      body: bytes | None = None,
      headers: Mapping[str, str] | None = None,
  ) -> HttpResponse:
    req = urllib.request.Request(url, data=body, method=method)
    for key, value in (headers or {}).items():
      req.add_header(key, value)
    try:
      with self._opener.open(req, timeout=self._timeout) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
          raise SmokeError(f"{method} {url} response exceeded size limit")
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return HttpResponse(resp.status, resp_headers, raw)
    except urllib.error.HTTPError as e:
      try:
        try:
          raw = e.read(_MAX_RESPONSE_BYTES)
        except (OSError, http.client.HTTPException):
          raw = b""
        resp_headers = (
            {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        )
        status = e.code
      finally:
        e.close()
      return HttpResponse(status, resp_headers, raw)
    except ValueError:
      # Never include exception text from urllib/http.client header validation,
      # which embeds the raw Authorization header value.
      raise SmokeError(
          f"invalid HTTP request or header calling {method} {url}"
      ) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
      raise SmokeError(
          f"HTTP error calling {method} {url}: {type(e).__name__}: {e}"
      ) from None

  def get_health(self) -> HttpResponse:
    return self._request("GET", self._health_url)

  def post_mcp(
      self,
      payload: Mapping[str, Any],
      token: str | None,
  ) -> HttpResponse:
    encoded = json.dumps(payload, allow_nan=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token is not None:
      headers["Authorization"] = f"Bearer {token}"
    if self.session_id:
      headers["Mcp-Session-Id"] = self.session_id
    if self.protocol_version:
      headers["MCP-Protocol-Version"] = self.protocol_version
    return self._request("POST", self._mcp_url, body=encoded, headers=headers)

  def delete_mcp(self) -> HttpResponse:
    headers: dict[str, str] = {}
    if self.session_id:
      headers["Mcp-Session-Id"] = self.session_id
    if self.protocol_version:
      headers["MCP-Protocol-Version"] = self.protocol_version
    return self._request("DELETE", self._mcp_url, headers=headers)

  def rpc(
      self,
      method: str,
      params: Mapping[str, Any] | None,
      token: str,
  ) -> dict[str, Any]:
    """Sends a JSON-RPC request and returns its `result` dict."""
    req_id = self._next_id
    self._next_id += 1
    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
    }
    if params is not None:
      payload["params"] = dict(params)
    resp = self.post_mcp(payload, token)
    if resp.status != 200:
      snippet = resp.body.decode("utf-8", errors="replace")[:_MAX_ERROR_SNIPPET]
      raise SmokeError(
          f"MCP {method} failed with HTTP {resp.status}: {snippet}",
          http_status=resp.status,
      )
    if "mcp-session-id" in resp.headers:
      self.session_id = resp.headers["mcp-session-id"]
    decoded = _parse_json_or_sse(
        resp.headers.get("content-type", "application/json"),
        resp.body,
        expected_id=req_id,
    )
    if not isinstance(decoded, dict):
      raise SmokeError(f"MCP {method} returned non-object JSON")
    if "error" in decoded:
      raise SmokeError(
          f"MCP {method} returned JSON-RPC error: {decoded['error']}"
      )
    resp_id = decoded.get("id")
    if isinstance(resp_id, bool) or resp_id != req_id:
      raise SmokeError(
          f"MCP {method} response id {resp_id!r} != request id {req_id!r}"
      )
    result = decoded.get("result")
    if not isinstance(result, dict):
      raise SmokeError(f"MCP {method} missing 'result' object")
    return result

  def notify(
      self, method: str, params: Mapping[str, Any] | None, token: str
  ) -> HttpResponse:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
      payload["params"] = dict(params)
    return self.post_mcp(payload, token)

  def initialize(self, token: str) -> dict[str, Any]:
    """Performs MCP `initialize` and records `protocol_version`."""
    init_res = self.rpc(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "csw-batch-mcp-smoke", "version": "1.0"},
        },
        token,
    )
    proto = init_res.get("protocolVersion")
    if not isinstance(proto, str) or proto not in PROTOCOL_VERSIONS:
      raise SmokeError(
          f"initialize returned unsupported protocolVersion {proto!r}"
      )
    self.protocol_version = proto
    return init_res

  def call_tool(
      self, name: str, arguments: Mapping[str, Any], token: str
  ) -> dict[str, Any]:
    """Invokes an MCP tool and returns its structured result dict."""
    result = self.rpc(
        "tools/call", {"name": name, "arguments": dict(arguments)}, token
    )
    if result.get("isError"):
      content = result.get("content")
      err_text = ""
      if isinstance(content, list) and content and isinstance(content[0], dict):
        err_text = str(content[0].get("text", ""))
      raise SmokeError(f"tool {name} returned isError=true: {err_text}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
      return structured
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
      text = content[0].get("text")
      if isinstance(text, str):
        try:
          parsed = json.loads(text)
        except ValueError as e:
          raise SmokeError(
              f"tool {name} content[0].text is not valid JSON: {e}"
          ) from None
        if isinstance(parsed, dict):
          return parsed
    raise SmokeError(f"tool {name} returned neither structuredContent nor JSON")


def _build_job_args(
    cfg: SmokeConfig,
    *,
    script: str,
    container_shell_cmd: str,
    max_retry_count: int,
) -> dict[str, Any]:
  args: dict[str, Any] = {
      "task_count": 1,
      "spot": not cfg.gpu,
      "max_run_seconds": 300,
      "max_retry_count": max_retry_count,
      "output_uri": cfg.output_uri,
  }
  machine_type = cfg.machine_type or (
      _DEFAULT_GPU_MACHINE_TYPE if cfg.gpu else None
  )
  if machine_type:
    args["machine_type"] = machine_type
  if cfg.container_image:
    args["container_image"] = cfg.container_image
    shell = "/bin/bash" if cfg.gpu else "/bin/sh"
    args["command"] = [shell, "-c", container_shell_cmd]
  else:
    args["script"] = script
  return args


@dataclasses.dataclass
class _RunContext:
  """Run-scoped state shared across `run_smoke_test` phase helpers."""

  client: McpClient
  cfg: SmokeConfig
  report: SmokeReport
  token: str
  clock: Callable[[], float]
  sleep: Callable[[float], None]
  log: Callable[[str], None]
  token_refresher: Callable[[], str] | None = None
  active_jobs: list[str] = dataclasses.field(default_factory=list)

  def record(self, name: str, detail: str, status: str = "PASS") -> None:
    self.report.steps.append(
        StepResult(name=name, status=status, detail=detail)
    )
    self.log(f"[{status}] {name}: {detail}")

  def track_active(self, job_id: str) -> None:
    if job_id not in self.active_jobs:
      self.active_jobs.append(job_id)

  def untrack_active(self, job_id: str) -> None:
    if job_id in self.active_jobs:
      self.active_jobs.remove(job_id)

  def _refresh_token(self, label: str, refresher: Callable[[], str]) -> None:
    self.log(f"  HTTP 401 during {label}; refreshing bearer token")
    self.token = _validate_token(refresher(), "allowed token")

  def _with_token_refresh(self, label: str, fn: Callable[[str], _T]) -> _T:
    try:
      return fn(self.token)
    except SmokeError as e:
      if e.http_status != 401 or self.token_refresher is None:
        raise
      self._refresh_token(label, self.token_refresher)
      return fn(self.token)

  def initialize(self) -> dict[str, Any]:
    return self._with_token_refresh("initialize", self.client.initialize)

  def notify(
      self, method: str, params: Mapping[str, Any] | None
  ) -> HttpResponse:
    resp = self.client.notify(method, params, self.token)
    if resp.status == 401 and self.token_refresher is not None:
      self._refresh_token(method, self.token_refresher)
      resp = self.client.notify(method, params, self.token)
    return resp

  def rpc(
      self, method: str, params: Mapping[str, Any] | None
  ) -> dict[str, Any]:
    return self._with_token_refresh(
        method, lambda tok: self.client.rpc(method, params, tok)
    )

  def call_tool(
      self, name: str, arguments: Mapping[str, Any]
  ) -> dict[str, Any]:
    return self._with_token_refresh(
        name, lambda tok: self.client.call_tool(name, arguments, tok)
    )


def _submit_job(
    ctx: _RunContext,
    mode: str,
    job_args: Mapping[str, Any],
    *,
    on_job_created: Callable[[str], None] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
  """Submits a job via platform preview+submit or chat confirmation flow.

  Returns `(job_id, submit_result, preflight_result)`, where `job_id` is the
  validated non-empty job ID and `preflight_result` is the `preview_batch_job`
  response in platform mode or the initial `confirmation_required` response in
  chat mode. Invokes `on_job_created` with the server-derived `expected_job_id`
  before calling `submit_batch_job` so cleanup can cancel the job even if the
  request times out, disconnects, or is interrupted after Batch creates it.
  """
  if mode == "platform":
    preflight = ctx.call_tool("preview_batch_job", job_args)
    if preflight.get("status") != "preview_ready":
      raise SmokeError(
          f"preview_batch_job unexpected status: {preflight.get('status')!r}"
      )
    conf_token = preflight.get("confirmation_token")
    if not isinstance(conf_token, str) or not conf_token:
      raise SmokeError("preview_batch_job missing confirmation_token")
    summary = preflight.get("summary")
    if not isinstance(summary, dict):
      raise SmokeError("preview_batch_job missing summary")
    ceiling = summary.get("estimated_max_cost_usd")
    if (
        isinstance(ceiling, bool)
        or not isinstance(ceiling, (int, float))
        or not math.isfinite(ceiling)
        or ceiling < 0
    ):
      raise SmokeError(
          f"preview_batch_job invalid estimated_max_cost_usd: {ceiling!r}"
      )
    expected_job_id = summary.get("job_id")
    if not isinstance(expected_job_id, str) or not expected_job_id:
      raise SmokeError("preview_batch_job missing summary.job_id")
    card_fields = preflight.get("card_fields")
    if not isinstance(card_fields, dict) or (
        set(card_fields.keys()) != EXPECTED_CARD_FIELD_KEYS
    ):
      got = (
          sorted(card_fields.keys()) if isinstance(card_fields, dict) else None
      )
      raise SmokeError(
          f"preview_batch_job card_fields mismatch: got {got}, expected"
          f" {sorted(EXPECTED_CARD_FIELD_KEYS)}"
      )
    for key, val in card_fields.items():
      if not isinstance(val, str) or not val:
        raise SmokeError(f"preview_batch_job card_fields[{key!r}] is empty")

    submit_args = dict(job_args)
    submit_args.update(card_fields)
    submit_args["confirmation_token"] = conf_token
    submit_args["max_cost_usd"] = ceiling
    expected_label = "preview"
  else:
    preflight = ctx.call_tool("submit_batch_job", job_args)
    if preflight.get("status") != "confirmation_required":
      created_id = preflight.get("job_id")
      if isinstance(created_id, str) and created_id and on_job_created:
        on_job_created(created_id)
      raise SmokeError(
          "chat submit_batch_job expected status='confirmation_required' on"
          f" first call, got {preflight.get('status')!r} (is"
          " REQUIRE_CONFIRMATION=true on the server?)"
      )
    conf_token = preflight.get("confirmation_token")
    if not isinstance(conf_token, str) or not conf_token:
      raise SmokeError("chat submit_batch_job missing confirmation_token")
    summary = preflight.get("summary")
    expected_job_id = (
        summary.get("job_id") if isinstance(summary, dict) else None
    )
    if not isinstance(expected_job_id, str) or not expected_job_id:
      raise SmokeError("chat submit_batch_job missing summary.job_id")
    submit_args = dict(job_args)
    submit_args["confirmation_token"] = conf_token
    expected_label = "confirmation summary"

  if ctx.cfg.gpu:
    _validate_gpu_preflight(preflight, mode, job_args.get("machine_type"))

  if on_job_created:
    on_job_created(expected_job_id)
  submitted = ctx.call_tool("submit_batch_job", submit_args)
  if submitted.get("status") == "confirmation_required":
    reason = submitted.get("reason")
    detail = (
        f" (reason: {reason})" if isinstance(reason, str) and reason else ""
    )
    raise SmokeError(f"submit_batch_job confirmation rejected{detail}")
  created_id = submitted.get("job_id")
  if isinstance(created_id, str) and created_id and on_job_created:
    on_job_created(created_id)
  if created_id != expected_job_id:
    raise SmokeError(
        f"submit_batch_job job_id {created_id!r} != {expected_label}"
        f" job_id {expected_job_id!r}"
    )
  return expected_job_id, submitted, preflight


def _validate_gpu_preflight(
    preflight: Mapping[str, Any], mode: str, machine_type: Any
) -> tuple[str, int]:
  """Validates GPU summary and card fields before submitting a billed job."""
  summary = preflight.get("summary")
  gpu_meta = summary.get("gpu") if isinstance(summary, dict) else None
  gpu_type = gpu_meta.get("type") if isinstance(gpu_meta, dict) else None
  gpu_count = gpu_meta.get("count") if isinstance(gpu_meta, dict) else None
  if (
      not isinstance(gpu_type, str)
      or not gpu_type
      or isinstance(gpu_count, bool)
      or not isinstance(gpu_count, int)
      or gpu_count <= 0
  ):
    raise SmokeError(
        f"GPU preflight summary for machine_type={machine_type!r} missing valid"
        f" gpu metadata: {gpu_meta!r}"
    )
  if mode == "platform":
    card_fields = preflight.get("card_fields")
    machine_card = (
        card_fields.get("Machine", "") if isinstance(card_fields, dict) else ""
    )
    if (
        not isinstance(machine_card, str)
        or "NVIDIA" not in machine_card
        or "disk" not in machine_card
        or "standard VMs" not in machine_card
    ):
      raise SmokeError(
          "GPU preview card_fields['Machine'] missing GPU/disk/standard"
          f" details: {machine_card!r}"
      )
  return gpu_type, gpu_count


def _cancel_job(ctx: _RunContext, mode: str, job_id: str) -> dict[str, Any]:
  """Cancels `job_id` using single-call (platform) or 2-step (chat) flow."""
  first = ctx.call_tool("cancel_batch_job", {"job_id": job_id})
  if mode == "platform":
    if first.get("status") == "confirmation_required":
      raise SmokeError(
          "cancel_batch_job requested chat confirmation in platform mode"
      )
    return first
  if first.get("status") != "confirmation_required":
    raise SmokeError(
        "chat cancel_batch_job expected status='confirmation_required' on"
        f" first call, got {first.get('status')!r}"
    )
  conf_token = first.get("confirmation_token")
  if not isinstance(conf_token, str) or not conf_token:
    raise SmokeError("chat cancel_batch_job missing confirmation_token")
  return ctx.call_tool(
      "cancel_batch_job",
      {"job_id": job_id, "confirmation_token": conf_token},
  )


def _is_job_not_found_error(exc: SmokeError, job_id: str) -> bool:
  """Returns whether `exc` is the server's not-found/unowned job error."""
  return str(exc) == (
      "tool cancel_batch_job returned isError=true:"
      f" job {job_id!r} is not one of your hpc-mcp jobs"
  )


def _best_effort_cancel(ctx: _RunContext, job_id: str) -> bool:
  """Cancels `job_id` during teardown regardless of server confirmation mode.

  Returns `True` if cancellation was requested, or `False` if the server
  reported that `job_id` does not exist (for example, if `submit_batch_job`
  failed before creating the job).
  """
  try:
    first = ctx.call_tool("cancel_batch_job", {"job_id": job_id})
    if first.get("status") == "confirmation_required":
      conf_token = first.get("confirmation_token")
      if not isinstance(conf_token, str) or not conf_token:
        raise SmokeError("cleanup cancel_batch_job missing confirmation_token")
      res = ctx.call_tool(
          "cancel_batch_job",
          {"job_id": job_id, "confirmation_token": conf_token},
      )
    else:
      res = first
  except SmokeError as e:
    if _is_job_not_found_error(e, job_id):
      return False
    raise
  if (
      res.get("status") == "confirmation_required"
      or res.get("job_id") != job_id
  ):
    reason = res.get("reason")
    detail = (
        f", reason={reason!r}" if isinstance(reason, str) and reason else ""
    )
    raise SmokeError(
        "cleanup cancel_batch_job not applied:"
        f" status={res.get('status')!r}, job_id={res.get('job_id')!r}{detail}"
    )
  return True


def _poll_until_terminal(
    ctx: _RunContext,
    job_id: str,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    fail_on_error_hint: bool = False,
) -> dict[str, Any]:
  """Polls `get_batch_job` until `state` leaves `ACTIVE_STATES` or times out."""
  start = ctx.clock()
  deadline = start + timeout_seconds
  last_state: str | None = None
  while True:
    status = ctx.call_tool("get_batch_job", {"job_id": job_id})
    state = status.get("state")
    if not isinstance(state, str) or not state:
      raise SmokeError(
          f"get_batch_job({job_id}) returned invalid state: {status}"
      )
    if state != last_state:
      elapsed = ctx.clock() - start
      ctx.log(f"  job {job_id}: state={state} ({elapsed:.1f}s)")
      last_state = state
    if state not in ACTIVE_STATES:
      return status
    if fail_on_error_hint:
      error_hint = status.get("error_hint")
      if isinstance(error_hint, str) and error_hint:
        raise SmokeError(
            f"job {job_id} blocked in state {state}:"
            f" {_sanitize_snippet(error_hint)}"
        )
    remaining = deadline - ctx.clock()
    if remaining <= 0:
      raise SmokeError(
          f"job {job_id} did not reach a terminal state within"
          f" {timeout_seconds:.0f}s (last state: {state})"
      )
    ctx.sleep(min(poll_interval_seconds, remaining))


def _check_auth_refusal(
    client: McpClient,
    *,
    token: str | None,
    expected_status: int,
    label: str,
) -> None:
  resp = client.post_mcp(
      {
          "jsonrpc": "2.0",
          "id": 0,
          "method": "initialize",
          "params": {"protocolVersion": "2025-06-18"},
      },
      token,
  )
  if resp.status != expected_status:
    snippet = resp.body.decode("utf-8", errors="replace")[:_MAX_ERROR_SNIPPET]
    hint = ""
    if expected_status == 403 and resp.status == 401:
      hint = (
          " (hint: HTTP 401 means the denied token's OAuth client ID `azp` is"
          " not in ALLOWED_CLIENT_IDS or the token is expired)"
      )
    raise SmokeError(
        f"{label}: expected HTTP {expected_status}, got HTTP {resp.status}:"
        f" {snippet}{hint}"
    )
  if expected_status == 401 and "www-authenticate" not in resp.headers:
    raise SmokeError(f"{label}: HTTP 401 missing WWW-Authenticate header")
  if expected_status == 403 and "www-authenticate" in resp.headers:
    raise SmokeError(
        f"{label}: HTTP 403 carried WWW-Authenticate"
        f" ({resp.headers['www-authenticate'][:_MAX_ERROR_SNIPPET]!r}),"
        " indicating insufficient OAuth scopes rather than a refused caller"
    )
  decoded = _parse_json_or_sse(
      resp.headers.get("content-type", "application/json"), resp.body
  )
  err = decoded.get("error") if isinstance(decoded, dict) else None
  code = err.get("code") if isinstance(err, dict) else None
  if code != -32001:
    raise SmokeError(
        f"{label}: expected JSON-RPC error code -32001, got"
        f" {repr(decoded)[:_MAX_ERROR_SNIPPET]}"
    )


def _validate_positive_timing(value: float, name: str) -> None:
  if (
      isinstance(value, bool)
      or not isinstance(value, (int, float))
      or not math.isfinite(value)
      or value <= 0
  ):
    raise SmokeError(f"{name} must be a finite positive number, got {value!r}")


def _default_log(message: str) -> None:
  print(message, flush=True)


def _validate_smoke_inputs(
    cfg: SmokeConfig, token: str, denied_token: str | None
) -> tuple[str, str | None]:
  if cfg.mode not in ("auto", "platform", "chat"):
    raise SmokeError(
        f"invalid --mode {cfg.mode!r}: use auto, platform, or chat"
    )
  if not cfg.output_uri.startswith("gs://"):
    raise SmokeError(
        f"--output-uri must be a gs://bucket/prefix URI, got {cfg.output_uri!r}"
    )
  if cfg.gpu and not cfg.container_image:
    raise SmokeError(
        "--gpu requires --container-image (an allowlisted CUDA container image)"
    )
  _validate_positive_timing(cfg.poll_interval_seconds, "poll_interval_seconds")
  _validate_positive_timing(cfg.job_timeout_seconds, "job_timeout_seconds")
  _validate_positive_timing(
      cfg.cancel_timeout_seconds, "cancel_timeout_seconds"
  )
  _validate_positive_timing(cfg.logs_timeout_seconds, "logs_timeout_seconds")
  _validate_positive_timing(
      cfg.logs_poll_interval_seconds, "logs_poll_interval_seconds"
  )
  token = _validate_token(token, "allowed token")
  if denied_token is not None:
    denied_token = _validate_token(denied_token, "denied token")
  if cfg.require_denied_check and not denied_token:
    raise SmokeError(
        "--require-denied-check was set, but no denied token was provided"
    )
  return token, denied_token


def _run_health_and_auth_checks(
    ctx: _RunContext, *, denied_token: str | None
) -> None:
  # 1. Health check.
  health = ctx.client.get_health()
  if health.status != 200:
    raise SmokeError(f"GET / returned HTTP {health.status}")
  health_json = _parse_json_or_sse(
      health.headers.get("content-type", "application/json"), health.body
  )
  server_info = (
      health_json.get("server") if isinstance(health_json, dict) else None
  )
  if not isinstance(server_info, dict) or server_info.get("name") != "hpc-mcp":
    raise SmokeError(f"GET / unexpected body: {health_json!r}")
  ctx.record("health", f"GET / HTTP 200 (version={server_info.get('version')})")

  # 2. Unauthenticated refusal (HTTP 401).
  _check_auth_refusal(
      ctx.client,
      token=None,
      expected_status=401,
      label="unauthenticated POST /mcp",
  )
  ctx.record("auth_unauthenticated", "HTTP 401 with WWW-Authenticate (-32001)")

  # 3. Refused-user negative check (HTTP 403).
  if denied_token:
    _check_auth_refusal(
        ctx.client,
        token=denied_token,
        expected_status=403,
        label="refused-user POST /mcp",
    )
    ctx.record("auth_refused_user", "HTTP 403 (-32001) for non-allowed caller")
  else:
    ctx.record(
        "auth_refused_user",
        "no denied token configured (pass --denied-token-cmd or"
        " MCP_DENIED_BEARER_TOKEN)",
        status="SKIP",
    )


def _run_mcp_handshake_and_list_tools(ctx: _RunContext) -> str:
  # 4. MCP initialize + notifications/initialized.
  init_res = ctx.initialize()
  init_info = init_res.get("serverInfo")
  if not isinstance(init_info, dict) or init_info.get("name") != "hpc-mcp":
    raise SmokeError(f"initialize unexpected serverInfo: {init_info!r}")
  notif_resp = ctx.notify("notifications/initialized", {})
  if notif_resp.status != 202:
    raise SmokeError(
        f"notifications/initialized expected HTTP 202, got {notif_resp.status}"
    )
  ctx.record(
      "initialize",
      f"protocolVersion={ctx.client.protocol_version},"
      " notifications/initialized=202",
  )

  # 5. tools/list.
  tools_res = ctx.rpc("tools/list", {})
  raw_tools = tools_res.get("tools")
  if not isinstance(raw_tools, list):
    raise SmokeError(f"tools/list returned non-list 'tools': {tools_res!r}")
  tools_by_name: dict[str, dict[str, Any]] = {}
  for item in raw_tools:
    if isinstance(item, dict) and isinstance(item.get("name"), str):
      tools_by_name[item["name"]] = item
  tool_names = frozenset(tools_by_name.keys())
  if len(tool_names) != len(raw_tools):
    raise SmokeError("tools/list contained duplicate or unnamed tools")
  detected_mode = "platform" if "preview_batch_job" in tool_names else "chat"
  effective_mode = detected_mode if ctx.cfg.mode == "auto" else ctx.cfg.mode
  expected_tools = (
      EXPECTED_PLATFORM_TOOLS
      if effective_mode == "platform"
      else EXPECTED_CHAT_TOOLS
  )
  if tool_names != expected_tools:
    raise SmokeError(
        f"tools/list mismatch for {effective_mode} mode: got"
        f" {sorted(tool_names)} ({len(tool_names)}), expected"
        f" {sorted(expected_tools)} ({len(expected_tools)})"
    )
  submit_schema = tools_by_name["submit_batch_job"].get("inputSchema")
  submit_props = (
      submit_schema.get("properties")
      if isinstance(submit_schema, dict)
      else None
  )
  if (
      isinstance(submit_props, dict)
      and "script" not in submit_props
      and not ctx.cfg.container_image
  ):
    raise SmokeError(
        "server's submit_batch_job schema omits 'script'"
        " (ALLOW_SCRIPTS=false); pass --container-image"
    )
  ctx.record(
      "tools/list",
      f"{len(tool_names)} tools in {effective_mode} mode:"
      f" {', '.join(sorted(tool_names))}",
  )
  return effective_mode


def _find_output(
    objects: Sequence[Any], filename: str
) -> dict[str, Any] | None:
  """Returns the first output object whose URI ends with `/{filename}`."""
  return next(
      (
          obj
          for obj in objects
          if isinstance(obj, dict)
          and isinstance(obj.get("uri"), str)
          and obj["uri"].endswith(f"/{filename}")
      ),
      None,
  )


def _sanitize_snippet(text: str) -> str:
  """Replaces non-printable ASCII characters and caps length for stdout."""
  cleaned = "".join(ch if " " <= ch <= "~" else "?" for ch in text)
  return cleaned[:_MAX_ERROR_SNIPPET]


def _submit_and_await_job1(
    ctx: _RunContext, effective_mode: str
) -> tuple[str, int | None]:
  # 6. Job 1: preview (platform) + submit 1-task job writing ok.txt (plus
  # nvidia-smi output to gpu.txt when --gpu is enabled).
  job1_script = (
      "#!/bin/bash\n"
      "set -euo pipefail\n"
      f'printf "%s\\n" "{_OK_CONTENT}" > "$OUTPUT_DIR/{_OK_FILENAME}"\n'
      f'echo "{_LOG_MARKER}"\n'
  )
  if ctx.cfg.gpu:
    job1_cmd = (
        "set -euo pipefail; "
        "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader"
        f' > "$OUTPUT_DIR/{_GPU_FILENAME}"'
        f' && cat "$OUTPUT_DIR/{_GPU_FILENAME}"'
        f' && printf "%s\\n" "{_OK_CONTENT}" > "$OUTPUT_DIR/{_OK_FILENAME}"'
        f' && echo "{_LOG_MARKER}"'
    )
  else:
    job1_cmd = (
        f'printf "%s\\n" "{_OK_CONTENT}" > "$OUTPUT_DIR/{_OK_FILENAME}"'
        f' && echo "{_LOG_MARKER}"'
    )
  job1_args = _build_job_args(
      ctx.cfg,
      script=job1_script,
      container_shell_cmd=job1_cmd,
      max_retry_count=0 if ctx.cfg.gpu else 1,
  )
  job1_id, job1_submitted, job1_preflight = _submit_job(
      ctx,
      effective_mode,
      job1_args,
      on_job_created=ctx.track_active,
  )
  ctx.report.job1_id = job1_id
  job1_out = job1_submitted.get("output_uri")
  if not isinstance(job1_out, str) or not job1_out.endswith(f"/{job1_id}/"):
    raise SmokeError(
        f"submit_batch_job unexpected output_uri {job1_out!r} for {job1_id}"
    )
  ctx.report.job1_output_uri = job1_out
  expected_gpu: tuple[str, int] | None = None
  if ctx.cfg.gpu:
    expected_gpu = _validate_gpu_preflight(
        job1_preflight, effective_mode, job1_args.get("machine_type")
    )
  if effective_mode == "platform":
    ceiling = job1_preflight["summary"]["estimated_max_cost_usd"]
    card_count = len(job1_preflight["card_fields"])
    ctx.record(
        "preview_batch_job",
        f"job_id={job1_id}, estimated_max_cost_usd={ceiling},"
        f" {card_count} card_fields",
    )
  ctx.record("submit_batch_job", f"job_id={job1_id}, output_uri={job1_out}")

  # 7. list_batch_jobs + poll get_batch_job to SUCCEEDED.
  listed = ctx.call_tool("list_batch_jobs", {"limit": 20})
  raw_jobs = listed.get("jobs")
  if not isinstance(raw_jobs, list):
    raise SmokeError(f"list_batch_jobs returned non-list jobs: {listed}")
  listed_ids = {j.get("job_id") for j in raw_jobs if isinstance(j, dict)}
  if job1_id not in listed_ids:
    raise SmokeError(
        f"list_batch_jobs did not include newly submitted job {job1_id}"
    )
  ctx.record(
      "list_batch_jobs", f"found {job1_id} among {len(listed_ids)} job(s)"
  )

  job1_final = _poll_until_terminal(
      ctx,
      job1_id,
      timeout_seconds=ctx.cfg.job_timeout_seconds,
      poll_interval_seconds=ctx.cfg.poll_interval_seconds,
      fail_on_error_hint=ctx.cfg.gpu,
  )
  ctx.untrack_active(job1_id)
  if job1_final.get("state") != "SUCCEEDED":
    diag_parts: list[str] = []
    hint = job1_final.get("error_hint")
    if isinstance(hint, str) and hint:
      diag_parts.append(f"error_hint: {_sanitize_snippet(hint)}")
    try:
      fail_logs = ctx.call_tool(
          "get_job_logs", {"job_id": job1_id, "limit": 20}
      )
      entries = fail_logs.get("entries")
      if isinstance(entries, list):
        tail = [e.get("text", "") for e in entries[-5:] if isinstance(e, dict)]
        if tail:
          diag_parts.append(f"recent logs: {tail}")
    except SmokeError:
      pass
    diag = f"; {'; '.join(diag_parts)}" if diag_parts else ""
    raise SmokeError(
        f"job {job1_id} ended in state {job1_final.get('state')!r}, expected"
        f" SUCCEEDED{diag}"
    )
  if expected_gpu is not None:
    expected_type, expected_count = expected_gpu
    accelerators = job1_final.get("accelerators")
    expected_acc = {"type": expected_type, "count": expected_count}
    if not isinstance(accelerators, list) or expected_acc not in accelerators:
      raise SmokeError(
          f"GPU job {job1_id} status missing expected accelerator"
          f" {expected_acc!r}: {job1_final!r}"
      )
  ctx.record("get_batch_job", f"{job1_id} reached SUCCEEDED")
  return job1_id, (expected_gpu[1] if expected_gpu is not None else None)


def _verify_job1_outputs_and_logs(
    ctx: _RunContext, job1_id: str, expected_gpu_count: int | None = None
) -> None:
  # 8. list_job_outputs.
  outputs = ctx.call_tool("list_job_outputs", {"job_id": job1_id})
  objects = outputs.get("objects")
  if not isinstance(objects, list):
    raise SmokeError(f"list_job_outputs returned non-list objects: {outputs}")
  ok_obj = _find_output(objects, _OK_FILENAME)
  if ok_obj is None:
    raise SmokeError(
        f"list_job_outputs did not contain {_OK_FILENAME}: {objects}"
    )
  if not ok_obj.get("fetchable_with_gcs_connector") or not isinstance(
      ok_obj.get("read_object"), dict
  ):
    raise SmokeError(
        f"list_job_outputs entry missing connector metadata: {ok_obj}"
    )
  ok_uri = ok_obj["uri"]
  ctx.record(
      "list_job_outputs",
      f"found {ok_uri} ({ok_obj.get('size_bytes')} bytes)",
  )

  # 9. read_output_text.
  read_res = ctx.call_tool(
      "read_output_text", {"job_id": job1_id, "uri": ok_uri}
  )
  if read_res.get("encoding") != "utf-8":
    raise SmokeError(
        f"read_output_text unexpected encoding: {read_res.get('encoding')!r}"
    )
  if read_res.get("truncated") is not False:
    raise SmokeError(f"read_output_text unexpectedly truncated: {read_res}")
  content = read_res.get("content")
  if not isinstance(content, str) or content.strip() != _OK_CONTENT:
    raise SmokeError(
        f"read_output_text expected {_OK_CONTENT!r}, got"
        f" {repr(content)[:_MAX_ERROR_SNIPPET]}"
    )
  ctx.record("read_output_text", f"content={content.strip()!r} (utf-8)")

  if ctx.cfg.gpu:
    gpu_obj = _find_output(objects, _GPU_FILENAME)
    if gpu_obj is None:
      raise SmokeError(
          f"list_job_outputs did not contain {_GPU_FILENAME}: {objects}"
      )
    gpu_read = ctx.call_tool(
        "read_output_text", {"job_id": job1_id, "uri": gpu_obj["uri"]}
    )
    if gpu_read.get("truncated") is not False:
      raise SmokeError(
          "read_output_text gpu.txt unexpectedly truncated:"
          f" truncated={gpu_read.get('truncated')!r},"
          f" size_bytes={gpu_read.get('size_bytes')!r}"
      )
    gpu_content = gpu_read.get("content")
    if gpu_read.get("encoding") != "utf-8" or not isinstance(gpu_content, str):
      raise SmokeError(
          "read_output_text gpu.txt did not report an NVIDIA GPU:"
          f" {repr(gpu_content)[:_MAX_ERROR_SNIPPET]}"
      )
    gpu_lines = [
        line.strip() for line in gpu_content.splitlines() if line.strip()
    ]
    if not gpu_lines or not all("NVIDIA" in line.upper() for line in gpu_lines):
      raise SmokeError(
          "read_output_text gpu.txt did not report an NVIDIA GPU on every line:"
          f" {_sanitize_snippet('; '.join(gpu_lines))!r}"
      )
    if expected_gpu_count is not None and len(gpu_lines) != expected_gpu_count:
      raise SmokeError(
          f"read_output_text gpu.txt reported {len(gpu_lines)} GPU(s), expected"
          f" {expected_gpu_count}: {_sanitize_snippet('; '.join(gpu_lines))!r}"
      )
    ctx.record("gpu_nvidia_smi", _sanitize_snippet("; ".join(gpu_lines)))

  # 10. get_job_logs (retry briefly for Cloud Logging ingestion lag).
  logs_deadline = ctx.clock() + ctx.cfg.logs_timeout_seconds
  log_entries: list[dict[str, Any]] = []
  marker_found = False
  while True:
    logs_res = ctx.call_tool(
        "get_job_logs",
        {"job_id": job1_id, "task_index": 0, "limit": 50},
    )
    raw_entries = logs_res.get("entries")
    if not isinstance(raw_entries, list):
      raise SmokeError(f"get_job_logs returned non-list entries: {logs_res}")
    log_entries = [e for e in raw_entries if isinstance(e, dict)]
    marker_found = any(
        _LOG_MARKER in str(e.get("text", "")) for e in log_entries
    )
    if marker_found:
      break
    remaining = logs_deadline - ctx.clock()
    if remaining <= 0:
      break
    ctx.sleep(min(ctx.cfg.logs_poll_interval_seconds, remaining))
  if not log_entries or not marker_found:
    raise SmokeError(
        f"get_job_logs for {job1_id} did not contain {_LOG_MARKER!r} within"
        f" {ctx.cfg.logs_timeout_seconds:.0f}s (entries={len(log_entries)})"
    )
  ctx.record(
      "get_job_logs",
      f"{len(log_entries)} entry(ies), marker {_LOG_MARKER!r} found",
  )


def _run_job2_cancel_flow(ctx: _RunContext, effective_mode: str) -> None:
  # 11. Job 2: submit + cancel_batch_job -> CANCELLED.
  job2_script = "#!/bin/bash\nset -euo pipefail\nsleep 300\n"
  job2_args = _build_job_args(
      ctx.cfg,
      script=job2_script,
      container_shell_cmd="sleep 300",
      max_retry_count=0,
  )
  job2_id, _, _ = _submit_job(
      ctx,
      effective_mode,
      job2_args,
      on_job_created=ctx.track_active,
  )
  ctx.report.job2_id = job2_id

  cancel_res = _cancel_job(ctx, effective_mode, job2_id)
  if cancel_res.get("job_id") != job2_id:
    reason = cancel_res.get("reason")
    detail = (
        f", reason={reason!r}" if isinstance(reason, str) and reason else ""
    )
    raise SmokeError(
        "cancel_batch_job unexpected response:"
        f" status={cancel_res.get('status')!r},"
        f" job_id={cancel_res.get('job_id')!r}{detail}"
    )
  job2_final = _poll_until_terminal(
      ctx,
      job2_id,
      timeout_seconds=ctx.cfg.cancel_timeout_seconds,
      poll_interval_seconds=min(ctx.cfg.poll_interval_seconds, 10.0),
  )
  ctx.untrack_active(job2_id)
  if job2_final.get("state") != "CANCELLED":
    raise SmokeError(
        f"cancelled job {job2_id} ended in state"
        f" {job2_final.get('state')!r}, expected CANCELLED"
    )
  ctx.record("cancel_batch_job", f"{job2_id} reached CANCELLED")


def run_smoke_test(
    cfg: SmokeConfig,
    token: str,
    *,
    denied_token: str | None = None,
    token_refresher: Callable[[], str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = _default_log,
) -> SmokeReport:
  """Runs the full scripted MCP smoke test against a Batch MCP server."""
  token, denied_token = _validate_smoke_inputs(cfg, token, denied_token)
  health_url, mcp_url = normalize_urls(cfg.url, allow_http=cfg.allow_http)
  ctx = _RunContext(
      client=McpClient(health_url, mcp_url),
      cfg=cfg,
      report=SmokeReport(mode=cfg.mode),
      token=token,
      clock=clock,
      sleep=sleep,
      log=log,
      token_refresher=token_refresher,
  )

  try:
    _run_health_and_auth_checks(ctx, denied_token=denied_token)
    effective_mode = _run_mcp_handshake_and_list_tools(ctx)
    ctx.report.mode = effective_mode
    job1_id, expected_gpu_count = _submit_and_await_job1(ctx, effective_mode)
    _verify_job1_outputs_and_logs(ctx, job1_id, expected_gpu_count)
    _run_job2_cancel_flow(ctx, effective_mode)

    # 12. Stateless session close (DELETE /mcp).
    close_resp = ctx.client.delete_mcp()
    if close_resp.status != 204:
      raise SmokeError(
          f"DELETE /mcp expected HTTP 204, got {close_resp.status}"
      )
    ctx.record("session_close", "DELETE /mcp returned HTTP 204")
    return ctx.report
  finally:
    # Best-effort cancel any still-active smoke job if an error interrupted us.
    for stray_job_id in list(ctx.active_jobs):
      try:
        if _best_effort_cancel(ctx, stray_job_id):
          ctx.log(f"[CLEANUP] requested cancel for active job {stray_job_id}")
        else:
          ctx.log(
              f"[CLEANUP] job {stray_job_id} was not created; nothing to cancel"
          )
      except SmokeError as e:
        ctx.log(f"[CLEANUP] failed to cancel active job {stray_job_id}: {e}")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
  """Parses CLI flags for the Batch MCP smoke test."""
  parser = argparse.ArgumentParser(
      description=(
          "End-to-end scripted MCP smoke test for a deployed csw_batch_mcp"
          " server (run against a dedicated test deployment whose"
          " ALLOWED_CLIENT_IDS includes the token's OAuth client ID)."
      )
  )
  parser.add_argument(
      "--url",
      required=True,
      help=(
          "Server base URL (load balancer HTTPS URL, or https://...run.app if"
          " direct ingress is enabled on the test service) or full /mcp"
          " endpoint URL."
      ),
  )
  parser.add_argument(
      "--output-uri",
      required=True,
      help="Allowed gs://bucket/prefix URI for smoke test job outputs.",
  )
  parser.add_argument(
      "--mode",
      choices=("auto", "platform", "chat"),
      default="auto",
      help="Expected confirmation mode (default: auto-detect from tools/list).",
  )
  parser.add_argument(
      "--token-cmd",
      help=(
          "Command printing an allowed Google OAuth access token to stdout"
          ' (e.g. "gcloud auth print-access-token"; its OAuth client ID `azp`'
          " must be in the test server's ALLOWED_CLIENT_IDS)."
      ),
  )
  parser.add_argument(
      "--token-env",
      default="MCP_BEARER_TOKEN",
      help=(
          "Environment variable holding the allowed bearer token when"
          " --token-cmd is omitted (default: MCP_BEARER_TOKEN)."
      ),
  )
  parser.add_argument(
      "--denied-token-cmd",
      help=(
          "Optional command printing a valid Google OAuth token (with `azp` in"
          " the test server's ALLOWED_CLIENT_IDS and `openid` and `email`"
          " scopes) whose user is NOT in"
          " ALLOWED_USERS/ALLOWED_DOMAINS/ALLOWED_GROUPS (expects HTTP 403)."
      ),
  )
  parser.add_argument(
      "--denied-token-env",
      default="MCP_DENIED_BEARER_TOKEN",
      help=(
          "Environment variable holding a denied caller's bearer token when"
          " --denied-token-cmd is omitted (default: MCP_DENIED_BEARER_TOKEN)."
      ),
  )
  parser.add_argument(
      "--require-denied-check",
      action="store_true",
      help="Fail instead of skipping if no denied-caller token is configured.",
  )
  parser.add_argument(
      "--machine-type",
      help=(
          "Optional Compute Engine machine type (uses server default, or"
          f" {_DEFAULT_GPU_MACHINE_TYPE} when --gpu is set)."
      ),
  )
  parser.add_argument(
      "--container-image",
      help=(
          "Optional container image to run instead of a host bash script"
          " (required when ALLOW_SCRIPTS=false or --gpu is set)."
      ),
  )
  parser.add_argument(
      "--gpu",
      action="store_true",
      help=(
          "Submit two 1-task on-demand GPU jobs (Job 1 runs nvidia-smi and"
          " writes gpu.txt + ok.txt; Job 2 is cancelled). Defaults"
          f" --machine-type to {_DEFAULT_GPU_MACHINE_TYPE} and --timeout to"
          f" {int(_DEFAULT_GPU_JOB_TIMEOUT_SECONDS)}s; requires"
          " --container-image."
      ),
  )
  parser.add_argument(
      "--poll-interval",
      type=float,
      default=15.0,
      help="Seconds between get_batch_job polls (default: 15).",
  )
  parser.add_argument(
      "--timeout",
      type=float,
      default=None,
      help=(
          "Seconds to wait for job 1 to reach SUCCEEDED (default:"
          f" {int(_DEFAULT_JOB_TIMEOUT_SECONDS)}, or"
          f" {int(_DEFAULT_GPU_JOB_TIMEOUT_SECONDS)} with --gpu)."
      ),
  )
  parser.add_argument(
      "--cancel-timeout",
      type=float,
      default=180.0,
      help="Seconds to wait for job 2 to reach CANCELLED (default: 180).",
  )
  parser.add_argument(
      "--logs-timeout",
      type=float,
      default=60.0,
      help=(
          "Seconds to wait for Cloud Logging task logs to appear (default: 60)."
      ),
  )
  parser.add_argument(
      "--allow-http",
      action="store_true",
      help="Allow non-HTTPS URLs (for local testing only).",
  )
  return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entrypoint."""
  args = parse_args(argv)
  try:
    token = resolve_token(
        cmd=args.token_cmd, env_var=args.token_env, label="allowed token"
    )
    if not token:
      raise SmokeError(
          "no allowed bearer token provided: pass --token-cmd or set"
          f" {args.token_env}"
      )
    denied_token = resolve_token(
        cmd=args.denied_token_cmd,
        env_var=args.denied_token_env,
        label="denied token",
    )
    job_timeout = (
        args.timeout
        if args.timeout is not None
        else (
            _DEFAULT_GPU_JOB_TIMEOUT_SECONDS
            if args.gpu
            else _DEFAULT_JOB_TIMEOUT_SECONDS
        )
    )
    cfg = SmokeConfig(
        url=args.url,
        output_uri=args.output_uri,
        mode=args.mode,
        machine_type=args.machine_type,
        container_image=args.container_image,
        gpu=args.gpu,
        poll_interval_seconds=args.poll_interval,
        job_timeout_seconds=job_timeout,
        cancel_timeout_seconds=args.cancel_timeout,
        logs_timeout_seconds=args.logs_timeout,
        allow_http=args.allow_http,
        require_denied_check=args.require_denied_check,
    )
    def _refresh_token() -> str:
      refreshed = resolve_token(
          cmd=args.token_cmd, env_var=args.token_env, label="allowed token"
      )
      if not refreshed:
        raise SmokeError("allowed token refresh returned no token")
      return refreshed

    token_refresher = _refresh_token if args.token_cmd is not None else None
    report = run_smoke_test(
        cfg,
        token,
        denied_token=denied_token,
        token_refresher=token_refresher,
    )
  except SmokeError as e:
    print(f"[FAIL] {e}", file=sys.stderr)
    return 1

  passed = sum(1 for s in report.steps if s.status == "PASS")
  skipped = sum(1 for s in report.steps if s.status == "SKIP")
  print(
      f"\nSMOKE TEST PASSED ({passed} passed, {skipped} skipped,"
      f" mode={report.mode})"
  )
  if report.job1_output_uri:
    print(f"Job 1 ({report.job1_id}) outputs: {report.job1_output_uri}")
  if report.job2_id:
    print(f"Job 2 ({report.job2_id}) cancelled.")
  return 0


if __name__ == "__main__":
  sys.exit(main())
