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

"""MCP JSON-RPC dispatcher and stateless streamable HTTP server."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import concurrent.futures
import http.server
import json
import logging
import math
import os
import re
import secrets
import signal
import sys
import threading
import time
from typing import Any, Protocol

from . import auth
from . import config
from . import groups
from . import jobs
from . import tools

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_NAME = "hpc-mcp"
SERVER_VERSION = "0.1.0"

MAX_BODY_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_BATCH = 20
REQUEST_DEADLINE_SECONDS = 60.0
DEFAULT_MAX_WORKERS = 64
_MAX_USER_AGENT_LOG = 200
_MAX_PATH_LOG = 128
_MAX_CHUNK_LINE_BYTES = 128
_MAX_TRAILER_LINES = 32
_MAX_TRAILER_LINE_BYTES = 4096

_CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,10}")
_CHUNK_SIZE_RE = re.compile(r"[0-9a-fA-F]{1,8}")
_SESSION_ID_RE = re.compile(r"[!-~]{1,128}")
_TRACE_ID_RE = re.compile(r"[0-9a-fA-F]{8,32}")
_KNOWN_AUTH_SCHEMES = frozenset({"none", "bearer", "basic"})
_LOGGED_HTTP_METHODS = frozenset({"GET", "POST", "DELETE", "-"})
_LOGGED_METHODS = frozenset({
    "initialize",
    "notifications/initialized",
    "ping",
    "tools/call",
    "tools/list",
})


class _PayloadTooLargeError(Exception):
  """Decoded HTTP request body exceeded `MAX_BODY_BYTES`."""


class _MalformedChunkedBodyError(Exception):
  """HTTP chunked transfer framing was malformed or truncated."""


class _JsonFormatter(logging.Formatter):
  """Formats log records as single-line JSON for Cloud Run / Cloud Logging."""

  def format(self, record: logging.LogRecord) -> str:
    message = record.getMessage()
    if record.exc_info:
      exc_text = self.formatException(record.exc_info)
      message = f"{message}\n{exc_text}" if message else exc_text
    return json.dumps(
        {"severity": record.levelname, "message": message},
        allow_nan=False,
    )


def configure_logging(level: int = logging.INFO) -> None:
  """Configures root logging to emit single-line JSON records on stdout."""
  handler = logging.StreamHandler(sys.stdout)
  handler.setFormatter(_JsonFormatter())
  logging.basicConfig(level=level, handlers=[handler], force=True)


def _is_valid_rpc_id(value: Any) -> bool:
  if value is None or isinstance(value, str):
    return True
  if isinstance(value, bool):
    return False
  if isinstance(value, int):
    return True
  return isinstance(value, float) and math.isfinite(value)


def _request_id(headers: Any) -> str:
  """Derives a safe per-request correlation ID for server logs."""
  trace = headers.get("X-Cloud-Trace-Context", "")
  if isinstance(trace, str):
    prefix = trace.split("/", 1)[0].strip()
    if _TRACE_ID_RE.fullmatch(prefix):
      return prefix
  return secrets.token_hex(8)


def server_info() -> dict[str, str]:
  """Returns the MCP serverInfo payload."""
  return {"name": SERVER_NAME, "version": SERVER_VERSION}


class TokenCheckerProtocol(Protocol):
  """Interface for verifying caller bearer tokens."""

  def check(self, token: str) -> str:
    """Returns the verified caller email, or raises `config.AuthError`."""


def _rpc_result(message_id: Any, result: dict[str, Any]) -> dict[str, Any]:
  return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _rpc_error(message_id: Any, code: int, message: str) -> dict[str, Any]:
  return {
      "jsonrpc": "2.0",
      "id": message_id,
      "error": {"code": code, "message": message},
  }


def _tool_text(text: str, error: bool = False) -> dict[str, Any]:
  return {"content": [{"type": "text", "text": text}], "isError": error}


def _log_method_name(message: Any) -> str:
  if isinstance(message, dict):
    method = message.get("method")
    if isinstance(method, str) and method in _LOGGED_METHODS:
      return method
  return "<other>"


class McpApp:
  """Dispatches JSON-RPC MCP messages. Transport-independent for testing.

  Attributes:
    cfg: Validated immutable deployment configuration.
    checker: Caller OAuth token verifier.
    sa_token: Runtime service-account access-token provider.
  """

  def __init__(
      self,
      cfg: config.Config,
      checker: TokenCheckerProtocol,
      sa_token: Callable[[], str] | None = None,
  ):
    """Initializes the MCP application with config, checker, and SA token."""
    self.cfg = cfg
    self.checker = checker
    self.sa_token = sa_token or auth.MetadataToken()

  def authenticate(self, token: str) -> str:
    """Returns the caller's verified email, or raises `config.AuthError`."""
    return self.checker.check(token)

  def handle(
      self, message: Any, user: str, deadline: float | None = None
  ) -> dict[str, Any] | None:
    """Handles one JSON-RPC message.

    Args:
      message: Decoded JSON-RPC request, response, or notification object.
      user: Verified caller email returned by `authenticate()`.
      deadline: Optional monotonic deadline shared across a batched request.

    Returns:
      A JSON-RPC response dict, or `None` when `message` is a notification
      (no `id` field) or a JSON-RPC response object (`result`/`error` without
      `method`).
    """
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
      return _rpc_error(None, -32600, "invalid JSON-RPC request")
    if "method" not in message and ("result" in message or "error" in message):
      return None
    method = message.get("method")
    if not isinstance(method, str) or not method:
      raw_id = message.get("id")
      safe_id = raw_id if _is_valid_rpc_id(raw_id) else None
      return _rpc_error(safe_id, -32600, "invalid JSON-RPC request")
    if "id" not in message:
      return None
    message_id = message.get("id")
    if not _is_valid_rpc_id(message_id):
      return _rpc_error(None, -32600, "invalid JSON-RPC request")
    raw_params = message.get("params")
    params = {} if raw_params is None else raw_params
    if not isinstance(params, dict):
      return _rpc_error(message_id, -32602, "params must be an object")
    if method == "initialize":
      requested = params.get("protocolVersion")
      version = (
          requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
      )
      if tools.write_tools_disabled(self.cfg):
        instructions = (
            "Inspects Cloud Batch jobs in the configured GCP project using"
            " get_batch_job, list_batch_jobs, get_job_logs, list_job_outputs,"
            " and read_output_text."
        )
      elif (
          self.cfg.require_confirmation
          and self.cfg.confirmation_mode == "platform"
      ):
        instructions = (
            "Runs Cloud Batch jobs in the configured GCP project. Always call"
            " preview_batch_job first, show its summary and cost estimate to"
            " the user in chat, then immediately call submit_batch_job with the"
            " exact same job arguments plus confirmation_token, max_cost_usd,"
            " and the card_fields entries verbatim (the platform permission"
            " card is the user's approval; do not wait for a separate chat"
            " 'yes'). Cancel with a single cancel_batch_job call. Poll"
            " get_batch_job until terminal, then list_job_outputs and"
            " read_output_text or the Cloud Storage connector's read_object."
            " For multi-task jobs, run a 1-task pilot first and pass its"
            " job_id as pilot_job_id."
        )
      else:
        instructions = (
            "Runs Cloud Batch jobs in the configured GCP project. Submit with"
            " submit_batch_job, poll get_batch_job, then list_job_outputs and"
            " read_output_text or the Cloud Storage connector's read_object."
        )
        if (
            self.cfg.require_confirmation
            and self.cfg.confirmation_mode == "chat"
        ):
          instructions += (
              " submit_batch_job and cancel_batch_job use a two-step flow: the"
              " first call returns a summary and confirmation_token; show the"
              " summary to the user and pass confirmation_token only after"
              " their explicit approval in chat."
          )
      return _rpc_result(
          message_id,
          {
              "protocolVersion": version,
              "capabilities": {"tools": {"listChanged": False}},
              "serverInfo": server_info(),
              "instructions": instructions,
          },
      )
    if method == "ping":
      return _rpc_result(message_id, {})
    if method == "tools/list":
      return _rpc_result(message_id, tools.tools_list_result(self.cfg))
    if method == "tools/call":
      return _rpc_result(message_id, self._call(params, user, deadline))
    return _rpc_error(message_id, -32601, f"method {method[:64]!r} not found")

  def _call(
      self,
      params: dict[str, Any],
      user: str,
      deadline: float | None = None,
  ) -> dict[str, Any]:
    raw_name = params.get("name")
    tool = (
        tools.TOOLS_BY_NAME.get(raw_name) if isinstance(raw_name, str) else None
    )
    if not tool or tool not in tools.enabled_tools(self.cfg):
      label = repr(raw_name[:64]) if isinstance(raw_name, str) else "<invalid>"
      return _tool_text(f"unknown tool {label}", error=True)
    raw_args = params.get("arguments")
    args = {} if raw_args is None else raw_args
    if not isinstance(args, dict):
      return _tool_text("arguments must be an object", error=True)
    user_hash = auth.user_audit_hash(user)
    try:
      sa_token = self.sa_token()
      result = tool["fn"](self.cfg, sa_token, user, args, deadline=deadline)
    except config.ToolError as e:
      http_status = e.status if isinstance(e, jobs.HttpToolError) else None
      logging.info("tool %s user_hash=%s error", tool["name"], user_hash)
      logging.debug(
          "tool %s user_hash=%s error_type=%s http_status=%s",
          tool["name"],
          user_hash,
          type(e).__name__,
          http_status if http_status is not None else "-",
      )
      return _tool_text(str(e), error=True)
    result_status = result.get("status") if isinstance(result, dict) else None
    status = (
        result_status
        if result_status in ("confirmation_required", "preview_ready")
        else "ok"
    )
    logging.info("tool %s user_hash=%s %s", tool["name"], user_hash, status)
    return {
        "content": [{"type": "text", "text": json.dumps(result, indent=1)}],
        "structuredContent": result,
    }


class McpHttpServer(http.server.HTTPServer):
  """Bounded-concurrency threaded HTTP server carrying the `McpApp` instance.

  Attributes:
    app: The `McpApp` instance serving incoming requests.
    max_workers: Maximum concurrent connection handler threads.
  """

  def __init__(
      self,
      server_address: tuple[str, int],
      request_handler_class: type[http.server.BaseHTTPRequestHandler],
      app: McpApp,
      max_workers: int = DEFAULT_MAX_WORKERS,
  ):
    """Initializes the HTTP server bound to `server_address`."""
    self.app = app
    self.max_workers = max_workers
    self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    super().__init__(server_address, request_handler_class)

  def _handle_request_worker(self, request: Any, client_address: Any) -> None:
    try:
      self.finish_request(request, client_address)
    except Exception:  # pylint: disable=broad-except
      self.handle_error(request, client_address)
    finally:
      self.shutdown_request(request)

  def process_request(self, request: Any, client_address: Any) -> None:
    try:
      self._pool.submit(self._handle_request_worker, request, client_address)
    except RuntimeError:
      self.shutdown_request(request)

  def server_close(self) -> None:
    super().server_close()
    self._pool.shutdown(wait=True)

  def handle_error(self, request: Any, client_address: Any) -> None:
    del request, client_address
    # A client that drops or stalls its connection is routine, not a crash.
    if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
      logging.debug("client connection dropped")
      return
    logging.exception("unhandled HTTP server error")


class Handler(http.server.BaseHTTPRequestHandler):
  """Stateless streamable HTTP handler for `/mcp` and health checks.

  Origin headers are not enforced because every POST request is authenticated
  with an explicit OAuth Bearer token rather than browser cookies.
  """

  server: McpHttpServer
  protocol_version = "HTTP/1.1"
  # Seconds a connection may sit idle or trickle a request before it is closed.
  timeout = 30

  def handle_expect_100(self) -> bool:
    """Defers `100 Continue` until `do_POST` completes auth and size checks."""
    return True

  def send_error(
      self,
      code: int,
      message: str | None = None,
      explain: str | None = None,
  ) -> None:
    """Closes keep-alive connections on protocol or method errors."""
    self.close_connection = True
    super().send_error(code, message, explain)

  def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
    """Logs only HTTP method, query-stripped path, and status code."""
    del size
    raw_command = getattr(self, "command", "-") or "-"
    command = raw_command if raw_command in _LOGGED_HTTP_METHODS else "<other>"
    raw_path = getattr(self, "path", "") or ""
    path = raw_path.split("?", 1)[0][:_MAX_PATH_LOG]
    logging.debug("http %s path=%r status=%s", command, path, code)

  # pylint: disable=redefined-builtin
  def log_error(self, format: str, *args: Any) -> None:
    """Suppresses raw malformed request lines from debug logs."""
    del format, args
    logging.debug("http protocol error")

  def log_message(self, format: str, *args: Any) -> None:
    del format, args

  # pylint: enable=redefined-builtin

  def _header_values(self, name: str) -> list[str]:
    get_all = getattr(self.headers, "get_all", None)
    if callable(get_all):
      return list(get_all(name) or [])
    if name in self.headers:
      return [str(self.headers[name])]
    return []

  def _send(
      self,
      code: int,
      body: Any = None,
      headers: Mapping[str, str] | None = None,
  ) -> None:
    data = (
        b""
        if body is None
        else json.dumps(body, allow_nan=False).encode("utf-8")
    )
    # Close after every response so idle HTTP/1.1 keep-alive sockets cannot pin
    # bounded worker threads or stall SIGTERM drain; Cloud Run / ALB handle
    # client-facing keep-alive.
    self.close_connection = True
    response_headers = dict(headers or {})
    if not any(k.lower() == "connection" for k in response_headers):
      response_headers["Connection"] = "close"
    self.send_response(code)
    for key, value in response_headers.items():
      self.send_header(key, value)
    if body is not None:
      self.send_header("Content-Type", "application/json")
    if code != 204:
      self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    if data:
      self.wfile.write(data)

  def _send_sse(self, body: Any, headers: Mapping[str, str]) -> None:
    encoded = json.dumps(body, allow_nan=False)
    data = f"event: message\ndata: {encoded}\n\n".encode("utf-8")
    self.close_connection = True
    response_headers = dict(headers)
    if not any(k.lower() == "connection" for k in response_headers):
      response_headers["Connection"] = "close"
    self.send_response(200)
    for key, value in response_headers.items():
      self.send_header(key, value)
    self.send_header("Content-Type", "text/event-stream")
    self.send_header("Cache-Control", "no-cache")
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  def _read_chunked_body(self, max_bytes: int) -> bytes:
    """Reads a strictly framed HTTP/1.1 chunked body up to `max_bytes`."""
    chunks: list[bytes] = []
    total = 0
    while True:
      size_line = self.rfile.readline(_MAX_CHUNK_LINE_BYTES + 1)
      if (
          not size_line.endswith(b"\r\n")
          or len(size_line) > _MAX_CHUNK_LINE_BYTES
      ):
        raise _MalformedChunkedBodyError("invalid chunk size line")
      size_token = size_line[:-2].split(b";", 1)[0].rstrip(b" \t")
      try:
        size_str = size_token.decode("ascii")
      except UnicodeDecodeError:
        raise _MalformedChunkedBodyError("non-ASCII chunk size") from None
      if not _CHUNK_SIZE_RE.fullmatch(size_str):
        raise _MalformedChunkedBodyError("invalid chunk size")
      chunk_size = int(size_str, 16)
      if chunk_size == 0:
        for _ in range(_MAX_TRAILER_LINES + 1):
          trailer = self.rfile.readline(_MAX_TRAILER_LINE_BYTES + 1)
          if (
              not trailer.endswith(b"\r\n")
              or len(trailer) > _MAX_TRAILER_LINE_BYTES
          ):
            raise _MalformedChunkedBodyError("invalid chunk trailer")
          if trailer == b"\r\n":
            return b"".join(chunks)
        raise _MalformedChunkedBodyError("too many chunk trailers")
      if total + chunk_size > max_bytes:
        raise _PayloadTooLargeError("chunked body exceeds limit")
      chunk = self.rfile.read(chunk_size)
      if len(chunk) != chunk_size:
        raise _MalformedChunkedBodyError("incomplete chunk payload")
      crlf = self.rfile.read(2)
      if crlf != b"\r\n":
        raise _MalformedChunkedBodyError("missing chunk CRLF")
      chunks.append(chunk)
      total += chunk_size

  def do_GET(self) -> None:  # pylint: disable=invalid-name
    """Serves health checks on `/` and `/healthz`; 405 elsewhere."""
    path = self.path.split("?", 1)[0]
    if path in ("/", "/healthz"):
      self._send(200, {"server": server_info()})
    else:
      allow = "POST, DELETE" if path == "/mcp" else "POST"
      self._send(405, None, {"Allow": allow})

  def do_DELETE(self) -> None:  # pylint: disable=invalid-name
    """Accepts stateless MCP session-close `DELETE /mcp` as HTTP 204."""
    path = self.path.split("?", 1)[0]
    if path == "/mcp":
      self._send(204, None)
    elif path in ("/", "/healthz"):
      self._send(405, None, {"Allow": "GET"})
    else:
      self._send(405, None, {"Allow": "POST"})

  def do_POST(self) -> None:  # pylint: disable=invalid-name
    """Authenticates and dispatches JSON-RPC POST requests to `/mcp`."""
    if self.path.split("?", 1)[0] != "/mcp":
      self._send(404, {"error": "not found"})
      return
    req_id = _request_id(self.headers)
    auth_headers = self._header_values("Authorization")
    if len(auth_headers) == 1:
      auth_header = auth_headers[0]
      token = (
          auth_header[7:].strip()
          if auth_header.lower().startswith("bearer ")
          else ""
      )
      scheme = auth_header.split(" ", 1)[0].lower() if auth_header else "none"
    elif len(auth_headers) > 1:
      # Duplicate Authorization headers are ambiguous; fail closed.
      token = ""
      scheme = "other"
    else:
      token = ""
      scheme = "none"
    # Which credentials the caller attached, by header name and scheme only.
    # The scheme is logged only when it is a known word, so a token sent
    # without one cannot end up in the log.
    if scheme not in _KNOWN_AUTH_SCHEMES:
      scheme = "other"
    logging.debug(
        "request req_id=%s auth=%s headers=%s ua=%r",
        req_id,
        scheme,
        sorted(key.lower() for key in self.headers.keys()),
        self.headers.get("User-Agent", "")[:_MAX_USER_AGENT_LOG],
    )
    # Authenticate before reading or parsing the body, so an anonymous caller
    # costs one token verification at most.
    try:
      user = self.server.app.authenticate(token)
    except config.AuthError as e:
      logging.warning(
          "auth denied: req_id=%s status=%d reason=%s",
          req_id,
          e.status,
          e.reason,
      )
      headers = {}
      if e.www_authenticate:
        headers["WWW-Authenticate"] = e.www_authenticate
      self._send(e.status, _rpc_error(None, -32001, str(e)), headers)
      return
    except Exception:  # pylint: disable=broad-except
      logging.exception("auth checker failed: req_id=%s", req_id)
      self._send(
          503,
          _rpc_error(
              None, -32001, "could not verify the access token right now."
          ),
      )
      return
    te_headers = self._header_values("Transfer-Encoding")
    lengths = self._header_values("Content-Length")
    if te_headers:
      codings: list[str] = []
      for hdr in te_headers:
        for part in hdr.split(","):
          token_part = part.strip().lower()
          if token_part:
            codings.append(token_part)
      if codings != ["chunked"]:
        self._send(
            501, _rpc_error(None, -32600, "Transfer-Encoding is not supported")
        )
        return
      if lengths:
        self._send(
            400,
            _rpc_error(
                None,
                -32600,
                "Transfer-Encoding and Content-Length cannot both be set",
            ),
        )
        return
      if self.headers.get("Expect", "").lower() == "100-continue":
        self.send_response_only(100)
        self.end_headers()
      try:
        raw_body = self._read_chunked_body(MAX_BODY_BYTES)
      except _PayloadTooLargeError:
        self._send(413, _rpc_error(None, -32600, "request too large"))
        return
      except _MalformedChunkedBodyError:
        self._send(400, _rpc_error(None, -32700, "malformed chunked body"))
        return
      if not raw_body:
        self._send(400, _rpc_error(None, -32600, "request body required"))
        return
    else:
      raw_length = lengths[0].strip() if len(lengths) == 1 else ""
      if not _CONTENT_LENGTH_RE.fullmatch(raw_length):
        self._send(411, _rpc_error(None, -32600, "Content-Length required"))
        return
      length = int(raw_length)
      if length > MAX_BODY_BYTES:
        self._send(413, _rpc_error(None, -32600, "request too large"))
        return
      if length <= 0:
        self._send(400, _rpc_error(None, -32600, "request body required"))
        return
      if self.headers.get("Expect", "").lower() == "100-continue":
        self.send_response_only(100)
        self.end_headers()
      raw_body = self.rfile.read(length)
      if len(raw_body) != length:
        self._send(400, _rpc_error(None, -32700, "incomplete request body"))
        return
    try:
      payload = json.loads(
          raw_body,
          parse_constant=config.reject_json_constant,
          parse_float=config.parse_finite_float,
      )
    except (ValueError, RecursionError):
      self._send(400, _rpc_error(None, -32700, "parse error"))
      return
    if isinstance(payload, list):
      if not payload or len(payload) > MAX_BATCH:
        self._send(
            400,
            _rpc_error(
                None, -32600, f"a batch must hold 1 to {MAX_BATCH} messages"
            ),
        )
        return
      messages = payload
    else:
      messages = [payload]
    logging.info(
        "mcp request: req_id=%s user_hash=%s methods=%s",
        req_id,
        auth.user_audit_hash(user),
        [_log_method_name(msg) for msg in messages],
    )
    # Echoed back in a response header, so only printable ASCII is reused.
    session = self.headers.get("Mcp-Session-Id", "")
    if not _SESSION_ID_RE.fullmatch(session):
      session = secrets.token_hex(16)
    deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
    responses: list[dict[str, Any]] = []
    total_bytes = 2
    try:
      for msg in messages:
        if time.monotonic() >= deadline:
          self._send(
              504,
              _rpc_error(None, -32000, "request time budget exceeded"),
          )
          return
        resp = self.server.app.handle(msg, user, deadline=deadline)
        if resp is not None:
          encoded_len = len(json.dumps(resp).encode("utf-8"))
          if total_bytes + encoded_len + 1 > MAX_RESPONSE_BYTES:
            self._send(
                413,
                _rpc_error(None, -32000, "response exceeds size limit"),
            )
            return
          total_bytes += encoded_len + 1
          responses.append(resp)
    except Exception:  # pylint: disable=broad-except
      logging.exception("internal error: req_id=%s", req_id)
      self._send(500, _rpc_error(None, -32603, "internal error"))
      return
    headers = {"Mcp-Session-Id": session}
    if not responses:
      self._send(202, None, headers)
      return
    body = responses if isinstance(payload, list) else responses[0]
    if "text/event-stream" in self.headers.get("Accept", ""):
      self._send_sse(body, headers)
    else:
      self._send(200, body, headers)


def serve(
    port: int,
    app: McpApp,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> None:
  """Starts the HTTP server on `port` and drains cleanly on SIGTERM/SIGINT."""
  server = McpHttpServer(("", port), Handler, app, max_workers=max_workers)
  stopping = threading.Event()

  def _handle_shutdown(signum: int, frame: Any) -> None:
    del frame
    if stopping.is_set():
      return
    stopping.set()

    def _shutdown() -> None:
      logging.info("received signal %d; draining in-flight requests", signum)
      server.shutdown()

    threading.Thread(target=_shutdown, daemon=True).start()

  if threading.current_thread() is threading.main_thread():
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

  logging.info(
      "hpc-mcp listening on :%d for project %s (max_workers=%d)",
      port,
      app.cfg.project,
      max_workers,
  )
  try:
    server.serve_forever()
  finally:
    server.server_close()


def build_app(env: Mapping[str, str]) -> McpApp:
  """Returns the `McpApp` for a deployment, or exits if its config is unsafe."""
  try:
    cfg = config.Config.from_env(env)
  except ValueError as e:
    sys.exit(f"refusing to start: {e}")
  logging.info(
      "allowlist configured: %d user(s), %d domain(s), %d group(s)",
      len(cfg.allowed_users),
      len(cfg.allowed_domains),
      len(cfg.allowed_groups),
  )
  if cfg.gpu_machine_types:
    logging.info(
        "GPU machine types enabled: %s (gpu_vm_image=%s, max_gpu_tasks=%d,"
        " max_gpu_parallelism=%d, max_gpu_cost_usd=%s)",
        ",".join(cfg.gpu_machine_types),
        cfg.gpu_vm_image,
        cfg.effective_max_gpu_tasks,
        cfg.effective_max_gpu_parallelism,
        f"{cfg.max_gpu_cost_usd:.2f}"
        if cfg.max_gpu_cost_usd is not None
        else "unset",
    )
    if cfg.gpu_vm_image == "cos":
      logging.warning(
          "GPU_VM_IMAGE=cos enabled: Cloud Batch runs Container-Optimized OS"
          " GPU containers with --privileged and overrides ENTRYPOINT; restrict"
          " GPU deployments to mutually trusted cohorts and trusted inputs"
      )
  if not cfg.allowed_image_prefixes:
    logging.warning(
        "ALLOWED_IMAGE_PREFIXES is empty: jobs may pull any container image"
        " reachable from the job subnet"
    )
  elif cfg.allow_scripts:
    logging.warning(
        "ALLOW_SCRIPTS=true with ALLOWED_IMAGE_PREFIXES set: host script jobs"
        " bypass container image allowlisting"
    )
  if cfg.require_confirmation and not cfg.confirmation_key_configured:
    logging.warning(
        "CONFIRMATION_KEY is not set: using an ephemeral per-instance key;"
        " confirmation tokens will fail across restarts or multiple instances"
    )
  if cfg.require_confirmation and cfg.confirmation_mode == "platform":
    logging.warning(
        "CONFIRMATION_MODE=platform active: ensure the connector policy is set"
        " to Ask on submit_batch_job and cancel_batch_job"
    )
  if any(
      in_bkt == out_bkt
      and (in_pfx.startswith(out_pfx) or out_pfx.startswith(in_pfx))
      for in_bkt, in_pfx in cfg.allowed_input_locations
      for out_bkt, out_pfx in cfg.allowed_output_locations
  ):
    logging.warning(
        "ALLOWED_INPUT_BUCKETS and ALLOWED_OUTPUT_BUCKETS overlap or are"
        " unsplit: callers can mount other users' job outputs as input_uri;"
        " set separate ALLOWED_INPUT_BUCKETS and ALLOWED_OUTPUT_BUCKETS"
    )
  sa_token = auth.MetadataToken()
  group_checker = groups.GroupChecker(sa_token) if cfg.allowed_groups else None
  checker = auth.TokenChecker(
      cfg.allowed_client_ids,
      cfg.allowed_users,
      cfg.allowed_domains,
      allowed_groups=cfg.allowed_groups,
      group_checker=group_checker,
  )
  return McpApp(cfg, checker, sa_token=sa_token)


def main() -> None:
  """Entrypoint for the Batch MCP server container."""
  configure_logging()
  serve(int(os.environ.get("PORT", "8080")), build_app(os.environ))


if __name__ == "__main__":
  main()
