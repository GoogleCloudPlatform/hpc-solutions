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

"""Unit tests for csw_batch_mcp.auth (no network)."""

from __future__ import annotations

import http.client
import http.server
import threading
from typing import Any
import unittest
from unittest import mock
import urllib.error
import urllib.request

from csw_batch_mcp import auth
from csw_batch_mcp import config

_TOKEN = "SECRET-ACCESS-TOKEN-12345"


def _info(**overrides):
  """A tokeninfo response for an access token: Google sends no hd there."""
  info = {
      "azp": "client-1",
      "aud": "client-1",
      "sub": "1001",
      "scope": f"openid {auth.EMAIL_SCOPE}",
      "exp": "1800000000",
      "expires_in": "3000",
      "email": "a@example.com",
      "email_verified": "true",
      "access_type": "offline",
  }
  info.update(overrides)
  return {k: v for k, v in info.items() if v is not ...}


def _profile(**overrides):
  """A userinfo response."""
  profile = {
      "sub": "1001",
      "email": "a@example.com",
      "email_verified": True,
      "hd": "example.com",
  }
  profile.update(overrides)
  return {k: v for k, v in profile.items() if v is not ...}


class _FakeClock:

  def __init__(self, now: float = 1000.0):
    self.now = now

  def __call__(self) -> float:
    return self.now


class _FakeGroupChecker:

  def __init__(self, result: bool | Exception = True):
    self.result = result
    self.calls: list[tuple[str, tuple[str, ...]]] = []

  def is_member(self, email: str, groups) -> bool:
    self.calls.append((email, tuple(groups)))
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


class TokenCheckerTest(unittest.TestCase):

  def _checker(self, info=None, profile=None, fetch=None, clock=None, **kw):
    kw.setdefault("allowed_users", ["a@example.com"])
    kw.setdefault("allowed_domains", [])
    self.userinfo = mock.Mock(return_value=profile or _profile())
    return auth.TokenChecker(
        ["client-1"],
        fetch=fetch or mock.Mock(return_value=info or _info()),
        fetch_userinfo=self.userinfo,
        clock=clock or _FakeClock(),
        **kw,
    )

  def _domain_checker(self, info=None, profile=None):
    return self._checker(
        info or _info(email="b@corp.example"),
        profile or _profile(email="b@corp.example", hd="corp.example"),
        allowed_users=[],
        allowed_domains=["corp.example"],
    )

  def test_accepts_listed_user_without_userinfo(self):
    self.assertEqual(self._checker().check(_TOKEN), "a@example.com")
    self.userinfo.assert_not_called()

  def test_email_match_is_case_insensitive(self):
    checker = self._checker(
        _info(email="A@Example.com"), allowed_users=["a@EXAMPLE.COM"]
    )
    self.assertEqual(checker.check(_TOKEN), "a@example.com")

  def test_accepts_allowed_domain_from_userinfo(self):
    checker = self._domain_checker()
    self.assertEqual(checker.check(_TOKEN), "b@corp.example")
    self.userinfo.assert_called_once_with(_TOKEN)

  def test_domain_rejects(self):
    cases = [
        ("consumer account", _profile(email="b@corp.example", hd=...)),
        ("other domain", _profile(email="b@corp.example", hd="evil.example")),
        (
            "suffix only",
            _profile(email="b@corp.example", hd="corp.example.evil"),
        ),
        (
            "sub mismatch",
            _profile(email="b@corp.example", hd="corp.example", sub="2"),
        ),
        (
            "email mismatch",
            _profile(email="c@corp.example", hd="corp.example"),
        ),
        ("null hd", _profile(email="b@corp.example", hd=None)),
    ]
    for name, profile in cases:
      with self.subTest(name), self.assertRaises(config.AuthError) as cm:
        self._domain_checker(profile=profile).check(_TOKEN)
      self.assertEqual(cm.exception.status, 403)

  def test_non_object_userinfo_fails_closed_503(self):
    checker = self._domain_checker()
    self.userinfo.return_value = ["not-a-dict"]
    with self.assertRaises(config.AuthError) as cm:
      checker.check(_TOKEN)
    self.assertEqual(cm.exception.status, 503)

  def test_domain_needs_sub_and_openid_in_tokeninfo(self):
    checker_no_sub = self._domain_checker(
        info=_info(email="b@corp.example", sub=...)
    )
    with self.assertRaises(config.AuthError) as cm:
      checker_no_sub.check(_TOKEN)
    self.assertEqual(cm.exception.status, 403)
    self.assertIn("insufficient_scope", cm.exception.www_authenticate)
    self.userinfo.assert_not_called()

    checker = self._domain_checker(
        info=_info(email="b@corp.example", sub=..., scope=auth.EMAIL_SCOPE)
    )
    with self.assertRaises(config.AuthError) as cm:
      checker.check(_TOKEN)
    self.assertIn("insufficient_scope", cm.exception.www_authenticate)
    self.assertIn("openid", str(cm.exception))
    self.userinfo.assert_not_called()

  def test_userinfo_failure_propagates(self):
    checker = self._domain_checker()
    self.userinfo.side_effect = auth.unavailable("userinfo HTTP 500")
    with self.assertRaises(config.AuthError) as cm:
      checker.check(_TOKEN)
    self.assertEqual(cm.exception.status, 503)

  def test_rejects(self):
    cases = [
        ("wrong client", _info(azp="other"), 401, "azp"),
        ("no azp", _info(azp=...), 401, "azp"),
        ("aud alone is not enough", _info(azp=..., aud="client-1"), 401, "azp"),
        ("null azp", _info(azp=None), 401, "azp"),
        ("expired", _info(expires_in="0"), 401, "expired"),
        ("bool expires_in", _info(expires_in=True), 401, "expired"),
        ("no expires_in", _info(expires_in=...), 401, "expired"),
        ("no email", _info(email=...), 403, "no email"),
        ("null email", _info(email=None), 403, "no email"),
        ("unverified", _info(email_verified="false"), 403, "not verified"),
        ("verified missing", _info(email_verified=...), 403, "not verified"),
        ("other user", _info(email="b@example.com"), 403, "ALLOWED_USERS"),
    ]
    for name, info, status, reason in cases:
      with self.subTest(name), self.assertLogs(level="DEBUG") as logs:
        with self.assertRaises(config.AuthError) as cm:
          self._checker(info).check(_TOKEN)
        self.assertEqual(cm.exception.status, status)
        self.assertIn(reason, cm.exception.reason)
        self.assertIn(reason, "\n".join(logs.output))

  def test_non_object_tokeninfo(self):
    with self.assertRaises(config.AuthError) as cm:
      self._checker(fetch=mock.Mock(return_value=["x"])).check(_TOKEN)
    self.assertEqual(cm.exception.status, 503)

  def test_malformed_and_missing_bearer_rejected_locally(self):
    fetch = mock.Mock()
    with self.assertRaises(config.AuthError) as cm:
      self._checker(fetch=fetch).check("")
    self.assertEqual(cm.exception.status, 401)
    self.assertEqual(cm.exception.www_authenticate, "Bearer")

    for token in ["a b", "tok\n", "t\u00e9", "x" * 5000, "=abc"]:
      with (
          self.subTest(token=token[:10]),
          self.assertRaises(config.AuthError) as cm,
      ):
        self._checker(fetch=fetch).check(token)
      self.assertEqual(cm.exception.status, 401)
    fetch.assert_not_called()

  def test_refusals_are_cached_briefly_as_fresh_exceptions(self):
    clock = _FakeClock()
    fetch = mock.Mock(return_value=_info(email="b@example.com"))
    checker = self._checker(fetch=fetch, clock=clock)
    errors = []
    for _ in range(3):
      with self.assertRaises(config.AuthError) as cm:
        checker.check(_TOKEN)
      errors.append(cm.exception)
    self.assertEqual(fetch.call_count, 1)
    self.assertIsNot(errors[1], errors[2])
    self.assertEqual(
        [(e.status, str(e), e.reason) for e in errors[1:]],
        [(errors[0].status, str(errors[0]), errors[0].reason)] * 2,
    )
    for _, (fields, _) in checker._refused.items():
      self.assertNotIsInstance(fields, BaseException)
    clock.now += auth.REFUSAL_CACHE_SECONDS + 1
    with self.assertRaises(config.AuthError):
      checker.check(_TOKEN)
    self.assertEqual(fetch.call_count, 2)

  def test_refusals_do_not_evict_accepted_tokens(self):
    fetch = mock.Mock(return_value=_info())
    checker = self._checker(fetch=fetch)
    with mock.patch.object(auth, "TOKEN_CACHE_MAX_ENTRIES", 3):
      checker.check(_TOKEN)
      fetch.return_value = _info(email="b@example.com")
      for i in range(10):
        with self.assertRaises(config.AuthError):
          checker.check(f"{_TOKEN}{i}")
      fetch.return_value = _info(azp="other")
      self.assertEqual(checker.check(_TOKEN), "a@example.com")
    self.assertLessEqual(len(checker._refused), 3)

  def test_users_and_domains_together(self):
    def check(email, hd, scope=f"openid {auth.EMAIL_SCOPE}"):
      return self._checker(
          _info(email=email, scope=scope),
          _profile(email=email, hd=hd),
          allowed_users=["a@example.com"],
          allowed_domains=["corp.example"],
      ).check(_TOKEN)

    # Explicitly allowlisted users do not need openid even when domains are set.
    self.assertEqual(
        check("a@example.com", ..., scope=auth.EMAIL_SCOPE), "a@example.com"
    )
    self.assertEqual(check("c@corp.example", "corp.example"), "c@corp.example")
    for email, hd in [
        ("b@example.com", "example.com"),
        ("a@corp.example.evil.com", "corp.example.evil.com"),
        ("corp.example@example.com", ...),
    ]:
      with self.subTest(email=email), self.assertRaises(config.AuthError):
        check(email, hd)

  def test_caller_message_does_not_name_the_check(self):
    for info in [_info(azp="other"), _info(email="b@example.com")]:
      with self.subTest(info=info), self.assertRaises(config.AuthError) as cm:
        self._checker(info).check(_TOKEN)
      message = str(cm.exception)
      for leak in ("azp", "other", "b@example.com", "ALLOWED", "client-1"):
        self.assertNotIn(leak, message)

  def test_caches_accepted_token_bounded_by_ttl_and_expiry(self):
    clock = _FakeClock()
    fetch = mock.Mock(return_value=_info(expires_in="3000"))
    checker = self._checker(fetch=fetch, clock=clock, ttl=300)
    self.assertEqual(checker.check(_TOKEN), "a@example.com")
    self.assertNotIn(_TOKEN, repr(checker._cache))
    clock.now += 299
    self.assertEqual(checker.check(_TOKEN), "a@example.com")
    self.assertEqual(fetch.call_count, 1)
    clock.now += 2
    self.assertEqual(checker.check(_TOKEN), "a@example.com")
    self.assertEqual(fetch.call_count, 2)

    # Capped by token's own expires_in.
    clock2 = _FakeClock()
    fetch2 = mock.Mock(return_value=_info(expires_in="60"))
    checker2 = self._checker(fetch=fetch2, clock=clock2, ttl=300)
    checker2.check(_TOKEN)
    clock2.now += 59
    checker2.check(_TOKEN)
    self.assertEqual(fetch2.call_count, 1)
    clock2.now += 2
    fetch2.return_value = _info(expires_in="0")
    with self.assertRaises(config.AuthError):
      checker2.check(_TOKEN)
    self.assertEqual(fetch2.call_count, 2)

  def test_401_not_cached_and_cache_size_bounded(self):
    fetch = mock.Mock(return_value=_info(azp="other"))
    checker = self._checker(fetch=fetch)
    for _ in range(2):
      with self.assertRaises(config.AuthError):
        checker.check(_TOKEN)
    self.assertEqual(fetch.call_count, 2)

    bounded = self._checker()
    with mock.patch.object(auth, "TOKEN_CACHE_MAX_ENTRIES", 3):
      for i in range(10):
        bounded.check(f"{_TOKEN}{i}")
    self.assertLessEqual(len(bounded._cache), 3)

  def test_refuses_empty_allowlists_and_bad_groups(self):
    with self.assertRaises(ValueError):
      auth.TokenChecker([], allowed_users=["a@example.com"])
    with self.assertRaises(ValueError):
      auth.TokenChecker(["client-1"])
    with self.assertRaises(ValueError):
      auth.TokenChecker(["client-1"], allowed_domains=[""])
    with self.assertRaises(ValueError):
      auth.TokenChecker(["client-1"], allowed_groups=[""])
    with self.assertRaises(ValueError):
      auth.TokenChecker(["client-1"], allowed_groups=["bad'group@example.com"])

  def test_logs_user_hash_without_email_or_token(self):
    with self.assertLogs(level="DEBUG") as logs:
      self._checker().check(_TOKEN)
      with self.assertRaises(config.AuthError):
        self._checker(_info(email="b@example.com")).check(_TOKEN)
    output = "\n".join(logs.output)
    self.assertIn(
        f"auth ok: user_hash={auth.user_audit_hash('a@example.com')}"
        " azp=client-1",
        output,
    )
    self.assertIn(
        f"token check denied: user_hash={auth.user_audit_hash('b@example.com')}"
        " azp=client-1",
        output,
    )
    self.assertNotIn("a@example.com", output)
    self.assertNotIn("b@example.com", output)
    self.assertNotIn("SECRET", output)

  def _groups_checker(
      self,
      email: str,
      hd: Any = ...,
      member: bool | Exception = True,
      scope: str = f"openid {auth.EMAIL_SCOPE}",
      sub: str = "1001",
      profile_sub: str = "1001",
  ):
    group_checker = _FakeGroupChecker(member)
    checker = self._checker(
        _info(email=email, scope=scope, sub=sub),
        _profile(email=email, hd=hd, sub=profile_sub),
        allowed_users=["u@example.com"],
        allowed_domains=["corp.example"],
        allowed_groups=["hpc@partner.example"],
        group_checker=group_checker,
    )
    return checker, group_checker

  def test_allowed_groups_without_group_checker_fails_closed_503(self):
    unwired = self._checker(
        _info(email="g@partner.example"),
        allowed_users=[],
        allowed_groups=["hpc@partner.example"],
    )
    with self.assertRaises(config.AuthError) as cm:
      unwired.check(_TOKEN)
    self.assertEqual(cm.exception.status, 503)
    self.assertEqual(len(unwired._refused), 0)

  def test_allowed_groups_ored_with_users_and_domains(self):
    user_checker, group_checker = self._groups_checker("u@example.com")
    self.assertEqual(user_checker.check(_TOKEN), "u@example.com")
    self.assertEqual(group_checker.calls, [])

    member_checker, group_checker = self._groups_checker(
        "g@partner.example", hd="partner.example", member=True
    )
    self.assertEqual(member_checker.check(_TOKEN), "g@partner.example")
    self.assertEqual(
        group_checker.calls, [("g@partner.example", ("hpc@partner.example",))]
    )

  def test_userinfo_503_falls_back_to_allowed_groups(self):
    ok_checker, _ = self._groups_checker("g@partner.example", member=True)
    self.userinfo.side_effect = auth.unavailable("userinfo HTTP 500")
    with self.assertLogs(level="DEBUG") as logs:
      self.assertEqual(ok_checker.check(_TOKEN), "g@partner.example")
    self.assertIn("falling back to ALLOWED_GROUPS", "\n".join(logs.output))

    no_checker, _ = self._groups_checker("no@other.example", member=False)
    self.userinfo.side_effect = auth.unavailable("userinfo HTTP 500")
    with (
        self.assertLogs(level="DEBUG"),
        self.assertRaises(config.AuthError) as cm,
    ):
      no_checker.check(_TOKEN)
    self.assertEqual(cm.exception.status, 503)

  def test_missing_openid_falls_back_to_allowed_groups(self):
    ok_checker, group_checker = self._groups_checker(
        "g@partner.example", scope=auth.EMAIL_SCOPE, member=True
    )
    self.assertEqual(ok_checker.check(_TOKEN), "g@partner.example")
    self.assertEqual(
        group_checker.calls, [("g@partner.example", ("hpc@partner.example",))]
    )
    self.userinfo.assert_not_called()

    no_checker, _ = self._groups_checker(
        "no@other.example", scope=auth.EMAIL_SCOPE, member=False
    )
    with self.assertRaises(config.AuthError) as cm:
      no_checker.check(_TOKEN)
    self.assertEqual(cm.exception.status, 403)
    self.assertIn("insufficient_scope", cm.exception.www_authenticate)

  def test_group_checker_503_fails_closed_without_caching(self):
    err_checker, _ = self._groups_checker(
        "g@partner.example",
        hd="partner.example",
        member=auth.unavailable("groups HTTP 500"),
    )
    with self.assertRaises(config.AuthError) as cm:
      err_checker.check(_TOKEN)
    self.assertEqual(cm.exception.status, 503)
    self.assertEqual(len(err_checker._refused), 0)

  def test_userinfo_403_does_not_fall_back_to_allowed_groups(self):
    checker_403, group_checker = self._groups_checker(
        "g@partner.example",
        hd="corp.example",
        sub="sub-1",
        profile_sub="sub-other",
        member=True,
    )
    with self.assertRaises(config.AuthError) as cm:
      checker_403.check(_TOKEN)
    self.assertEqual(cm.exception.status, 403)
    self.assertEqual(group_checker.calls, [])


class AuthLookupTest(unittest.TestCase):

  def _open(self, body: bytes):
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = body
    return mock.patch.object(auth, "open_no_redirect", return_value=resp)

  def test_tokeninfo_posts_token_in_body(self):
    with self._open(b'{"azp": "c"}') as opener:
      self.assertEqual(auth._tokeninfo(_TOKEN), {"azp": "c"})
    req = opener.call_args[0][0]
    self.assertEqual(req.get_method(), "POST")
    self.assertEqual(req.full_url, auth.TOKENINFO_URL)
    self.assertNotIn("SECRET", req.full_url)
    self.assertIn(b"SECRET", req.data)

  def test_userinfo_sends_bearer_header(self):
    with self._open(b'{"hd": "example.com"}') as opener:
      self.assertEqual(auth._userinfo(_TOKEN), {"hd": "example.com"})
    req = opener.call_args[0][0]
    self.assertEqual(req.full_url, auth.USERINFO_URL)
    self.assertEqual(req.get_header("Authorization"), f"Bearer {_TOKEN}")

  def test_errors_and_redirects_fail_closed(self):
    cases = [
        (urllib.error.HTTPError("u", 400, "bad", {}, None), 401),
        (urllib.error.HTTPError("u", 401, "bad", {}, None), 401),
        (urllib.error.HTTPError("u", 302, "redirect", {}, None), 503),
        (urllib.error.HTTPError("u", 500, "oops", {}, None), 503),
        (urllib.error.URLError("down"), 503),
        (http.client.RemoteDisconnected("closed"), 503),
        (TimeoutError(), 503),
    ]
    for lookup in (auth._tokeninfo, auth._userinfo):
      for error, status in cases:
        with self.subTest(lookup=lookup.__name__, status=status):
          with mock.patch.object(auth, "open_no_redirect", side_effect=error):
            with self.assertRaises(config.AuthError) as cm:
              lookup(_TOKEN)
          self.assertEqual(cm.exception.status, status)
          self.assertNotIn("SECRET", cm.exception.reason)

  def test_non_json_non_finite_and_oversized_responses(self):
    for body in (
        b"<html>",
        b'{"expires_in": NaN}',
        b'{"expires_in": 1e999}',
        b" " * (auth._MAX_UPSTREAM_BYTES + 1),
    ):
      with self.subTest(length=len(body)):
        with self._open(body), self.assertRaises(config.AuthError) as cm:
          auth._tokeninfo(_TOKEN)
        self.assertEqual(cm.exception.status, 503)

  def test_no_redirect_opener_refuses_302_without_following(self):
    seen_paths: list[str] = []

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):

      def do_GET(self):
        seen_paths.append(self.path)
        if self.path == "/start":
          self.send_response(302)
          self.send_header("Location", "/secret-target")
          self.end_headers()
          return
        self.send_response(200)
        self.end_headers()

      def log_message(self, format_str, *args):
        del format_str, args

    server = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    self.addCleanup(server.server_close)
    self.addCleanup(server.shutdown)

    # Build a fresh opener under a dead HTTP_PROXY (with NO_PROXY cleared) to
    # verify ProxyHandler({}) actually ignores environment proxy settings.
    proxy_env = {
        "HTTP_PROXY": "http://127.0.0.1:1",
        "http_proxy": "http://127.0.0.1:1",
        "NO_PROXY": "",
        "no_proxy": "",
    }
    with mock.patch.dict("os.environ", proxy_env):
      opener = auth._build_opener()
      req = urllib.request.Request(f"http://127.0.0.1:{port}/start")
      with self.assertRaises(urllib.error.HTTPError) as cm:
        opener.open(req, timeout=5)
      cm.exception.close()
    self.assertEqual(cm.exception.code, 302)
    self.assertEqual(seen_paths, ["/start"])


class MetadataTokenTest(unittest.TestCase):

  def test_caches_and_refreshes_using_monotonic_clock(self):
    clock = _FakeClock(1000.0)
    responses = [
        b'{"access_token": "sa-tok-1", "expires_in": 600}',
        b'{"access_token": "sa-tok-2", "expires_in": 600}',
    ]
    calls = []

    def fake_open(req, timeout):
      del timeout
      calls.append(req)
      resp = mock.MagicMock()
      resp.__enter__.return_value.read.return_value = responses[len(calls) - 1]
      return resp

    provider = auth.MetadataToken(clock=clock)
    with mock.patch.object(auth, "open_no_redirect", side_effect=fake_open):
      self.assertEqual(provider(), "sa-tok-1")
      self.assertEqual(calls[0].get_header("Metadata-flavor"), "Google")
      clock.now += 400
      self.assertEqual(provider(), "sa-tok-1")
      self.assertEqual(len(calls), 1)
      # Within 120s refresh margin -> fetches fresh token.
      clock.now += 100
      self.assertEqual(provider(), "sa-tok-2")
      self.assertEqual(len(calls), 2)

  def test_invalid_or_unreachable_metadata_raises_tool_error(self):
    for payload in (
        b"not json",
        b"[]",
        b'{"access_token": "", "expires_in": 600}',
        b'{"access_token": "t", "expires_in": true}',
        b'{"access_token": "t", "expires_in": 0}',
        b'{"access_token": "t", "expires_in": 1e999}',
        b"x" * (auth._MAX_UPSTREAM_BYTES + 1),
    ):
      with self.subTest(payload=payload[:20]):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = payload
        with (
            mock.patch.object(auth, "open_no_redirect", return_value=resp),
            self.assertRaises(config.ToolError),
        ):
          auth.MetadataToken(clock=_FakeClock())()

    http_err = urllib.error.HTTPError("u", 404, "missing", {}, None)
    with (
        mock.patch.object(auth, "open_no_redirect", side_effect=http_err),
        self.assertRaises(config.ToolError) as cm,
    ):
      auth.MetadataToken(clock=_FakeClock())()
    self.assertIn("HTTP 404", str(cm.exception))

    with (
        mock.patch.object(
            auth, "open_no_redirect", side_effect=urllib.error.URLError("down")
        ),
        self.assertRaises(config.ToolError),
    ):
      auth.MetadataToken(clock=_FakeClock())()


if __name__ == "__main__":
  unittest.main()
