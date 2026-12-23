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

"""Unit tests for csw_batch_mcp.mcp (no network)."""

from __future__ import annotations

import http.client
import json
import logging
import signal
import socket
import sys
import threading
import unittest
from unittest import mock

from csw_batch_mcp import auth
from csw_batch_mcp import config
from csw_batch_mcp import groups
from csw_batch_mcp import jobs
from csw_batch_mcp import mcp
from csw_batch_mcp import tools

_ENV = {
    "BATCH_PROJECT": "proj",
    "JOB_SERVICE_ACCOUNT": "job@proj.iam.gserviceaccount.com",
    "ALLOWED_BUCKETS": "data-bkt/data/,gs://out-bkt",
    "ALLOWED_CLIENT_IDS": "client-1",
    "ALLOWED_USERS": "u@example.com",
    "BATCH_NETWORK": "projects/proj/global/networks/default",
    "BATCH_SUBNETWORK": "projects/proj/regions/us-central1/subnetworks/default",
}
_TOKEN = "SECRET-ACCESS-TOKEN-12345"


def _cfg(**overrides: str) -> config.Config:
  env = dict(_ENV)
  env.update(overrides)
  return config.Config.from_env(env)


def _encode_chunked(chunks: list[bytes]) -> bytes:
  parts = [
      f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
      for chunk in chunks
  ]
  parts.append(b"0\r\n\r\n")
  return b"".join(parts)


class _FakeChecker:
  """Configurable in-memory token checker for HTTP and dispatcher tests."""

  def __init__(self) -> None:
    self.calls: list[str] = []
    self.outcome: str | Exception = "u@example.com"

  def check(self, token: str) -> str:
    self.calls.append(token)
    if not token:
      raise config.AuthError(401, "unauthorized", "no bearer token", "Bearer")
    if isinstance(self.outcome, Exception):
      raise self.outcome
    return self.outcome


class JsonFormatterTest(unittest.TestCase):

  def test_emits_single_line_json_with_severity_and_traceback(self):
    formatter = mcp._JsonFormatter()
    record = logging.LogRecord(
        name="test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="hello %s",
        args=("world",),
        exc_info=None,
    )
    rendered = formatter.format(record)
    self.assertNotIn("\n", rendered)
    self.assertEqual(
        json.loads(rendered), {"severity": "WARNING", "message": "hello world"}
    )

    try:
      raise RuntimeError("boom")
    except RuntimeError:
      exc_record = logging.LogRecord(
          name="test",
          level=logging.ERROR,
          pathname=__file__,
          lineno=1,
          msg="failed",
          args=(),
          exc_info=sys.exc_info(),
      )
    exc_rendered = formatter.format(exc_record)
    self.assertNotIn("\n", exc_rendered)
    parsed = json.loads(exc_rendered)
    self.assertEqual(parsed["severity"], "ERROR")
    self.assertIn("failed", parsed["message"])
    self.assertIn("RuntimeError: boom", parsed["message"])


class BuildAppTest(unittest.TestCase):

  def test_refuses_to_start_when_unsafe(self):
    for overrides in [
        {"ALLOWED_CLIENT_IDS": ""},
        {"ALLOWED_USERS": ""},
        {"ALLOWED_BUCKETS": ""},
        {"BATCH_PROJECT": ""},
        {"BATCH_NETWORK": "", "BATCH_SUBNETWORK": ""},
        {"ALLOW_EXTERNAL_IP": "true", "BATCH_SUBNETWORK": ""},
    ]:
      with self.subTest(overrides), self.assertRaises(SystemExit) as cm:
        env = dict(_ENV)
        env.update(overrides)
        mcp.build_app(env)
      self.assertIn("refusing to start", str(cm.exception.code))

  def test_logs_allowlist_image_warning_and_wires_auth(self):
    info = {
        "azp": "client-1",
        "expires_in": "3000",
        "email": "u@example.com",
        "email_verified": "true",
        "scope": f"openid {auth.EMAIL_SCOPE}",
    }
    with mock.patch.object(auth, "_tokeninfo", return_value=info):
      with self.assertLogs(level="INFO") as logs:
        app = mcp.build_app(_ENV)
      output = "\n".join(logs.output)
      self.assertIn("1 user(s), 0 domain(s), 0 group(s)", output)
      self.assertIn("ALLOWED_IMAGE_PREFIXES is empty", output)
      self.assertIn("CONFIRMATION_KEY is not set", output)
      self.assertIsInstance(app.checker, auth.TokenChecker)
      self.assertEqual(app.authenticate(_TOKEN), "u@example.com")

      # ALLOWED_GROUPS wires GroupChecker and authorizes members without
      # needing openid/userinfo.
      email_only = dict(info, scope=auth.EMAIL_SCOPE)
      with (
          mock.patch.object(auth, "_tokeninfo", return_value=email_only),
          mock.patch.object(
              auth, "_userinfo", side_effect=AssertionError("unexpected")
          ),
      ):
        groups_app = mcp.build_app(
            dict(_ENV, ALLOWED_USERS="", ALLOWED_GROUPS="hpc@example.com")
        )
        self.assertIsInstance(
            groups_app.checker._group_checker, groups.GroupChecker
        )
        with mock.patch.object(
            groups_app.checker._group_checker,
            "is_member",
            return_value=True,
        ) as is_member:
          self.assertEqual(groups_app.authenticate(_TOKEN), "u@example.com")
        is_member.assert_called_once_with("u@example.com", ("hpc@example.com",))

    with self.assertLogs(level="WARNING") as plat_logs:
      mcp.build_app(
          dict(
              _ENV,
              ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/repo",
              CONFIRMATION_KEY="test-confirmation-key-1234567890",
              CONFIRMATION_MODE="platform",
          )
      )
    self.assertIn(
        "CONFIRMATION_MODE=platform active: ensure the connector policy is set"
        " to Ask on submit_batch_job and cancel_batch_job",
        "\n".join(plat_logs.output),
    )

    with self.assertLogs(level="WARNING") as script_logs:
      mcp.build_app(
          dict(
              _ENV,
              ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/repo",
              ALLOW_SCRIPTS="true",
              CONFIRMATION_KEY="test-confirmation-key-1234567890",
          )
      )
    self.assertIn(
        "ALLOW_SCRIPTS=true with ALLOWED_IMAGE_PREFIXES set",
        "\n".join(script_logs.output),
    )

    with self.assertLogs(level="WARNING") as unsplit_logs:
      mcp.build_app(
          dict(
              _ENV,
              ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/repo",
              CONFIRMATION_KEY="test-confirmation-key-1234567890",
          )
      )
    self.assertIn(
        "ALLOWED_INPUT_BUCKETS and ALLOWED_OUTPUT_BUCKETS overlap or are"
        " unsplit",
        "\n".join(unsplit_logs.output),
    )

    with self.assertLogs(level="WARNING") as overlap_logs:
      mcp.build_app(
          dict(
              _ENV,
              ALLOWED_BUCKETS="gs://bkt/in/,gs://bkt/in/sub/",
              ALLOWED_INPUT_BUCKETS="gs://bkt/in/",
              ALLOWED_OUTPUT_BUCKETS="gs://bkt/in/sub/",
              ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/repo",
              CONFIRMATION_KEY="test-confirmation-key-1234567890",
          )
      )
    self.assertIn(
        "ALLOWED_INPUT_BUCKETS and ALLOWED_OUTPUT_BUCKETS overlap or are"
        " unsplit",
        "\n".join(overlap_logs.output),
    )

    with self.assertNoLogs(level="WARNING"):
      mcp.build_app(
          dict(
              _ENV,
              ALLOWED_BUCKETS="gs://in-bkt/,gs://out-bkt/",
              ALLOWED_INPUT_BUCKETS="gs://in-bkt/",
              ALLOWED_OUTPUT_BUCKETS="gs://out-bkt/",
              ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/repo",
              CONFIRMATION_KEY="test-confirmation-key-1234567890",
          )
      )


class ServeSignalTest(unittest.TestCase):

  def test_serve_registers_sigterm_and_drains_cleanly(self):
    handlers: dict[int, object] = {}

    def fake_signal(signum, handler):
      handlers[signum] = handler

    shutdown_called = threading.Event()
    fake_server = mock.MagicMock()
    fake_server.shutdown.side_effect = shutdown_called.set

    def serve_forever():
      handlers[signal.SIGTERM](signal.SIGTERM, None)
      self.assertTrue(shutdown_called.wait(timeout=5))

    fake_server.serve_forever.side_effect = serve_forever
    app = mcp.McpApp(_cfg(), _FakeChecker())
    with (
        mock.patch.object(mcp, "McpHttpServer", return_value=fake_server),
        mock.patch.object(signal, "signal", side_effect=fake_signal),
        self.assertLogs(level="INFO") as logs,
    ):
      mcp.serve(0, app, max_workers=16)

    self.assertIn(signal.SIGTERM, handlers)
    self.assertIn(signal.SIGINT, handlers)
    fake_server.shutdown.assert_called_once()
    fake_server.server_close.assert_called_once()
    self.assertIn("draining in-flight requests", "\n".join(logs.output))


class McpAppTest(unittest.TestCase):

  def setUp(self):
    super().setUp()
    self.checker = _FakeChecker()
    self.app = mcp.McpApp(_cfg(), self.checker)

  def _handle(self, message):
    return self.app.handle(message, "u@example.com")

  def test_authenticate_uses_checker(self):
    self.assertEqual(self.app.authenticate("tok"), "u@example.com")
    self.assertEqual(self.checker.calls, ["tok"])

  def test_initialize_negotiates_protocol_version(self):
    init = self._handle({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26"},
    })
    self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
    self.assertEqual(init["result"]["serverInfo"], mcp.server_info())
    self.assertEqual(
        init["result"]["capabilities"], {"tools": {"listChanged": False}}
    )

    fallback = self._handle({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "initialize",
        "params": {"protocolVersion": "1999-01-01"},
    })
    self.assertEqual(
        fallback["result"]["protocolVersion"], mcp.PROTOCOL_VERSIONS[0]
    )

    plat_app = mcp.McpApp(
        _cfg(
            CONFIRMATION_MODE="platform",
            CONFIRMATION_KEY="test-confirmation-key-1234567890",
        ),
        self.checker,
        sa_token=lambda: "sa-tok",
    )
    plat_init = plat_app.handle(
        {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}},
        "u@example.com",
    )
    self.assertIn("preview_batch_job", plat_init["result"]["instructions"])
    self.assertIn("card_fields", plat_init["result"]["instructions"])
    self.assertIn("max_cost_usd", plat_init["result"]["instructions"])

    with (
        mock.patch.object(jobs, "google_request"),
        self.assertLogs(level="INFO") as logs,
    ):
      prev_resp = plat_app.handle(
          {
              "jsonrpc": "2.0",
              "id": 4,
              "method": "tools/call",
              "params": {
                  "name": "preview_batch_job",
                  "arguments": {
                      "script": "echo hi",
                      "output_uri": "gs://out-bkt/o",
                  },
              },
          },
          "u@example.com",
      )
    self.assertFalse(prev_resp["result"].get("isError"))
    self.assertEqual(
        prev_resp["result"]["structuredContent"]["status"], "preview_ready"
    )
    log_text = "\n".join(logs.output)
    self.assertIn("tool preview_batch_job", log_text)
    self.assertIn("preview_ready", log_text)
    self.assertNotIn("u@example.com", log_text)
    self.assertNotIn(
        prev_resp["result"]["structuredContent"]["confirmation_token"],
        log_text,
    )

    # READ_ONLY_TOOLS=true overrides platform instructions and hides preview.
    ro_plat = mcp.McpApp(
        _cfg(
            CONFIRMATION_MODE="platform",
            READ_ONLY_TOOLS="true",
            CONFIRMATION_KEY="test-confirmation-key-1234567890",
        ),
        self.checker,
    )
    ro_init = ro_plat.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": {}},
        "u@example.com",
    )
    self.assertNotIn("preview_batch_job", ro_init["result"]["instructions"])

  def test_ping_and_tools_list(self):
    self.assertEqual(
        self._handle({"jsonrpc": "2.0", "id": 1, "method": "ping"})["result"],
        {},
    )
    listed = self._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    self.assertEqual(listed["result"], tools.tools_list_result(self.app.cfg))

  def test_tools_call_uses_sa_token_and_logs_user_hash(self):
    app = mcp.McpApp(_cfg(), self.checker, sa_token=lambda: "sa-tok")
    with (
        mock.patch.object(
            jobs, "google_request", return_value={"jobs": []}
        ) as req,
        self.assertLogs(level="INFO") as logs,
    ):
      resp = app.handle(
          {
              "jsonrpc": "2.0",
              "id": 4,
              "method": "tools/call",
              "params": {"name": "list_batch_jobs", "arguments": {}},
          },
          "u@example.com",
      )
    self.assertFalse(resp["result"].get("isError"))
    self.assertEqual(
        resp["result"]["structuredContent"], {"jobs": [], "truncated": False}
    )
    self.assertEqual(req.call_args[0][2], "sa-tok")
    output = "\n".join(logs.output)
    self.assertIn(f"user_hash={auth.user_audit_hash('u@example.com')}", output)
    self.assertNotIn("u@example.com", output)

    # Non-dict arguments rejected before calling sa_token.
    bad_sa = mock.Mock(side_effect=AssertionError("should not fetch token"))
    app_bad_args = mcp.McpApp(_cfg(), self.checker, sa_token=bad_sa)
    for bad_args in ([], "bad", 0, False):
      with self.subTest(bad_args=bad_args):
        err_resp = app_bad_args.handle(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "list_batch_jobs", "arguments": bad_args},
            },
            "u@example.com",
        )
        self.assertTrue(err_resp["result"]["isError"])
        self.assertIn(
            "arguments must be an object",
            err_resp["result"]["content"][0]["text"],
        )
    bad_sa.assert_not_called()

    # Metadata failure becomes a clean MCP tool error (not an uncaught 500).
    failing_app = mcp.McpApp(
        _cfg(),
        self.checker,
        sa_token=mock.Mock(side_effect=config.ToolError("metadata down")),
    )
    with self.assertLogs(level="DEBUG") as err_logs:
      err_resp = failing_app.handle(
          {
              "jsonrpc": "2.0",
              "id": 6,
              "method": "tools/call",
              "params": {"name": "list_batch_jobs"},
          },
          "u@example.com",
      )
    self.assertTrue(err_resp["result"]["isError"])
    self.assertIn("metadata down", err_resp["result"]["content"][0]["text"])
    err_log_text = "\n".join(err_logs.output)
    self.assertIn("list_batch_jobs", err_log_text)
    self.assertIn("error_type=ToolError", err_log_text)
    self.assertNotIn("metadata down", err_log_text)

  def test_read_only_tools_blocks_write_tool_calls_and_updates_instructions(
      self,
  ):
    ro_app = mcp.McpApp(
        _cfg(READ_ONLY_TOOLS="true"), self.checker, sa_token=lambda: "sa-tok"
    )
    init = ro_app.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        "u@example.com",
    )
    self.assertNotIn("submit_batch_job", init["result"]["instructions"])
    for name in ("submit_batch_job", "cancel_batch_job"):
      with self.subTest(tool=name):
        resp = ro_app.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name, "arguments": {"job_id": "j1"}},
            },
            "u@example.com",
        )
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("unknown tool", resp["result"]["content"][0]["text"])

  def test_unknown_tool_returns_bounded_tool_error(self):
    resp = self._handle({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "t" * 200, "arguments": {}},
    })
    self.assertTrue(resp["result"]["isError"])
    text = resp["result"]["content"][0]["text"]
    self.assertIn("unknown tool", text)
    self.assertLess(len(text), 100)

  def test_notifications_and_client_responses_get_no_response(self):
    self.assertIsNone(
        self._handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    )
    self.assertIsNone(
        self._handle({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    )
    self.assertIsNone(
        self._handle(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x"}}
        )
    )

  def test_valid_rpc_id_types(self):
    for rpc_id in (None, "req-1", 1.5):
      with self.subTest(rpc_id=rpc_id):
        resp = self._handle({"jsonrpc": "2.0", "id": rpc_id, "method": "ping"})
        self.assertEqual(resp, {"jsonrpc": "2.0", "id": rpc_id, "result": {}})

  def test_bad_messages_and_unknown_method(self):
    self.assertEqual(self._handle([1])["error"]["code"], -32600)
    self.assertEqual(
        self._handle({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"][
            "code"
        ],
        -32600,
    )
    for bad_method_msg in [
        {"jsonrpc": "2.0"},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "method": ""},
        {"jsonrpc": "2.0", "id": 1, "method": 123},
        {"jsonrpc": "2.0", "id": {"nested": 1}, "method": "ping"},
        {"jsonrpc": "2.0", "id": [1], "method": "ping"},
        {"jsonrpc": "2.0", "id": True, "method": "ping"},
        {"jsonrpc": "2.0", "id": float("inf"), "method": "ping"},
        {"jsonrpc": "2.0", "id": float("nan"), "method": "ping"},
    ]:
      with self.subTest(msg=bad_method_msg):
        resp = self._handle(bad_method_msg)
        self.assertEqual(resp["error"]["code"], -32600)
        if not isinstance(bad_method_msg.get("id"), int) or isinstance(
            bad_method_msg.get("id"), bool
        ):
          self.assertIsNone(resp["id"])
    for bad_params in ([1], [], "bad", 42):
      with self.subTest(bad_params=bad_params):
        resp = self._handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": bad_params,
        })
        self.assertEqual(resp["error"]["code"], -32602)
    long_method = "x" * 200
    unknown = self._handle({"jsonrpc": "2.0", "id": 1, "method": long_method})
    self.assertEqual(unknown["error"]["code"], -32601)
    self.assertLess(len(unknown["error"]["message"]), 100)


class HttpTest(unittest.TestCase):
  """Drives the real HTTP handler on localhost with a fake token checker."""

  def setUp(self):
    super().setUp()
    self.checker = _FakeChecker()
    self.app = mcp.McpApp(_cfg(), self.checker)
    self.httpd = mcp.McpHttpServer(("127.0.0.1", 0), mcp.Handler, self.app)
    thread = threading.Thread(
        target=self.httpd.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    self.addCleanup(self.httpd.server_close)
    self.addCleanup(self.httpd.shutdown)
    self.port = self.httpd.server_address[1]

  def _raw(self, headers, body: bytes = b""):
    """Sends one raw POST /mcp and returns (status, headers, decoded body)."""
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    self.addCleanup(conn.close)
    conn.putrequest("POST", "/mcp")
    for key, value in headers.items():
      conn.putheader(key, value)
    conn.endheaders()
    if body:
      conn.send(body)
    resp = conn.getresponse()
    data = resp.read()
    content_type = resp.getheader("Content-Type") or ""
    if "application/json" in content_type and data:
      decoded = json.loads(data)
    else:
      decoded = data.decode("utf-8") if data else None
    return resp.status, dict(resp.getheaders()), decoded

  def _post(self, auth: str | None, payload=None, extra_headers=None):
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
        if payload is None
        else payload
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }
    if auth is not None:
      headers["Authorization"] = auth
    if extra_headers:
      headers.update(extra_headers)
    return self._raw(headers, body)

  def test_accepts_valid_token_and_echoes_safe_session_id(self):
    status, headers, body = self._post(
        f"Bearer {_TOKEN}", extra_headers={"Mcp-Session-Id": "sess-1"}
    )
    self.assertEqual(status, 200)
    self.assertEqual(body["result"], tools.tools_list_result(self.app.cfg))
    self.assertEqual(headers["Mcp-Session-Id"], "sess-1")

    status, headers, _ = self._post(
        f"Bearer {_TOKEN}", extra_headers={"Mcp-Session-Id": "has space"}
    )
    self.assertEqual(status, 200)
    self.assertNotEqual(headers["Mcp-Session-Id"], "has space")
    self.assertEqual(len(headers["Mcp-Session-Id"]), 32)

  def test_logs_correlate_req_id_and_user_hash_without_email(self):
    trace_id = "0123456789abcdef0123456789abcdef"
    with self.assertLogs(level="INFO") as logs:
      status, _, _ = self._post(
          f"Bearer {_TOKEN}",
          [
              {"jsonrpc": "2.0", "id": 1, "method": "ping"},
              {"jsonrpc": "2.0", "id": 2, "method": "A" * 500},
          ],
          extra_headers={"X-Cloud-Trace-Context": f"{trace_id}/1;o=1"},
      )
    self.assertEqual(status, 200)
    output = "\n".join(logs.output)
    self.assertNotIn("u@example.com", output)
    self.assertNotIn("AAAA", output)
    self.assertIn(f"req_id={trace_id}", output)
    self.assertIn(f"user_hash={auth.user_audit_hash('u@example.com')}", output)
    self.assertIn("'ping'", output)
    self.assertIn("<other>", output)

  def test_sse_response_when_requested(self):
    status, headers, body = self._post(
        f"Bearer {_TOKEN}",
        extra_headers={"Accept": "application/json, text/event-stream"},
    )
    self.assertEqual(status, 200)
    self.assertEqual(headers["Content-Type"], "text/event-stream")
    self.assertTrue(body.startswith("event: message\ndata: "))
    parsed = json.loads(body.split("data: ", 1)[1].strip())
    self.assertEqual(parsed["result"], tools.tools_list_result(self.app.cfg))

  def test_auth_failures_logged_with_reason_and_no_token(self):
    with self.assertLogs(level="DEBUG") as logs:
      status, headers, body = self._post(None)
      self.assertEqual(status, 401)
      self.assertEqual(headers["WWW-Authenticate"], "Bearer")
      self.assertEqual(body["error"]["code"], -32001)

      # A token sent without a scheme must not reach the log either.
      status, _, _ = self._post(_TOKEN)
      self.assertEqual(status, 401)

      self.checker.outcome = config.AuthError(
          401,
          "unauthorized",
          "azp not allowed",
          'Bearer error="invalid_token"',
      )
      status, headers, body = self._post(f"Bearer {_TOKEN}x")
      self.assertEqual(status, 401)
      self.assertIn("invalid_token", headers["WWW-Authenticate"])
      self.assertNotIn("azp", body["error"]["message"])

      self.checker.outcome = config.AuthError(
          403, "forbidden", "email not allowed"
      )
      status, _, body = self._post(f"Bearer {_TOKEN}y")
      self.assertEqual(status, 403)
      self.assertNotIn("email", body["error"]["message"])

      self.checker.outcome = config.AuthError(
          503, "unavailable", "tokeninfo HTTP 500"
      )
      status, _, _ = self._post(f"Bearer {_TOKEN}z")
      self.assertEqual(status, 503)

      self.checker.outcome = RuntimeError("unexpected checker bug")
      status, _, _ = self._post(f"Bearer {_TOKEN}u")
      self.assertEqual(status, 503)

    output = "\n".join(logs.output)
    self.assertIn("auth=other", output)
    self.assertIn("auth denied:", output)
    self.assertIn("status=401 reason=azp not allowed", output)
    self.assertIn("status=403 reason=email not allowed", output)
    self.assertIn("status=503 reason=tokeninfo HTTP 500", output)
    self.assertNotIn("SECRET", output)

  def test_duplicate_authorization_header_fails_closed(self):
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    self.addCleanup(conn.close)
    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    conn.putrequest("POST", "/mcp")
    conn.putheader("Authorization", f"Bearer {_TOKEN}")
    conn.putheader("Authorization", "Bearer second")
    conn.putheader("Content-Length", str(len(body)))
    conn.endheaders()
    conn.send(body)
    self.assertEqual(conn.getresponse().status, 401)

  def test_body_not_read_before_auth(self):
    # Claims a huge body it never sends; an unauthenticated caller must get
    # 401 straight away rather than the server waiting to read it.
    status, _, _ = self._raw({"Content-Length": "999999999"})
    self.assertEqual(status, 401)

  def test_chunked_transfer_encoding(self):
    auth = {
        "Authorization": f"Bearer {_TOKEN}",
        "Transfer-Encoding": "chunked",
    }
    # Multi-chunk valid request.
    chunked_ok = _encode_chunked(
        [b'{"jsonrpc":"2.0",', b'"id":1,"method":"ping"}']
    )
    status, _, body = self._raw(auth, chunked_ok)
    self.assertEqual(status, 200)
    self.assertEqual(body["result"], {})

    # Chunk extension and trailer header.
    ext_payload = b'{"jsonrpc":"2.0","id":2,"method":"ping"}'
    with_ext = (
        f"{len(ext_payload):x};ext=1\r\n".encode("ascii")
        + ext_payload
        + b"\r\n0\r\nX-Trailer: ok\r\n\r\n"
    )
    status, _, body = self._raw(auth, with_ext)
    self.assertEqual(status, 200)
    self.assertEqual(body["id"], 2)

    # Empty chunked body -> 400.
    status, _, _ = self._raw(auth, b"0\r\n\r\n")
    self.assertEqual(status, 400)

    # Oversized chunked body -> 413.
    oversize = f"{mcp.MAX_BODY_BYTES + 1:x}\r\n".encode("ascii")
    status, _, _ = self._raw(auth, oversize)
    self.assertEqual(status, 413)

    # Malformed chunked body -> 400 (including leading whitespace / bare CR).
    for bad in (
        b"zzzz\r\n",
        b"5\r\nhelloXX",
        b" 5\r\nhello\r\n0\r\n\r\n",
        b"5\r\r\nhello\r\n0\r\n\r\n",
    ):
      with self.subTest(bad=bad):
        status, _, _ = self._raw(auth, bad)
        self.assertEqual(status, 400)

    # Truncated chunk payload on premature EOF -> 400.
    with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
      sock.sendall(
          (
              "POST /mcp HTTP/1.1\r\n"
              f"Host: 127.0.0.1:{self.port}\r\n"
              f"Authorization: Bearer {_TOKEN}\r\n"
              "Transfer-Encoding: chunked\r\n\r\n"
              "10\r\nshort"
          ).encode("utf-8")
      )
      sock.shutdown(socket.SHUT_WR)
      response = b""
      while chunk := sock.recv(4096):
        response += chunk
    self.assertTrue(response.startswith(b"HTTP/1.1 400 "))

    # Both Transfer-Encoding and Content-Length -> 400.
    status, _, _ = self._raw(
        dict(auth, **{"Content-Length": str(len(chunked_ok))}), chunked_ok
    )
    self.assertEqual(status, 400)

    # Unsupported coding -> 501.
    for coding in ("gzip", "gzip, chunked"):
      with self.subTest(coding=coding):
        status, _, _ = self._raw(
            {"Authorization": f"Bearer {_TOKEN}", "Transfer-Encoding": coding}
        )
        self.assertEqual(status, 501)

  def test_body_limits_and_exact_boundary(self):
    auth = {"Authorization": f"Bearer {_TOKEN}"}
    exact_prefix = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    exact_body = exact_prefix + b" " * (mcp.MAX_BODY_BYTES - len(exact_prefix))
    got, _, parsed = self._raw(
        dict(auth, **{"Content-Length": str(mcp.MAX_BODY_BYTES)}), exact_body
    )
    self.assertEqual(got, 200)
    self.assertEqual(parsed["result"], {})

    for name, headers, body, expected_status in [
        ("negative length", {"Content-Length": "-1"}, b"", 411),
        ("signed length", {"Content-Length": "+3"}, b"{}x", 411),
        ("non-int length", {"Content-Length": "abc"}, b"", 411),
        ("missing length", {}, b"", 411),
        (
            "just over limit",
            {"Content-Length": str(mcp.MAX_BODY_BYTES + 1)},
            b"",
            413,
        ),
        ("empty body", {"Content-Length": "0"}, b"", 400),
        ("not json", {"Content-Length": "3"}, b"{{{", 400),
        (
            "deep json",
            {"Content-Length": "200000"},
            b"[" * 100000 + b"]" * 100000,
            400,
        ),
    ]:
      with self.subTest(name):
        got, _, _ = self._raw(dict(auth, **headers), body)
        self.assertEqual(got, expected_status)

  def test_debug_logs_omit_query_params_and_raw_request_line(self):
    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    with self.assertLogs(level="DEBUG") as logs:
      conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
      self.addCleanup(conn.close)
      conn.request(
          "POST",
          f"/mcp?token={_TOKEN}",
          body=body,
          headers={
              "Authorization": f"Bearer {_TOKEN}",
              "Content-Length": f" {len(body)} ",
          },
      )
      resp = conn.getresponse()
      resp.read()
      self.assertEqual(resp.status, 200)
    output = "\n".join(logs.output)
    self.assertNotIn("SECRET", output)
    self.assertNotIn("?token=", output)

  def test_non_finite_json_constants_rejected(self):
    auth = {"Authorization": f"Bearer {_TOKEN}"}
    for raw in (
        b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":1e500,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":-1e500,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":Infinity}}',
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":-Infinity}}',
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":1e400}}',
    ):
      with self.subTest(raw=raw):
        status, _, body = self._raw(
            dict(auth, **{"Content-Length": str(len(raw))}), raw
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32700)

  def test_expect_100_deferred_until_after_auth(self):
    with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
      sock.sendall(
          (
              "POST /mcp HTTP/1.1\r\n"
              f"Host: 127.0.0.1:{self.port}\r\n"
              "Expect: 100-continue\r\n"
              "Content-Length: 40\r\n\r\n"
          ).encode("utf-8")
      )
      response = b""
      while chunk := sock.recv(4096):
        response += chunk
    self.assertTrue(response.startswith(b"HTTP/1.1 401 "))
    self.assertNotIn(b"100 Continue", response)

    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
      sock.sendall(
          (
              "POST /mcp HTTP/1.1\r\n"
              f"Host: 127.0.0.1:{self.port}\r\n"
              f"Authorization: Bearer {_TOKEN}\r\n"
              "Expect: 100-continue\r\n"
              f"Content-Length: {len(body)}\r\n\r\n"
          ).encode("utf-8")
      )
      first = sock.recv(4096)
      self.assertTrue(first.startswith(b"HTTP/1.1 100 "))
      sock.sendall(body)
      second = sock.recv(4096)
    self.assertIn(b"HTTP/1.1 200 ", second)

  def test_http09_get_does_not_crash(self):
    with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
      sock.sendall(b"GET /healthz\r\n")
      sock.shutdown(socket.SHUT_WR)
      response = b""
      while chunk := sock.recv(4096):
        response += chunk
    self.assertIn(b"hpc-mcp", response)

  def test_incomplete_body_returns_400(self):
    with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
      request = (
          f"POST /mcp HTTP/1.1\r\n"
          f"Host: 127.0.0.1:{self.port}\r\n"
          f"Authorization: Bearer {_TOKEN}\r\n"
          f"Content-Length: 100\r\n"
          f"\r\n"
          f'{{"jsonrpc":"2.0","id":1,"method":"ping"}}'
      ).encode("utf-8")
      sock.sendall(request)
      sock.shutdown(socket.SHUT_WR)
      response = b""
      while chunk := sock.recv(4096):
        response += chunk
    self.assertTrue(response.startswith(b"HTTP/1.1 400 "))

  def test_duplicate_content_length(self):
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    self.addCleanup(conn.close)
    conn.putrequest("POST", "/mcp")
    conn.putheader("Authorization", f"Bearer {_TOKEN}")
    conn.putheader("Content-Length", "2")
    conn.putheader("Content-Length", "2")
    conn.endheaders()
    conn.send(b"{}")
    self.assertEqual(conn.getresponse().status, 411)

  def test_bad_json_closes_connection(self):
    status, headers, _ = self._raw(
        {"Authorization": f"Bearer {_TOKEN}", "Content-Length": "3"}, b"{{{"
    )
    self.assertEqual(status, 400)
    self.assertEqual(headers.get("Connection"), "close")

  def test_batches_and_exact_boundary(self):
    auth = f"Bearer {_TOKEN}"
    status, _, body = self._post(auth, [])
    self.assertEqual((status, body["error"]["code"]), (400, -32600))
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    status, _, body = self._post(auth, [ping] * mcp.MAX_BATCH)
    self.assertEqual((status, len(body)), (200, mcp.MAX_BATCH))
    status, _, _ = self._post(auth, [ping] * (mcp.MAX_BATCH + 1))
    self.assertEqual(status, 400)
    status, _, _ = self._post(None, [])
    self.assertEqual(status, 401)

  def test_notification_gets_202(self):
    status, headers, _ = self._post(
        f"Bearer {_TOKEN}",
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    self.assertEqual(status, 202)
    self.assertIn("Mcp-Session-Id", headers)

  def test_internal_error_returns_500(self):
    with mock.patch.object(
        self.app, "handle", side_effect=RuntimeError("boom")
    ):
      with self.assertLogs(level="ERROR"):
        status, _, body = self._post(f"Bearer {_TOKEN}")
    self.assertEqual(status, 500)
    self.assertEqual(body["error"]["code"], -32603)

  def test_delete_mcp(self):
    for path in ("/mcp", "/mcp?x=1"):
      with self.subTest(path=path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("DELETE", path, headers={"Mcp-Session-Id": "sess-1"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.read(), b"")
        self.assertIsNone(resp.getheader("Content-Length"))
    # Unexpected body on DELETE closes the keep-alive connection.
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    self.addCleanup(conn.close)
    conn.request("DELETE", "/mcp", body=b"ignored")
    resp = conn.getresponse()
    self.assertEqual(resp.status, 204)
    self.assertEqual(resp.getheader("Connection"), "close")
    # Method-not-allowed headers reflect the actual methods allowed per path.
    for method, path, want_allow in [
        ("DELETE", "/other", "POST"),
        ("DELETE", "/healthz", "GET"),
        ("GET", "/mcp", "POST, DELETE"),
    ]:
      with self.subTest(method=method, path=path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request(method, path)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 405)
        self.assertEqual(resp.getheader("Allow"), want_allow)

  def test_other_paths(self):
    self.assertEqual(self.httpd.max_workers, mcp.DEFAULT_MAX_WORKERS)
    for path in ("/", "/healthz"):
      with self.subTest(path=path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", path)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(resp.read()), {"server": mcp.server_info()})
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    self.addCleanup(conn.close)
    conn.request("POST", "/other", body=b"{}")
    self.assertEqual(conn.getresponse().status, 404)

  def test_unsupported_method_closes_connection_without_smuggling(self):
    smuggled = f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
    raw = (
        "PUT /mcp HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{self.port}\r\n"
        f"Content-Length: {len(smuggled)}\r\n\r\n"
        f"{smuggled}"
    ).encode("utf-8")
    with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
      sock.sendall(raw)
      response = b""
      while chunk := sock.recv(4096):
        response += chunk
    self.assertTrue(response.startswith(b"HTTP/1.1 501 "))
    self.assertNotIn(b"hpc-mcp", response)

  def test_responses_send_connection_close(self):
    status, headers, _ = self._post(f"Bearer {_TOKEN}")
    self.assertEqual(status, 200)
    self.assertEqual(headers.get("Connection"), "close")

    status, headers, _ = self._post(
        f"Bearer {_TOKEN}",
        extra_headers={"Accept": "application/json, text/event-stream"},
    )
    self.assertEqual(status, 200)
    self.assertEqual(headers.get("Connection"), "close")

    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    self.addCleanup(conn.close)
    conn.request("GET", "/healthz")
    resp = conn.getresponse()
    resp.read()
    self.assertEqual(resp.status, 200)
    self.assertEqual(resp.getheader("Connection"), "close")

  def test_batch_response_size_and_deadline_budgets(self):
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    with mock.patch.object(mcp, "MAX_RESPONSE_BYTES", 500):
      status, _, body = self._post(f"Bearer {_TOKEN}", batch)
    self.assertEqual(status, 413)
    self.assertIn("size limit", body["error"]["message"])

    with mock.patch.object(mcp, "REQUEST_DEADLINE_SECONDS", 0.0):
      status, _, body = self._post(f"Bearer {_TOKEN}", batch)
    self.assertEqual(status, 504)
    self.assertIn("time budget", body["error"]["message"])

  def test_build_app_logs_gpu_config(self):
    gpu_env = dict(
        _ENV,
        ALLOWED_IMAGE_PREFIXES="us-docker.pkg.dev/proj/",
        GPU_MACHINE_TYPES="g2-standard-4,g2-standard-24",
        GPU_VM_IMAGE="cos",
        MAX_GPU_COST_USD="15",
    )
    with self.assertLogs(level="INFO") as logs:
      app = mcp.build_app(gpu_env)
    self.assertEqual(
        app.cfg.gpu_machine_types, ("g2-standard-4", "g2-standard-24")
    )
    output = "\n".join(logs.output)
    self.assertIn(
        "GPU machine types enabled: g2-standard-4,g2-standard-24", output
    )
    self.assertIn("gpu_vm_image=cos", output)
    self.assertIn("max_gpu_cost_usd=15.00", output)
    self.assertIn("WARNING:root:GPU_VM_IMAGE=cos enabled:", output)
    self.assertIn("--privileged", output)

    deb_env = dict(gpu_env, GPU_VM_IMAGE="batch-debian")
    with self.assertLogs(level="INFO") as deb_logs:
      mcp.build_app(deb_env)
    deb_out = "\n".join(deb_logs.output)
    self.assertIn("gpu_vm_image=batch-debian", deb_out)
    self.assertNotIn("--privileged", deb_out)


if __name__ == "__main__":
  unittest.main()
