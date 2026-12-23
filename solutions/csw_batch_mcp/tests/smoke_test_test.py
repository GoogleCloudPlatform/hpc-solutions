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

"""Unit tests for tools.smoke_test against an in-process MCP server."""

from __future__ import annotations

import contextlib
import http.server
import io
import subprocess
import threading
import unittest
from unittest import mock
import urllib.parse

from csw_batch_mcp import auth
from csw_batch_mcp import config
from csw_batch_mcp import confirm
from csw_batch_mcp import jobs
from csw_batch_mcp import mcp
from csw_batch_mcp import tools as server_tools
from tools import smoke_test

_ALLOWED_USER = "scientist@corp.example"
_ALLOWED_TOKEN = "TEST-ALLOWED-BEARER-TOKEN"
_REFRESHED_TOKEN = "TEST-REFRESHED-BEARER-TOKEN"
_DENIED_TOKEN = "TEST-DENIED-BEARER-TOKEN"
_SA_TOKEN = "TEST-SA-TOKEN"

_BASE_ENV = {
    "BATCH_PROJECT": "demo-proj",
    "JOB_SERVICE_ACCOUNT": "job@demo-proj.iam.gserviceaccount.com",
    "ALLOWED_BUCKETS": "gs://demo-out/",
    "ALLOWED_CLIENT_IDS": "client-1",
    "ALLOWED_USERS": _ALLOWED_USER,
    "BATCH_NETWORK": "projects/demo-proj/global/networks/default",
    "BATCH_SUBNETWORK": (
        "projects/demo-proj/regions/us-central1/subnetworks/default"
    ),
    "CONFIRMATION_KEY": "0123456789abcdef0123456789abcdef",
}


class _StubChecker:
  """In-memory TokenChecker distinguishing allowed vs denied test tokens."""

  def __init__(
      self,
      *,
      allow_denied: bool = False,
      denied_error: config.AuthError | None = None,
      valid_tokens: set[str] | None = None,
  ):
    self.allow_denied = allow_denied
    self.denied_error = denied_error
    self.valid_tokens = (
        set(valid_tokens) if valid_tokens is not None else {_ALLOWED_TOKEN}
    )

  def check(self, token: str) -> str:
    if not token:
      raise auth.unauthenticated("no bearer token", "Bearer")
    if token in self.valid_tokens:
      return _ALLOWED_USER
    if token == _DENIED_TOKEN:
      if self.allow_denied:
        return "other@corp.example"
      if self.denied_error is not None:
        raise self.denied_error
      raise auth.forbidden("not in ALLOWED_GROUPS")
    raise auth.unauthenticated("unknown token")


class _FakeCloudBackend:
  """Simulates Cloud Batch, GCS, and Cloud Logging for two smoke jobs."""

  def __init__(
      self,
      *,
      job1_states: tuple[str, ...] = ("QUEUED", "RUNNING", "SUCCEEDED"),
      job2_cancel_states: tuple[str, ...] = (
          "CANCELLATION_IN_PROGRESS",
          "CANCELLED",
      ),
      ok_bytes: bytes = b"hello\n",
      gpu_bytes: bytes | None = None,
      job1_status_events: list[dict[str, str]] | None = None,
      job2_status_events: list[dict[str, str]] | None = None,
      empty_log_polls: int = 1,
      log_text: str = "csw-batch-mcp smoke ok",
      fail_cancel: bool = False,
  ):
    self.jobs_by_id: dict[str, dict[str, object]] = {}
    self.job_order: list[str] = []
    self.job1_states = list(job1_states)
    self.job1_poll_index = 0
    self.job2_cancel_states = list(job2_cancel_states)
    self.job2_cancel_poll_index = 0
    self.ok_bytes = ok_bytes
    self.gpu_bytes = gpu_bytes
    self.job1_status_events = job1_status_events
    self.job2_status_events = job2_status_events
    self.empty_log_polls = empty_log_polls
    self.log_polls = 0
    self.log_text = log_text
    self.fail_cancel = fail_cancel
    self.cancel_calls: list[str] = []

  def google_request(
      self,
      method: str,
      url: str,
      token: str,
      body: object = None,
      timeout: float = 30,
  ) -> dict[str, object]:
    del token, timeout
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path
    qs = urllib.parse.parse_qs(parsed.query)

    # Create Batch job.
    if method == "POST" and path.endswith("/jobs"):
      job_id = qs["jobId"][0]
      assert isinstance(body, dict)
      rec = dict(body)
      rec["name"] = f"projects/demo-proj/locations/us-central1/jobs/{job_id}"
      rec["uid"] = f"uid-{len(self.job_order) + 1}"
      rec["createTime"] = "2026-12-15T10:00:00Z"
      rec["status"] = {"state": "QUEUED"}
      self.jobs_by_id[job_id] = rec
      self.job_order.append(job_id)
      return rec

    # Cancel Batch job.
    if method == "POST" and path.endswith(":cancel"):
      job_id = path.rsplit("/", 1)[-1].removesuffix(":cancel")
      self.cancel_calls.append(job_id)
      if self.fail_cancel:
        raise config.ToolError("simulated cancel failure")
      self.jobs_by_id[job_id]["status"] = {"state": self.job2_cancel_states[0]}
      return {"name": f"operations/cancel-{job_id}"}

    # List Batch jobs.
    if method == "GET" and path.endswith("/jobs"):
      return {"jobs": list(reversed(list(self.jobs_by_id.values())))}

    # Get single Batch job.
    if method == "GET" and "/jobs/" in path:
      job_id = path.rsplit("/jobs/", 1)[-1]
      if job_id not in self.jobs_by_id:
        raise jobs.HttpToolError(
            404, "Cloud Batch GET failed: HTTP 404 (NOT_FOUND)"
        )
      rec = self.jobs_by_id[job_id]
      if self.job_order and job_id == self.job_order[0]:
        idx = min(self.job1_poll_index, len(self.job1_states) - 1)
        status: dict[str, object] = {"state": self.job1_states[idx]}
        if self.job1_status_events is not None:
          status["statusEvents"] = self.job1_status_events
        rec["status"] = status
        self.job1_poll_index += 1
      elif len(self.job_order) >= 2 and job_id == self.job_order[1]:
        if job_id in self.cancel_calls:
          idx = min(
              self.job2_cancel_poll_index, len(self.job2_cancel_states) - 1
          )
          status2: dict[str, object] = {"state": self.job2_cancel_states[idx]}
          if self.job2_status_events is not None:
            status2["statusEvents"] = self.job2_status_events
          rec["status"] = status2
          self.job2_cancel_poll_index += 1
      return rec

    # List GCS outputs.
    if (
        method == "GET"
        and path.startswith("/storage/v1/b/")
        and path.endswith("/o")
    ):
      prefix = qs.get("prefix", [""])[0]
      items = [{
          "name": f"{prefix}ok.txt",
          "size": str(len(self.ok_bytes)),
          "updated": "2026-12-15T10:01:00Z",
      }]
      if self.gpu_bytes is not None:
        items.append({
            "name": f"{prefix}gpu.txt",
            "size": str(len(self.gpu_bytes)),
            "updated": "2026-12-15T10:01:00Z",
        })
      return {"items": items}

    # Get GCS object metadata.
    if method == "GET" and "/storage/v1/b/" in path and "/o/" in path:
      if self.gpu_bytes is not None and path.endswith("gpu.txt"):
        return {"size": str(len(self.gpu_bytes))}
      return {"size": str(len(self.ok_bytes))}

    # List Cloud Logging entries.
    if method == "POST" and path.endswith("/entries:list"):
      self.log_polls += 1
      if self.log_polls <= self.empty_log_polls:
        return {"entries": []}
      job1_id = self.job_order[0]
      uid = self.jobs_by_id[job1_id]["uid"]
      return {
          "entries": [{
              "timestamp": "2026-12-15T10:00:50Z",
              "severity": "INFO",
              "labels": {"task_id": f"{uid}-group0-0"},
              "textPayload": self.log_text,
          }]
      }

    raise AssertionError(f"unexpected google_request: {method} {url}")

  def google_get_bytes(
      self, url: str, token: str, limit: int, timeout: float = 30
  ) -> bytes:
    del token, timeout
    if self.gpu_bytes is not None and "gpu.txt" in url:
      return self.gpu_bytes[:limit]
    return self.ok_bytes[:limit]


class _LiveMcpFixture:
  """Context manager hosting a local `McpHttpServer` on an ephemeral port."""

  def __init__(
      self,
      *,
      env_overrides: dict[str, str] | None = None,
      checker: _StubChecker | None = None,
  ):
    env = dict(_BASE_ENV)
    if env_overrides:
      env.update(env_overrides)
    cfg = config.Config.from_env(env)
    self.app = mcp.McpApp(
        cfg, checker or _StubChecker(), sa_token=lambda: _SA_TOKEN
    )
    self._server = mcp.McpHttpServer(("127.0.0.1", 0), mcp.Handler, self.app)
    self._thread = threading.Thread(
        target=self._server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    self.url = f"http://127.0.0.1:{self._server.server_port}"

  def __enter__(self) -> _LiveMcpFixture:
    self._thread.start()
    return self

  def __exit__(self, *exc: object) -> None:
    self._server.shutdown()
    self._server.server_close()
    self._thread.join(timeout=5)


class ContractSyncTest(unittest.TestCase):
  """Ensures smoke_test constants stay in sync with csw_batch_mcp."""

  def test_constants_match_server_definitions(self):
    chat_cfg = config.Config.from_env(dict(_BASE_ENV, CONFIRMATION_MODE="chat"))
    platform_cfg = config.Config.from_env(
        dict(_BASE_ENV, CONFIRMATION_MODE="platform")
    )
    self.assertEqual(
        smoke_test.EXPECTED_CHAT_TOOLS,
        frozenset(t["name"] for t in server_tools.enabled_tools(chat_cfg)),
    )
    self.assertEqual(
        smoke_test.EXPECTED_PLATFORM_TOOLS,
        frozenset(t["name"] for t in server_tools.enabled_tools(platform_cfg)),
    )
    self.assertEqual(
        smoke_test.EXPECTED_CARD_FIELD_KEYS,
        frozenset(confirm.CARD_FIELD_KEYS),
    )
    self.assertEqual(smoke_test.ACTIVE_STATES, jobs.ACTIVE_STATES)
    self.assertEqual(
        smoke_test.PROTOCOL_VERSIONS, frozenset(mcp.PROTOCOL_VERSIONS)
    )
    self.assertEqual(smoke_test._MAX_TOKEN_LENGTH, auth.MAX_TOKEN_LENGTH)
    self.assertEqual(smoke_test._BEARER_RE.pattern, auth._BEARER_RE.pattern)
    self.assertGreater(
        smoke_test._HTTP_TIMEOUT_SECONDS, mcp.REQUEST_DEADLINE_SECONDS
    )


class NormalizeUrlsTest(unittest.TestCase):

  def test_normalizes_base_and_mcp_urls(self):
    self.assertEqual(
        smoke_test.normalize_urls("https://svc.run.app/"),
        ("https://svc.run.app/", "https://svc.run.app/mcp"),
    )
    self.assertEqual(
        smoke_test.normalize_urls("https://svc.run.app/mcp"),
        ("https://svc.run.app/", "https://svc.run.app/mcp"),
    )

  def test_allows_http_only_for_local_or_explicit_flag(self):
    self.assertEqual(
        smoke_test.normalize_urls("http://127.0.0.1:8080"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080/mcp"),
    )
    with self.assertRaises(smoke_test.SmokeError):
      smoke_test.normalize_urls("http://svc.example.com")
    self.assertEqual(
        smoke_test.normalize_urls("http://svc.example.com", allow_http=True),
        ("http://svc.example.com/", "http://svc.example.com/mcp"),
    )

  def test_rejects_credentials_query_fragment_control_chars_and_bad_urls(self):
    for bad in (
        "ftp://svc.example.com",
        "https://user:SECRET-PASS@svc.example.com",
        "ftp://user:SECRET-PASS@svc.example.com",
        "https://user:SECRET-PASS@",
        "https://svc.example.com?x=1",
        "https://svc.example.com?",
        "https://svc.example.com#frag",
        "https://svc.example.com#",
        "https://[::1",
        "https://svc.example.com:99999",
        "https://svc.example.com/\tfoo",
    ):
      with self.subTest(bad=bad):
        with self.assertRaises(smoke_test.SmokeError) as cm:
          smoke_test.normalize_urls(bad)
        self.assertNotIn("SECRET-PASS", str(cm.exception))


class ResolveTokenTest(unittest.TestCase):

  def test_reads_from_env_or_command(self):
    self.assertEqual(
        smoke_test.resolve_token(
            cmd=None,
            env_var="TOK",
            label="test",
            environ={"TOK": "  abc123 \n"},
        ),
        "abc123",
    )
    self.assertIsNone(
        smoke_test.resolve_token(
            cmd=None, env_var="TOK", label="test", environ={}
        )
    )

    def fake_runner(argv, **kwargs):
      self.assertEqual(argv, ["gcloud", "auth", "print-access-token"])
      self.assertFalse(kwargs["shell"])
      return subprocess.CompletedProcess(
          argv, 0, stdout="\n token-val \n", stderr=""
      )

    self.assertEqual(
        smoke_test.resolve_token(
            cmd="gcloud auth print-access-token",
            env_var="TOK",
            label="test",
            runner=fake_runner,
        ),
        "token-val",
    )

  def test_rejects_malformed_and_multiline_tokens_without_echoing_value(self):
    secret = "SECRET-TOKEN-LINE1\nSECRET-TOKEN-LINE2"
    with self.assertRaises(smoke_test.SmokeError) as cm:
      smoke_test.resolve_token(
          cmd=None, env_var="TOK", label="allowed", environ={"TOK": secret}
      )
    self.assertNotIn("SECRET-TOKEN", str(cm.exception))

    def multiline_runner(argv, **kwargs):
      del kwargs
      return subprocess.CompletedProcess(argv, 0, stdout=secret, stderr="")

    with self.assertRaises(smoke_test.SmokeError) as cm2:
      smoke_test.resolve_token(
          cmd="gcloud auth print-access-token",
          env_var="TOK",
          label="allowed",
          runner=multiline_runner,
      )
    self.assertNotIn("SECRET-TOKEN", str(cm2.exception))

  def test_command_errors_empty_cmd_timeout_empty_stdout_and_bad_syntax(self):
    with self.assertRaisesRegex(smoke_test.SmokeError, "empty"):
      smoke_test.resolve_token(
          cmd="", env_var="TOK", label="allowed", environ={"TOK": "fallback"}
      )
    with self.assertRaisesRegex(smoke_test.SmokeError, "syntax"):
      smoke_test.resolve_token(
          cmd='gcloud "unclosed', env_var="TOK", label="allowed"
      )

    def failing_runner(argv, **kwargs):
      del kwargs
      return subprocess.CompletedProcess(argv, 1, stdout="", stderr="denied")

    with self.assertRaisesRegex(smoke_test.SmokeError, "exited 1"):
      smoke_test.resolve_token(
          cmd="gcloud auth print-access-token",
          env_var="TOK",
          label="allowed",
          runner=failing_runner,
      )

    def empty_runner(argv, **kwargs):
      del kwargs
      return subprocess.CompletedProcess(argv, 0, stdout="  \n", stderr="")

    with self.assertRaisesRegex(smoke_test.SmokeError, "empty output"):
      smoke_test.resolve_token(
          cmd="gcloud auth print-access-token",
          env_var="TOK",
          label="allowed",
          runner=empty_runner,
      )

    def timeout_runner(argv, **kwargs):
      del kwargs
      raise subprocess.TimeoutExpired(argv, 30)

    with self.assertRaisesRegex(smoke_test.SmokeError, "timed out"):
      smoke_test.resolve_token(
          cmd="gcloud auth print-access-token",
          env_var="TOK",
          label="allowed",
          runner=timeout_runner,
      )


class SseParsingTest(unittest.TestCase):

  def test_selects_matching_id_across_multiple_sse_events(self):
    body = (
        b"event: message\ndata:"
        b' {"jsonrpc":"2.0","method":"notifications/log"}\n\nevent:'
        b' message\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
        b"event: message\ndata:"
        b' {"jsonrpc":"2.0","id":8,"result":{"ok":false}}\n\n'
    )
    parsed = smoke_test._parse_json_or_sse(
        "text/event-stream", body, expected_id=7
    )
    self.assertEqual(
        parsed, {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}
    )

  def test_skips_bool_id_when_matching_int_expected_id(self):
    body = (
        b"event: message\ndata:"
        b' {"jsonrpc":"2.0","id":true,"result":{"wrong":true}}\n\nevent:'
        b' message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'
        b"event: message\ndata:"
        b' {"jsonrpc":"2.0","id":2,"result":{"trailing":true}}\n\n'
    )
    parsed = smoke_test._parse_json_or_sse(
        "text/event-stream", body, expected_id=1
    )
    self.assertEqual(
        parsed, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    )


class McpClientUnitTest(unittest.TestCase):

  def _make_client(self) -> smoke_test.McpClient:
    return smoke_test.McpClient(
        "https://svc.example.com/", "https://svc.example.com/mcp"
    )

  def test_rpc_error_paths(self):
    cases = (
        (
            "non_200",
            smoke_test.HttpResponse(
                502, {"content-type": "text/plain"}, b"bad gateway"
            ),
            "HTTP 502.*bad gateway",
        ),
        (
            "json_rpc_error",
            smoke_test.HttpResponse(
                200,
                {"content-type": "application/json"},
                b'{"jsonrpc":"2.0","id":1,"error":{"code":-32602,'
                b'"message":"bad params"}}',
            ),
            "JSON-RPC error.*bad params",
        ),
        (
            "mismatched_id",
            smoke_test.HttpResponse(
                200,
                {"content-type": "application/json"},
                b'{"jsonrpc":"2.0","id":99,"result":{}}',
            ),
            "response id 99 != request id 1",
        ),
        (
            "bool_id",
            smoke_test.HttpResponse(
                200,
                {"content-type": "application/json"},
                b'{"jsonrpc":"2.0","id":true,"result":{}}',
            ),
            "response id True != request id 1",
        ),
        (
            "missing_result",
            smoke_test.HttpResponse(
                200,
                {"content-type": "application/json"},
                b'{"jsonrpc":"2.0","id":1}',
            ),
            "missing 'result' object",
        ),
    )
    for name, response, pattern in cases:
      with self.subTest(case=name):
        client = self._make_client()
        with mock.patch.object(
            client, "post_mcp", return_value=response, autospec=True
        ):
          with self.assertRaisesRegex(smoke_test.SmokeError, pattern):
            client.rpc("tools/list", {}, _ALLOWED_TOKEN)

  def test_initialize_records_protocol_version_and_rejects_unsupported(self):
    client = self._make_client()
    ok_resp = smoke_test.HttpResponse(
        200,
        {"content-type": "application/json", "mcp-session-id": "sess-1"},
        b'{"jsonrpc":"2.0","id":1,"result":'
        b'{"protocolVersion":"2025-06-18","serverInfo":{"name":"hpc-mcp"}}}',
    )
    with mock.patch.object(
        client, "post_mcp", return_value=ok_resp, autospec=True
    ):
      res = client.initialize(_ALLOWED_TOKEN)
    self.assertEqual(res["protocolVersion"], "2025-06-18")
    self.assertEqual(client.protocol_version, "2025-06-18")
    self.assertEqual(client.session_id, "sess-1")

    for name, body in (
        (
            "unsupported_version",
            (
                b'{"jsonrpc":"2.0","id":1,"result":'
                b'{"protocolVersion":"1999-01-01"}}'
            ),
        ),
        (
            "unhashable_list_version",
            (
                b'{"jsonrpc":"2.0","id":1,"result":'
                b'{"protocolVersion":["2025-06-18"]}}'
            ),
        ),
    ):
      with self.subTest(case=name):
        bad_client = self._make_client()
        bad_resp = smoke_test.HttpResponse(
            200, {"content-type": "application/json"}, body
        )
        with mock.patch.object(
            bad_client, "post_mcp", return_value=bad_resp, autospec=True
        ):
          with self.assertRaisesRegex(
              smoke_test.SmokeError, "unsupported protocolVersion"
          ):
            bad_client.initialize(_ALLOWED_TOKEN)
        self.assertIsNone(bad_client.protocol_version)

  def test_call_tool_is_error_raises_smoke_error(self):
    client = self._make_client()
    response = smoke_test.HttpResponse(
        200,
        {"content-type": "application/json"},
        b'{"jsonrpc":"2.0","id":1,"result":{"isError":true,'
        b'"content":[{"type":"text","text":"quota exceeded"}]}}',
    )
    with mock.patch.object(
        client, "post_mcp", return_value=response, autospec=True
    ):
      with self.assertRaisesRegex(
          smoke_test.SmokeError, "isError=true: quota exceeded"
      ):
        client.call_tool("submit_batch_job", {}, _ALLOWED_TOKEN)

  def test_call_tool_content_text_json_fallback_and_errors(self):
    client = self._make_client()
    valid_json_resp = smoke_test.HttpResponse(
        200,
        {"content-type": "application/json"},
        b'{"jsonrpc":"2.0","id":1,"result":'
        b'{"content":[{"type":"text","text":"{\\"job_id\\": \\"j1\\"}"}]}}',
    )
    with mock.patch.object(
        client, "post_mcp", return_value=valid_json_resp, autospec=True
    ):
      self.assertEqual(
          client.call_tool("get_batch_job", {"job_id": "j1"}, _ALLOWED_TOKEN),
          {"job_id": "j1"},
      )

    invalid_json_client = self._make_client()
    invalid_json_resp = smoke_test.HttpResponse(
        200,
        {"content-type": "application/json"},
        b'{"jsonrpc":"2.0","id":1,"result":'
        b'{"content":[{"type":"text","text":"not-json"}]}}',
    )
    with mock.patch.object(
        invalid_json_client,
        "post_mcp",
        return_value=invalid_json_resp,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "not valid JSON"):
        invalid_json_client.call_tool("get_batch_job", {}, _ALLOWED_TOKEN)

    missing_result_cases = (
        (
            "empty_result",
            b'{"jsonrpc":"2.0","id":1,"result":{}}',
        ),
        (
            "non_dict_json_text",
            (
                b'{"jsonrpc":"2.0","id":1,"result":'
                b'{"content":[{"type":"text","text":"[1, 2]"}]}}'
            ),
        ),
    )
    for name, body in missing_result_cases:
      with self.subTest(case=name):
        empty_client = self._make_client()
        resp = smoke_test.HttpResponse(
            200, {"content-type": "application/json"}, body
        )
        with mock.patch.object(
            empty_client, "post_mcp", return_value=resp, autospec=True
        ):
          with self.assertRaisesRegex(
              smoke_test.SmokeError, "neither structuredContent nor JSON"
          ):
            empty_client.call_tool("get_batch_job", {}, _ALLOWED_TOKEN)


class TransportSecurityTest(unittest.TestCase):

  def test_mcp_client_rejects_non_http_schemes(self):
    with self.assertRaises(smoke_test.SmokeError):
      smoke_test.McpClient("file:///etc/passwd", "https://svc.example.com/mcp")

  def test_refuses_redirects_and_ignores_proxy_env(self):
    seen_requests: list[tuple[str, str, str | None]] = []

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):

      def do_POST(self):  # pylint: disable=invalid-name
        seen_requests.append(
            ("POST", self.path, self.headers.get("Authorization"))
        )
        self.send_response(302)
        self.send_header(
            "Location", f"http://127.0.0.1:{self.server.server_port}/other"
        )
        self.send_header("Content-Length", "0")
        self.end_headers()

      def do_GET(self):  # pylint: disable=invalid-name
        seen_requests.append(
            ("GET", self.path, self.headers.get("Authorization"))
        )
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

      def log_message(self, fmt, *args):
        del fmt, args

    server = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    self.addCleanup(thread.join, 5)
    self.addCleanup(server.server_close)
    self.addCleanup(server.shutdown)

    proxy_env = {
        "HTTP_PROXY": "http://127.0.0.1:1",
        "http_proxy": "http://127.0.0.1:1",
        "NO_PROXY": "",
        "no_proxy": "",
    }
    base = f"http://127.0.0.1:{server.server_port}"
    with mock.patch.dict("os.environ", proxy_env):
      client = smoke_test.McpClient(f"{base}/", f"{base}/mcp")
      resp = client.post_mcp(
          {"jsonrpc": "2.0", "id": 1, "method": "ping"}, "SECRET"
      )
    self.assertEqual(resp.status, 302)
    self.assertEqual(seen_requests, [("POST", "/mcp", "Bearer SECRET")])


class EndToEndSmokeTest(unittest.TestCase):

  def _run_against_fixture(
      self,
      *,
      env_overrides: dict[str, str] | None = None,
      checker: _StubChecker | None = None,
      backend: _FakeCloudBackend | None = None,
      cfg_overrides: dict[str, object] | None = None,
      denied_token: str | None = _DENIED_TOKEN,
      token_refresher=None,
      logs_out: list[str] | None = None,
  ) -> tuple[smoke_test.SmokeReport, _FakeCloudBackend, list[str]]:
    fake_backend = backend or _FakeCloudBackend()
    logs = logs_out if logs_out is not None else []
    now = [0.0]

    def fake_clock() -> float:
      return now[0]

    def fake_sleep(seconds: float) -> None:
      now[0] += seconds

    with _LiveMcpFixture(
        env_overrides=env_overrides, checker=checker
    ) as fixture:
      cfg_kwargs: dict[str, object] = {
          "url": fixture.url,
          "output_uri": "gs://demo-out/e2e-smoke/",
          "poll_interval_seconds": 1.0,
          "logs_poll_interval_seconds": 1.0,
      }
      if cfg_overrides:
        cfg_kwargs.update(cfg_overrides)
      cfg = smoke_test.SmokeConfig(**cfg_kwargs)
      with (
          mock.patch.object(
              jobs,
              "google_request",
              side_effect=fake_backend.google_request,
              autospec=True,
          ),
          mock.patch.object(
              jobs,
              "google_get_bytes",
              side_effect=fake_backend.google_get_bytes,
              autospec=True,
          ),
      ):
        report = smoke_test.run_smoke_test(
            cfg,
            _ALLOWED_TOKEN,
            denied_token=denied_token,
            token_refresher=token_refresher,
            clock=fake_clock,
            sleep=fake_sleep,
            log=logs.append,
        )
    joined_logs = "\n".join(logs)
    self.assertNotIn(_ALLOWED_TOKEN, joined_logs)
    self.assertNotIn(_REFRESHED_TOKEN, joined_logs)
    self.assertNotIn(_DENIED_TOKEN, joined_logs)
    return report, fake_backend, logs

  def test_platform_mode_full_flow(self):
    report, backend, logs = self._run_against_fixture(
        env_overrides={"CONFIRMATION_MODE": "platform"},
        cfg_overrides={"mode": "platform", "require_denied_check": True},
    )
    self.assertEqual(report.mode, "platform")
    self.assertEqual(len(backend.job_order), 2)
    self.assertEqual(report.job1_id, backend.job_order[0])
    self.assertEqual(report.job2_id, backend.job_order[1])
    self.assertEqual(backend.cancel_calls, [backend.job_order[1]])
    self.assertEqual(backend.log_polls, 2)
    self.assertEqual(backend.job2_cancel_poll_index, 2)
    self.assertTrue(
        any("CANCELLATION_IN_PROGRESS" in line for line in logs), logs
    )
    step_names = [step.name for step in report.steps]
    self.assertIn("preview_batch_job", step_names)
    self.assertIn("auth_refused_user", step_names)
    self.assertTrue(all(step.status == "PASS" for step in report.steps))

  def test_chat_mode_full_flow_auto_detect_requires_two_step_confirmation(self):
    report, backend, _ = self._run_against_fixture(
        env_overrides={"CONFIRMATION_MODE": "chat"},
        cfg_overrides={"mode": "auto"},
    )
    self.assertEqual(report.mode, "chat")
    self.assertEqual(len(backend.job_order), 2)
    self.assertEqual(backend.cancel_calls, [backend.job_order[1]])
    step_names = [step.name for step in report.steps]
    self.assertNotIn("preview_batch_job", step_names)
    self.assertTrue(all(step.status == "PASS" for step in report.steps))

  def test_chat_mode_fails_if_server_skips_confirmation_and_cancels_job(self):
    backend = _FakeCloudBackend()
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "expected status='confirmation_required'"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "chat",
              "REQUIRE_CONFIRMATION": "false",
          },
          backend=backend,
          cfg_overrides={"mode": "chat"},
      )
    self.assertEqual(len(backend.job_order), 1)
    self.assertEqual(backend.cancel_calls, backend.job_order)

  def test_container_image_mode_when_scripts_disabled(self):
    report, backend, _ = self._run_against_fixture(
        env_overrides={
            "CONFIRMATION_MODE": "platform",
            "ALLOWED_IMAGE_PREFIXES": "mirror.gcr.io/library/",
            "ALLOW_SCRIPTS": "false",
        },
        cfg_overrides={
            "mode": "platform",
            "container_image": "mirror.gcr.io/library/busybox:latest",
        },
    )
    self.assertEqual(report.mode, "platform")
    job1 = backend.jobs_by_id[report.job1_id]
    runnable = job1["taskGroups"][0]["taskSpec"]["runnables"][0]
    self.assertIn("container", runnable)
    self.assertEqual(
        runnable["container"]["imageUri"],
        "mirror.gcr.io/library/busybox:latest",
    )

  def test_refused_user_rejects_200_401_and_insufficient_scope_403(self):
    with self.assertRaisesRegex(smoke_test.SmokeError, "expected HTTP 403"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          checker=_StubChecker(allow_denied=True),
      )
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "expected HTTP 403.*ALLOWED_CLIENT_IDS"
    ):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          checker=_StubChecker(
              denied_error=auth.unauthenticated("azp not in ALLOWED_CLIENT_IDS")
          ),
      )
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "insufficient OAuth scopes"
    ):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          checker=_StubChecker(
              denied_error=auth.insufficient_scope(
                  "no email in tokeninfo", (auth.EMAIL_SCOPE,)
              )
          ),
      )

  def test_skips_refused_user_check_when_denied_token_is_none(self):
    report, _, _ = self._run_against_fixture(
        env_overrides={"CONFIRMATION_MODE": "platform"},
        cfg_overrides={"mode": "platform"},
        denied_token=None,
    )
    by_name = {step.name: step for step in report.steps}
    self.assertIn("auth_refused_user", by_name)
    self.assertEqual(by_name["auth_refused_user"].status, "SKIP")
    self.assertTrue(
        all(
            step.status == "PASS"
            for step in report.steps
            if step.name != "auth_refused_user"
        )
    )

  def test_require_denied_check_fails_when_missing(self):
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "--require-denied-check"
    ):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          cfg_overrides={"require_denied_check": True},
          denied_token=None,
      )

  def test_rejects_invalid_timing_values_and_tokens(self):
    for field, bad_val in (
        ("poll_interval_seconds", 0.0),
        ("job_timeout_seconds", -5.0),
        ("cancel_timeout_seconds", float("nan")),
        ("logs_timeout_seconds", float("inf")),
    ):
      with self.subTest(field=field, bad_val=bad_val):
        with self.assertRaisesRegex(smoke_test.SmokeError, field):
          smoke_test.run_smoke_test(
              smoke_test.SmokeConfig(
                  url="https://svc.run.app",
                  output_uri="gs://demo-out/",
                  **{field: bad_val},
              ),
              _ALLOWED_TOKEN,
          )
    with self.assertRaises(smoke_test.SmokeError) as cm:
      smoke_test.run_smoke_test(
          smoke_test.SmokeConfig(
              url="https://svc.run.app", output_uri="gs://demo-out/"
          ),
          "BAD\nSECRET-TOKEN",
      )
    self.assertNotIn("SECRET-TOKEN", str(cm.exception))

  def test_fails_on_mode_mismatch(self):
    with self.assertRaisesRegex(smoke_test.SmokeError, "tools/list mismatch"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "chat"},
          cfg_overrides={"mode": "platform"},
      )

  def test_fails_on_unexpected_output_text(self):
    with self.assertRaisesRegex(smoke_test.SmokeError, "read_output_text"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          backend=_FakeCloudBackend(ok_bytes=b"wrong\n"),
      )

  def test_fails_on_failed_job_and_includes_logs(self):
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "ended in state 'FAILED'.*boom"
    ):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          backend=_FakeCloudBackend(
              job1_states=("QUEUED", "FAILED"),
              empty_log_polls=0,
              log_text="boom on task 0",
          ),
      )

  def test_list_batch_jobs_rejects_non_list_jobs(self):
    real_call_tool = smoke_test.McpClient.call_tool
    backend = _FakeCloudBackend()

    def wrapped_call_tool(client, name, arguments, token):
      if name == "list_batch_jobs":
        return {"jobs": 123}
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(
          smoke_test.SmokeError, "list_batch_jobs returned non-list jobs"
      ):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "platform"},
            backend=backend,
        )
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])

  def test_failed_job_diagnostic_skips_non_list_log_entries(self):
    real_call_tool = smoke_test.McpClient.call_tool

    def wrapped_call_tool(client, name, arguments, token):
      if name == "get_job_logs":
        return {"entries": 123}
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(
          smoke_test.SmokeError, "ended in state 'FAILED', expected SUCCEEDED$"
      ):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "platform"},
            backend=_FakeCloudBackend(job1_states=("QUEUED", "FAILED")),
        )

  def test_fails_when_job_logs_never_contain_marker(self):
    backend = _FakeCloudBackend(
        empty_log_polls=0, log_text="unrelated task output"
    )
    with self.assertRaisesRegex(smoke_test.SmokeError, "did not contain"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          backend=backend,
          cfg_overrides={
              "logs_timeout_seconds": 2.0,
              "logs_poll_interval_seconds": 1.0,
          },
      )
    self.assertEqual(backend.log_polls, 3)
    self.assertEqual(backend.cancel_calls, [])

  def test_timeout_cancels_active_job_in_cleanup(self):
    backend = _FakeCloudBackend(job1_states=("RUNNING",))
    with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          backend=backend,
          cfg_overrides={"job_timeout_seconds": 2.0},
      )
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])

  def test_chat_mode_timeout_cancels_active_job_in_cleanup(self):
    backend = _FakeCloudBackend(job1_states=("RUNNING",))
    logs: list[str] = []
    with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "chat"},
          backend=backend,
          cfg_overrides={"mode": "chat", "job_timeout_seconds": 2.0},
          logs_out=logs,
      )
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])
    self.assertTrue(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )

  def test_cleanup_logs_failure_when_cancel_errors(self):
    backend = _FakeCloudBackend(job1_states=("RUNNING",), fail_cancel=True)
    logs: list[str] = []
    with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          backend=backend,
          cfg_overrides={"job_timeout_seconds": 2.0},
          logs_out=logs,
      )
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])
    self.assertTrue(
        any("[CLEANUP] failed to cancel" in line for line in logs), logs
    )
    self.assertFalse(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )

  def test_cleanup_logs_failure_when_cancel_omits_confirmation_token(self):
    real_call_tool = smoke_test.McpClient.call_tool
    logs: list[str] = []

    def wrapped_call_tool(client, name, arguments, token):
      if name == "cancel_batch_job":
        return {"status": "confirmation_required"}
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "chat"},
            backend=_FakeCloudBackend(job1_states=("RUNNING",)),
            cfg_overrides={"mode": "chat", "job_timeout_seconds": 2.0},
            logs_out=logs,
        )
    self.assertTrue(
        any("[CLEANUP] failed to cancel" in line for line in logs), logs
    )
    self.assertFalse(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )

  def test_cleanup_logs_failure_when_cancel_confirmation_rejected(self):
    real_call_tool = smoke_test.McpClient.call_tool
    logs: list[str] = []
    cancel_args_seen: list[dict[str, object]] = []

    def wrapped_call_tool(client, name, arguments, token):
      if name == "cancel_batch_job":
        cancel_args_seen.append(dict(arguments))
        return {
            "status": "confirmation_required",
            "confirmation_token": "rejected-token",
        }
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "chat"},
            backend=_FakeCloudBackend(job1_states=("RUNNING",)),
            cfg_overrides={"mode": "chat", "job_timeout_seconds": 2.0},
            logs_out=logs,
        )
    self.assertEqual(len(cancel_args_seen), 2)
    self.assertNotIn("confirmation_token", cancel_args_seen[0])
    self.assertEqual(
        cancel_args_seen[1].get("confirmation_token"), "rejected-token"
    )
    self.assertTrue(
        any(
            "[CLEANUP] failed to cancel" in line and "not applied" in line
            for line in logs
        ),
        logs,
    )
    self.assertFalse(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )

  def test_cleanup_logs_failure_when_cancel_returns_wrong_job_id(self):
    real_call_tool = smoke_test.McpClient.call_tool
    logs: list[str] = []

    def wrapped_call_tool(client, name, arguments, token):
      if name == "cancel_batch_job":
        return {"job_id": "different-job-id"}
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "platform"},
            backend=_FakeCloudBackend(job1_states=("RUNNING",)),
            cfg_overrides={"mode": "platform", "job_timeout_seconds": 2.0},
            logs_out=logs,
        )
    self.assertTrue(
        any(
            "[CLEANUP] failed to cancel" in line and "not applied" in line
            for line in logs
        ),
        logs,
    )
    self.assertFalse(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )

  def test_job2_cancel_timeout_runs_cleanup(self):
    backend = _FakeCloudBackend(
        job2_cancel_states=("CANCELLATION_IN_PROGRESS",)
    )
    with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
      self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          backend=backend,
          cfg_overrides={"cancel_timeout_seconds": 2.0},
      )
    # Initial cancel + finally cleanup retry.
    self.assertEqual(
        backend.cancel_calls, [backend.job_order[1], backend.job_order[1]]
    )

  def test_fails_fast_when_scripts_disabled_without_container_image(self):
    for mode in ("platform", "chat"):
      with self.subTest(mode=mode):
        backend = _FakeCloudBackend()
        with self.assertRaisesRegex(
            smoke_test.SmokeError, "ALLOW_SCRIPTS=false.*--container-image"
        ):
          self._run_against_fixture(
              env_overrides={
                  "CONFIRMATION_MODE": mode,
                  "ALLOWED_IMAGE_PREFIXES": "mirror.gcr.io/library/",
              },
              backend=backend,
              cfg_overrides={"mode": mode},
          )
        self.assertEqual(backend.job_order, [])

  def test_submit_failure_after_job_creation_cancels_expected_job_id(self):
    real_call_tool = smoke_test.McpClient.call_tool
    backend = _FakeCloudBackend()
    logs: list[str] = []

    def wrapped_call_tool(client, name, arguments, token):
      res = real_call_tool(client, name, arguments, token)
      if name == "submit_batch_job":
        raise smoke_test.SmokeError(
            "MCP tools/call failed with HTTP 504: gateway timeout",
            http_status=504,
        )
      return res

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "HTTP 504"):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "platform"},
            backend=backend,
            logs_out=logs,
        )
    self.assertEqual(len(backend.job_order), 1)
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])
    self.assertTrue(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )

  def test_submit_failure_before_job_creation_handles_not_found_cleanly(self):
    real_call_tool = smoke_test.McpClient.call_tool
    backend = _FakeCloudBackend()
    logs: list[str] = []

    def wrapped_call_tool(client, name, arguments, token):
      if name == "submit_batch_job":
        raise smoke_test.SmokeError(
            "MCP tools/call failed with HTTP 502: bad gateway",
            http_status=502,
        )
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "HTTP 502"):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "platform"},
            backend=backend,
            logs_out=logs,
        )
    self.assertEqual(backend.job_order, [])
    self.assertEqual(backend.cancel_calls, [])
    self.assertTrue(
        any("was not created; nothing to cancel" in line for line in logs),
        logs,
    )
    self.assertFalse(
        any("[CLEANUP] failed to cancel" in line for line in logs), logs
    )

  def test_token_refresher_recovers_from_401_during_polling(self):
    real_call_tool = smoke_test.McpClient.call_tool
    checker = _StubChecker(valid_tokens={_ALLOWED_TOKEN})
    refreshes = 0
    expired = False

    def wrapped_call_tool(client, name, arguments, token):
      nonlocal expired
      if name == "get_batch_job" and not expired:
        expired = True
        checker.valid_tokens = {_REFRESHED_TOKEN}
      return real_call_tool(client, name, arguments, token)

    def refresher() -> str:
      nonlocal refreshes
      refreshes += 1
      return _REFRESHED_TOKEN

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      report, backend, logs = self._run_against_fixture(
          env_overrides={"CONFIRMATION_MODE": "platform"},
          checker=checker,
          token_refresher=refresher,
      )
    self.assertEqual(refreshes, 1)
    self.assertEqual(len(backend.job_order), 2)
    self.assertTrue(all(step.status == "PASS" for step in report.steps))
    self.assertTrue(any("refreshing bearer token" in line for line in logs))

  def test_token_refresher_recovers_from_401_during_cleanup(self):
    real_call_tool = smoke_test.McpClient.call_tool
    checker = _StubChecker(valid_tokens={_ALLOWED_TOKEN})
    backend = _FakeCloudBackend(job1_states=("RUNNING",))
    logs: list[str] = []
    refreshes = 0
    expired = False

    def wrapped_call_tool(client, name, arguments, token):
      nonlocal expired
      if name == "cancel_batch_job" and not expired:
        expired = True
        checker.valid_tokens = {_REFRESHED_TOKEN}
      return real_call_tool(client, name, arguments, token)

    def refresher() -> str:
      nonlocal refreshes
      refreshes += 1
      return _REFRESHED_TOKEN

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=wrapped_call_tool,
        autospec=True,
    ):
      with self.assertRaisesRegex(smoke_test.SmokeError, "did not reach"):
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "platform"},
            checker=checker,
            backend=backend,
            cfg_overrides={"job_timeout_seconds": 2.0},
            token_refresher=refresher,
            logs_out=logs,
        )
    self.assertEqual(refreshes, 1)
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])
    self.assertTrue(
        any("[CLEANUP] requested cancel" in line for line in logs), logs
    )
    self.assertNotIn(_REFRESHED_TOKEN, "\n".join(logs))

  def test_chat_mode_rejected_confirmation_surfaces_reason_and_redacts_token(
      self,
  ):
    real_call_tool = smoke_test.McpClient.call_tool
    live_secret = "LIVE-SECRET-CONFIRMATION-TOKEN"

    # Case 1: second submit_batch_job returns confirmation_required with reason.
    def reject_submit(client, name, arguments, token):
      if name == "submit_batch_job" and "confirmation_token" in arguments:
        return {
            "status": "confirmation_required",
            "confirmation_token": live_secret,
            "reason": "confirmation_token is invalid or expired",
        }
      return real_call_tool(client, name, arguments, token)

    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=reject_submit,
        autospec=True,
    ):
      with self.assertRaises(smoke_test.SmokeError) as cm:
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "chat"},
            cfg_overrides={"mode": "chat"},
        )
    self.assertIn("confirmation rejected", str(cm.exception))
    self.assertIn("confirmation_token is invalid or expired", str(cm.exception))
    self.assertNotIn(live_secret, str(cm.exception))

    # Case 2: second cancel_batch_job returns confirmation_required with reason.
    def reject_cancel(client, name, arguments, token):
      if name == "cancel_batch_job" and "confirmation_token" in arguments:
        return {
            "status": "confirmation_required",
            "confirmation_token": live_secret,
            "reason": "confirmation_token is invalid or expired",
        }
      return real_call_tool(client, name, arguments, token)

    logs: list[str] = []
    with mock.patch.object(
        smoke_test.McpClient,
        "call_tool",
        side_effect=reject_cancel,
        autospec=True,
    ):
      with self.assertRaises(smoke_test.SmokeError) as cm2:
        self._run_against_fixture(
            env_overrides={"CONFIRMATION_MODE": "chat"},
            cfg_overrides={"mode": "chat"},
            logs_out=logs,
        )
    self.assertIn("confirmation_required", str(cm2.exception))
    self.assertIn(
        "confirmation_token is invalid or expired", str(cm2.exception)
    )
    self.assertNotIn(live_secret, str(cm2.exception))
    self.assertNotIn(live_secret, "\n".join(logs))

  def test_gpu_mode_full_flow_verifies_nvidia_smi_and_card(self):
    backend = _FakeCloudBackend(gpu_bytes=b"NVIDIA L4, 23034 MiB\n")
    report, _, _ = self._run_against_fixture(
        env_overrides={
            "CONFIRMATION_MODE": "platform",
            "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
            "GPU_MACHINE_TYPES": "g2-standard-4,g2-standard-24",
            "GPU_VM_IMAGE": "cos",
        },
        backend=backend,
        cfg_overrides={
            "mode": "platform",
            "gpu": True,
            "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
        },
    )
    self.assertEqual(len(backend.job_order), 2)
    job1_spec = backend.jobs_by_id[backend.job_order[0]]
    inst = job1_spec["allocationPolicy"]["instances"][0]
    self.assertTrue(inst["installGpuDrivers"])
    self.assertEqual(inst["policy"]["machineType"], "g2-standard-4")
    self.assertEqual(inst["policy"]["provisioningModel"], "STANDARD")
    self.assertEqual(
        inst["policy"]["accelerators"], [{"type": "nvidia-l4", "count": "1"}]
    )
    task_spec = job1_spec["taskGroups"][0]["taskSpec"]
    self.assertEqual(task_spec["maxRetryCount"], 0)
    commands = task_spec["runnables"][0]["container"]["commands"]
    self.assertEqual(commands[:2], ["/bin/bash", "-c"])
    self.assertIn("nvidia-smi", commands[2])
    step_by_name = {step.name: step for step in report.steps}
    self.assertIn("gpu_nvidia_smi", step_by_name)
    self.assertIn("NVIDIA L4", step_by_name["gpu_nvidia_smi"].detail)
    self.assertTrue(all(step.status == "PASS" for step in report.steps))

  def test_gpu_mode_requires_container_image(self):
    backend = _FakeCloudBackend()
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "--gpu requires --container-image"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend,
          cfg_overrides={"mode": "platform", "gpu": True},
      )
    self.assertEqual(backend.job_order, [])

  def test_gpu_mode_fails_fast_on_quota_error_hint_and_cancels(self):
    backend = _FakeCloudBackend(
        job1_states=("SCHEDULED",),
        job1_status_events=[
            {"description": "Quota 'NVIDIA_L4_GPUS' exceeded in us-central1"}
        ],
    )
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "blocked in state SCHEDULED.*Quota exceeded"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend,
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )
    self.assertEqual(backend.cancel_calls, [backend.job_order[0]])

  def test_gpu_mode_fails_when_gpu_txt_missing(self):
    backend = _FakeCloudBackend(gpu_bytes=None)
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "did not contain gpu.txt"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend,
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )

  def test_gpu_mode_rejects_cpu_machine_before_submit_and_checks_count(self):
    # Passing a CPU machine_type with --gpu fails during preflight before any
    # billed Batch job is created.
    backend = _FakeCloudBackend()
    with self.assertRaisesRegex(
        smoke_test.SmokeError,
        "machine_type='e2-standard-4' missing valid gpu metadata",
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend,
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "machine_type": "e2-standard-4",
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )
    self.assertEqual(backend.job_order, [])

    # 2-GPU shape with only 1 nvidia-smi line fails gpu.txt count check.
    backend_mismatch = _FakeCloudBackend(gpu_bytes=b"NVIDIA L4, 23034 MiB\n")
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "reported 1 GPU\\(s\\), expected 2"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-24",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend_mismatch,
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "machine_type": "g2-standard-24",
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )

    # 2-GPU shape with 1 valid GPU line + 1 non-NVIDIA warning line fails.
    backend_mixed = _FakeCloudBackend(
        gpu_bytes=b"NVIDIA L4, 23034 MiB\nWARNING: unrelated message\n"
    )
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "did not report an NVIDIA GPU on every line"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-24",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend_mixed,
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "machine_type": "g2-standard-24",
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )

  def test_gpu_chat_mode_and_job2_cancel_ignores_error_hint(self):
    # Chat mode works with --gpu, and Job 2 cancel polling waits for CANCELLED
    # even if an intermediate SCHEDULED poll carries an error_hint.
    backend = _FakeCloudBackend(
        gpu_bytes=b"NVIDIA L4, 23034 MiB\nNVIDIA L4, 23034 MiB\n",
        job2_cancel_states=(
            "SCHEDULED",
            "CANCELLATION_IN_PROGRESS",
            "CANCELLED",
        ),
        job2_status_events=[
            {"description": "Quota 'NVIDIA_L4_GPUS' exceeded in us-central1"}
        ],
    )
    report, _, _ = self._run_against_fixture(
        env_overrides={
            "CONFIRMATION_MODE": "chat",
            "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
            "GPU_MACHINE_TYPES": "g2-standard-24",
            "GPU_VM_IMAGE": "cos",
        },
        backend=backend,
        cfg_overrides={
            "mode": "chat",
            "gpu": True,
            "machine_type": "g2-standard-24",
            "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
        },
    )
    self.assertEqual(report.mode, "chat")
    self.assertEqual(len(backend.job_order), 2)
    self.assertTrue(all(step.status == "PASS" for step in report.steps))

  def test_cpu_mode_does_not_fail_fast_on_transient_stockout_hint(self):
    backend = _FakeCloudBackend(
        job1_states=("SCHEDULED", "RUNNING", "SUCCEEDED"),
        job1_status_events=[
            {"description": "CODE_GCE_ZONE_RESOURCE_POOL_EXHAUSTED"}
        ],
    )
    report, _, _ = self._run_against_fixture(
        env_overrides={"CONFIRMATION_MODE": "platform"},
        backend=backend,
        cfg_overrides={"mode": "platform"},
    )
    self.assertTrue(all(step.status == "PASS" for step in report.steps))

  def test_gpu_error_diagnostics_accelerators_and_sanitization(self):
    # Direct FAILED transition appends error_hint to diagnostic.
    backend_fail = _FakeCloudBackend(
        job1_states=("FAILED",),
        job1_status_events=[
            {"description": "Quota 'NVIDIA_L4_GPUS' exceeded in us-central1"}
        ],
        empty_log_polls=0,
    )
    with self.assertRaisesRegex(
        smoke_test.SmokeError,
        "ended in state 'FAILED'.*error_hint: Quota exceeded",
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=backend_fail,
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )

    # Missing or wrong-count accelerators on SUCCEEDED GPU job raises.
    real_call_tool = smoke_test.McpClient.call_tool

    def strip_acc(client, name, arguments, token):
      res = real_call_tool(client, name, arguments, token)
      if name == "get_batch_job" and res.get("state") == "SUCCEEDED":
        res = dict(res, accelerators=[{"type": "nvidia-l4", "count": 99}])
      return res

    with (
        mock.patch.object(
            smoke_test.McpClient,
            "call_tool",
            side_effect=strip_acc,
            autospec=True,
        ),
        self.assertRaisesRegex(
            smoke_test.SmokeError, "missing expected accelerator"
        ),
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=_FakeCloudBackend(gpu_bytes=b"NVIDIA L4, 23034 MiB\n"),
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )

    # Non-NVIDIA gpu.txt content raises.
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "did not report an NVIDIA GPU"
    ):
      self._run_against_fixture(
          env_overrides={
              "CONFIRMATION_MODE": "platform",
              "ALLOWED_IMAGE_PREFIXES": "us-docker.pkg.dev/demo/",
              "GPU_MACHINE_TYPES": "g2-standard-4",
              "GPU_VM_IMAGE": "cos",
          },
          backend=_FakeCloudBackend(gpu_bytes=b"no devices found\n"),
          cfg_overrides={
              "mode": "platform",
              "gpu": True,
              "container_image": "us-docker.pkg.dev/demo/cuda/pytorch:cu124",
          },
      )

    # _validate_gpu_preflight rejects bad Machine card row, and
    # _sanitize_snippet replaces control chars and caps length.
    with self.assertRaisesRegex(
        smoke_test.SmokeError, "card_fields\\['Machine'\\]"
    ):
      smoke_test._validate_gpu_preflight(
          {
              "summary": {"gpu": {"type": "nvidia-l4", "count": 1}},
              "card_fields": {"Machine": "g2-standard-4, Spot VMs"},
          },
          "platform",
          "g2-standard-4",
      )
    sanitized = smoke_test._sanitize_snippet("ok\x9b\x1b" + "x" * 400)
    self.assertTrue(sanitized.startswith("ok??"))
    self.assertEqual(len(sanitized), smoke_test._MAX_ERROR_SNIPPET)


class MainCliTest(unittest.TestCase):

  def test_main_returns_1_without_token_and_0_on_success(self):
    stderr = io.StringIO()
    with (
        mock.patch.dict("os.environ", {}, clear=True),
        contextlib.redirect_stderr(stderr),
    ):
      rc = smoke_test.main(
          ["--url", "https://svc.run.app", "--output-uri", "gs://demo-out/"]
      )
    self.assertEqual(rc, 1)
    self.assertIn("[FAIL]", stderr.getvalue())

    fake_report = smoke_test.SmokeReport(
        mode="platform",
        steps=[smoke_test.StepResult("health", "PASS", "ok")],
        job1_id="hpc-1",
        job1_output_uri="gs://demo-out/u/hpc-1/",
        job2_id="hpc-2",
    )
    stdout = io.StringIO()
    with (
        mock.patch.dict(
            "os.environ",
            {
                "MCP_BEARER_TOKEN": _ALLOWED_TOKEN,
                "CUSTOM_DENIED_TOKEN": _DENIED_TOKEN,
            },
            clear=True,
        ),
        mock.patch.object(
            smoke_test,
            "run_smoke_test",
            return_value=fake_report,
            autospec=True,
        ) as run_mock,
        contextlib.redirect_stdout(stdout),
    ):
      rc = smoke_test.main([
          "--url",
          "https://svc.run.app",
          "--output-uri",
          "gs://demo-out/",
          "--mode",
          "platform",
          "--denied-token-env",
          "CUSTOM_DENIED_TOKEN",
          "--require-denied-check",
          "--machine-type",
          "n2-standard-4",
          "--container-image",
          "mirror.gcr.io/library/busybox:latest",
          "--poll-interval",
          "7.5",
          "--timeout",
          "120",
          "--cancel-timeout",
          "45",
          "--logs-timeout",
          "25",
          "--allow-http",
      ])
    self.assertEqual(rc, 0)
    run_mock.assert_called_once_with(
        smoke_test.SmokeConfig(
            url="https://svc.run.app",
            output_uri="gs://demo-out/",
            mode="platform",
            machine_type="n2-standard-4",
            container_image="mirror.gcr.io/library/busybox:latest",
            poll_interval_seconds=7.5,
            job_timeout_seconds=120.0,
            cancel_timeout_seconds=45.0,
            logs_timeout_seconds=25.0,
            allow_http=True,
            require_denied_check=True,
        ),
        _ALLOWED_TOKEN,
        denied_token=_DENIED_TOKEN,
        token_refresher=None,
    )
    self.assertIn("SMOKE TEST PASSED", stdout.getvalue())
    self.assertNotIn(_ALLOWED_TOKEN, stdout.getvalue())
    self.assertNotIn(_DENIED_TOKEN, stdout.getvalue())

  def test_main_wires_token_refresher_from_token_cmd(self):
    fake_report = smoke_test.SmokeReport(
        mode="platform",
        steps=[smoke_test.StepResult("health", "PASS", "ok")],
    )
    tokens = iter([_ALLOWED_TOKEN, _REFRESHED_TOKEN])
    captured_refresher = []

    def fake_resolve(*, cmd, env_var, label, **kwargs):
      del env_var, kwargs
      if label == "allowed token":
        self.assertEqual(cmd, "gcloud auth print-access-token")
        return next(tokens)
      return None

    def fake_run(cfg, token, *, denied_token=None, token_refresher=None):
      del cfg, denied_token
      self.assertEqual(token, _ALLOWED_TOKEN)
      self.assertIsNotNone(token_refresher)
      captured_refresher.append(token_refresher())
      return fake_report

    with (
        mock.patch.object(
            smoke_test, "resolve_token", side_effect=fake_resolve, autospec=True
        ),
        mock.patch.object(
            smoke_test, "run_smoke_test", side_effect=fake_run, autospec=True
        ),
        contextlib.redirect_stdout(io.StringIO()),
    ):
      rc = smoke_test.main([
          "--url",
          "https://svc.run.app",
          "--output-uri",
          "gs://demo-out/",
          "--token-cmd",
          "gcloud auth print-access-token",
      ])
    self.assertEqual(rc, 0)
    self.assertEqual(captured_refresher, [_REFRESHED_TOKEN])

  def test_main_gpu_flag_and_timeout_defaults(self):
    fake_report = smoke_test.SmokeReport(
        mode="platform",
        steps=[smoke_test.StepResult("health", "PASS", "ok")],
    )
    cases = (
        ("cpu default timeout", [], False, 600.0),
        (
            "gpu default timeout",
            ["--gpu", "--container-image", "us-docker.pkg.dev/p/r/cuda:v1"],
            True,
            900.0,
        ),
        (
            "gpu explicit timeout",
            [
                "--gpu",
                "--container-image",
                "us-docker.pkg.dev/p/r/cuda:v1",
                "--timeout",
                "1200",
            ],
            True,
            1200.0,
        ),
    )
    for name, extra_argv, want_gpu, want_timeout in cases:
      with (
          self.subTest(name),
          mock.patch.dict(
              "os.environ", {"MCP_BEARER_TOKEN": _ALLOWED_TOKEN}, clear=True
          ),
          mock.patch.object(
              smoke_test,
              "run_smoke_test",
              return_value=fake_report,
              autospec=True,
          ) as run_mock,
          contextlib.redirect_stdout(io.StringIO()),
      ):
        rc = smoke_test.main([
            "--url",
            "https://svc.run.app",
            "--output-uri",
            "gs://demo-out/",
            *extra_argv,
        ])
      self.assertEqual(rc, 0)
      cfg_passed = run_mock.call_args[0][0]
      self.assertEqual(cfg_passed.gpu, want_gpu)
      self.assertEqual(cfg_passed.job_timeout_seconds, want_timeout)


if __name__ == "__main__":
  unittest.main()
