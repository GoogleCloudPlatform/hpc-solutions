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

"""Unit tests for csw_batch_mcp.groups (no network)."""

from __future__ import annotations

import http.client
import io
import unittest
from unittest import mock
import urllib.error

from csw_batch_mcp import auth
from csw_batch_mcp import config
from csw_batch_mcp import groups


class _FakeClock:

  def __init__(self, now: float = 5000.0):
    self.now = now

  def __call__(self) -> float:
    return self.now


class GroupCheckerTest(unittest.TestCase):

  _SA_TOK = "SECRET-RUNTIME-SA-TOKEN"
  _GROUP = "hpc-users@corp.example"
  _USER = "alice@corp.example"

  def test_transitive_member_and_non_member_cached_and_expires(self):
    clock = _FakeClock(5000.0)
    calls: list[str] = []

    def fetch(url: str, token: str):
      self.assertEqual(token, self._SA_TOK)
      calls.append(url)
      if "groups:lookup" in url:
        self.assertIn("groupKey.id=hpc-users%40corp.example", url)
        return 200, {"name": "groups/01abc"}
      if "checkTransitiveMembership" in url:
        if "alice%40corp.example" in url:
          return 200, {"hasMembership": True}
        return 200, {}
      if "memberships:lookup" in url:
        # Purely indirect (nested subgroup) membership: no direct record.
        return 404, "Error(4006): Membership not found."
      raise AssertionError(f"unexpected url {url}")

    gc = groups.GroupChecker(
        sa_token=lambda: self._SA_TOK, fetch=fetch, clock=clock, ttl=300
    )
    with self.assertLogs(level="INFO") as logs:
      self.assertTrue(gc.check_group(self._USER, self._GROUP))
      # Cached hit within TTL (mixed case normalizes to the same cache key).
      self.assertTrue(
          gc.check_group("Alice@Corp.Example", "HPC-Users@CORP.EXAMPLE")
      )
      self.assertEqual(len(calls), 3)
      # Negative result also cached (uses cached group name -> 1 call).
      self.assertFalse(gc.check_group("other@corp.example", self._GROUP))
      self.assertFalse(gc.check_group("other@corp.example", self._GROUP))
      self.assertEqual(len(calls), 4)

    output = "\n".join(logs.output)
    self.assertIn("group check (transitive):", output)
    self.assertIn(f"user_hash={auth.user_audit_hash(self._USER)}", output)
    self.assertNotIn("SECRET", output)
    self.assertNotIn(self._USER, output)
    self.assertNotIn("SECRET", repr(gc._memberships))
    self.assertNotIn("SECRET", repr(gc._group_names))

    # After TTL expires, re-fetches group name, transitive check, and lookup.
    clock.now += 301
    self.assertTrue(gc.check_group(self._USER, self._GROUP))
    self.assertEqual(len(calls), 7)

  def test_non_member_roles_rejected_on_direct_and_transitive_paths(self):
    # Direct path: active roles accepted; 404 from memberships.get (BLOCKED,
    # APPLICANT, INVITEE, REJECTED) or non-active/empty roles rejected.
    for role_name in ("MEMBER", "MANAGER", "OWNER"):
      with self.subTest(active_role=role_name):
        fetch = mock.Mock(
            side_effect=[
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": "groups/01abc/memberships/m1"}),
                (
                    200,
                    {
                        "name": "groups/01abc/memberships/m1",
                        "roles": [{"name": role_name}],
                    },
                ),
            ]
        )
        gc = groups.GroupChecker(
            sa_token=lambda: self._SA_TOK, fetch=fetch, clock=_FakeClock()
        )
        self.assertTrue(gc.check_group(self._USER, self._GROUP))

    for label, get_resp in [
        ("memberships.get 404 (BLOCKED/APPLICANT/INVITEE/REJECTED)", (404, "")),
        ("memberships.get empty roles", (200, {"roles": []})),
        (
            "memberships.get non-active role",
            (200, {"roles": [{"name": "BLOCKED"}]}),
        ),
        (
            "memberships.get mixed active and non-active role",
            (200, {"roles": [{"name": "MEMBER"}, {"name": "BLOCKED"}]}),
        ),
    ]:
      with self.subTest(direct_reject=label):
        fetch = mock.Mock(
            side_effect=[
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": "groups/01abc/memberships/m1"}),
                get_resp,
            ]
        )
        gc = groups.GroupChecker(
            sa_token=lambda: self._SA_TOK, fetch=fetch, clock=_FakeClock()
        )
        self.assertFalse(gc.check_group(self._USER, self._GROUP))

      with self.subTest(transitive_reject=label):
        fetch = mock.Mock(
            side_effect=[
                (200, {"name": "groups/01abc"}),
                (200, {"hasMembership": True}),
                (200, {"name": "groups/01abc/memberships/m1"}),
                get_resp,
            ]
        )
        gc = groups.GroupChecker(
            sa_token=lambda: self._SA_TOK, fetch=fetch, clock=_FakeClock()
        )
        self.assertFalse(gc.check_group(self._USER, self._GROUP))

    # Transitive path: direct active member is accepted.
    fetch_direct_ok = mock.Mock(
        side_effect=[
            (200, {"name": "groups/01abc"}),
            (200, {"hasMembership": True}),
            (200, {"name": "groups/01abc/memberships/m1"}),
            (
                200,
                {
                    "name": "groups/01abc/memberships/m1",
                    "roles": [{"name": "MEMBER"}],
                },
            ),
        ]
    )
    gc_ok = groups.GroupChecker(
        sa_token=lambda: self._SA_TOK, fetch=fetch_direct_ok, clock=_FakeClock()
    )
    self.assertTrue(gc_ok.check_group(self._USER, self._GROUP))

  def test_special_and_malformed_emails_avoid_cel_injection(self):
    clock = _FakeClock(5500.0)
    seen: list[str] = []

    def fetch(url: str, token: str):
      del token
      seen.append(url)
      if "groups:lookup" in url:
        return 200, {"name": "groups/01abc"}
      if "memberships:lookup" in url:
        if "o%27brien%40corp.example" in url:
          return 200, {"name": "groups/01abc/memberships/m1"}
        return 404, "Error(2029): Membership not found."
      if url.endswith("/groups/01abc/memberships/m1"):
        return 200, {
            "name": "groups/01abc/memberships/m1",
            "roles": [{"name": "MEMBER"}],
        }
      raise AssertionError(f"must not call transitive endpoint: {url}")

    gc = groups.GroupChecker(
        sa_token=lambda: self._SA_TOK, fetch=fetch, clock=clock
    )
    # Apostrophe email routes directly to memberships:lookup without marking
    # the domain direct-only.
    self.assertTrue(gc.check_group("o'brien@corp.example", self._GROUP))
    self.assertEqual(len(gc._direct_only), 0)
    self.assertTrue(any("memberships:lookup" in u for u in seen))

    # Valid emails with &&/== or Cloud Identity v1 reserved substrings route to
    # memberships:lookup (never CEL query).
    for special_email in [
        "x&&member_key_id==alice@corp.example",
        "test_member_id@corp.example",
        "test_member_key_namespace@corp.example",
    ]:
      with self.subTest(special_email=special_email):
        self.assertFalse(gc.check_group(special_email, self._GROUP))

    # Quoted / whitespace / control-char / slash emails fail closed locally.
    prev_calls = len(seen)
    for bad_email in [
        '"x&&member_key_id==alice@corp.example"@evil.example',
        "a b@corp.example",
        "a/b@corp.example",
        "a\\b@corp.example",
        "a@b@corp.example",
        "not-an-email",
    ]:
      with self.subTest(bad_email=bad_email):
        self.assertFalse(gc.check_group(bad_email, self._GROUP))
    self.assertEqual(len(seen), prev_calls)

  def test_fallback_to_direct_lookup_on_non_premium_403(self):
    for label, err_msg in [
        (
            "Error 3005",
            (
                "Error(3005): Non-premium customers do not have access to"
                " certain premium features."
            ),
        ),
        (
            "Error 3006",
            (
                "Error(3006): This feature (checkTransitiveMembership) requires"
                " a premium SKU."
            ),
        ),
    ]:
      with self.subTest(label):
        clock = _FakeClock(6000.0)
        calls: list[str] = []

        def fetch(url: str, token: str, msg: str = err_msg):
          self.assertEqual(token, self._SA_TOK)
          calls.append(url)
          if "groups:lookup" in url:
            return 200, {"name": "groups/01abc"}
          if "checkTransitiveMembership" in url:
            if "enterprise.example" in url:
              return 200, {"hasMembership": True}
            return 403, msg
          if "memberships:lookup" in url:
            if "alice%40corp.example" in url:
              return 200, {"name": "groups/01abc/memberships/m1"}
            return 404, "Error(2029): Membership not found."
          if url.endswith("/groups/01abc/memberships/m1"):
            return (
                200,
                {
                    "name": "groups/01abc/memberships/m1",
                    "roles": [{"name": "MEMBER"}],
                },
            )
          raise AssertionError(f"unexpected url {url}")

        gc = groups.GroupChecker(
            sa_token=lambda: self._SA_TOK, fetch=fetch, clock=clock, ttl=300
        )
        with self.assertLogs(level="INFO") as logs:
          self.assertTrue(gc.check_group(self._USER, self._GROUP))
          self.assertFalse(gc.check_group("nope@corp.example", self._GROUP))
          # Both cached on second call.
          self.assertTrue(gc.check_group(self._USER, self._GROUP))
          self.assertFalse(gc.check_group("nope@corp.example", self._GROUP))
          # External non-premium domain does not downgrade enterprise.example.
          self.assertTrue(
              gc.check_group("nested@enterprise.example", self._GROUP)
          )
        output = "\n".join(logs.output)
        self.assertIn("falling back to direct memberships:lookup", output)
        self.assertIn("group check (direct):", output)
        self.assertNotIn("SECRET", output)
        # 1 groups:lookup + 1 cached 403 + 2 direct (lookup+get for alice,
        # lookup for nope) + 2 enterprise (transitive + lookup 404).
        self.assertEqual(len(calls), 7)

        # After TTL expires, _direct_only expires and transitive is retried.
        clock.now += 301
        self.assertTrue(gc.check_group(self._USER, self._GROUP))
        self.assertTrue(
            any("checkTransitiveMembership" in u for u in calls[7:])
        )

  def test_fails_closed_on_errors_without_caching(self):
    cases = [
        (
            "groups:lookup 403",
            [(403, "Error(2028): Permission denied")],
            "Error(2028)",
        ),
        (
            "groups:lookup path traversal name",
            [(200, {"name": "../evil"})],
            "invalid name",
        ),
        (
            "groups:lookup dotdot segment",
            [(200, {"name": "groups/.."})],
            "invalid name",
        ),
        (
            "groups:lookup embedded dotdot",
            [(200, {"name": "groups/a..b"})],
            "invalid name",
        ),
        (
            "transitive 403 echoing caller email scrubs email from reason",
            [
                (200, {"name": "groups/01abc"}),
                (403, f"Error(2028): Permission denied for {self._USER}"),
            ],
            "Error(2028): Permission denied for <member>",
        ),
        (
            "transitive 403 echoing URL-encoded email scrubs it from reason",
            [
                (200, {"name": "groups/01abc"}),
                (
                    403,
                    "Error(2028): failed for memberKey.id=alice%40corp.example",
                ),
            ],
            "Error(2028): failed for memberKey.id=<member>",
        ),
        (
            "transitive 403 scrubs email crossing 200-char boundary",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(2028): " + "x" * 182 + self._USER),
            ],
            "<memb",
        ),
        (
            "transitive 403 echoing non-premium email does not fall back",
            [
                (200, {"name": "groups/01abc"}),
                (
                    403,
                    (
                        "Error(2028): Permission denied for"
                        " bob@non-premium.example"
                    ),
                ),
            ],
            "Error(2028)",
        ),
        (
            "transitive non-bool hasMembership",
            [
                (200, {"name": "groups/01abc"}),
                (200, {"hasMembership": "true"}),
            ],
            "non-bool",
        ),
        (
            "direct lookup 500",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (500, "internal error"),
            ],
            "internal error",
        ),
        (
            "direct lookup 200 empty name",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": ""}),
            ],
            "invalid name",
        ),
        (
            "direct lookup 200 wrong group prefix",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": "groups/other/memberships/m1"}),
            ],
            "invalid name",
        ),
        (
            "direct lookup 200 path traversal",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": "groups/01abc/memberships/.."}),
            ],
            "invalid name",
        ),
        (
            "memberships.get 500",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": "groups/01abc/memberships/m1"}),
                (500, f"failed for {self._USER}"),
            ],
            "memberships.get HTTP 500",
        ),
        (
            "memberships.get invalid roles",
            [
                (200, {"name": "groups/01abc"}),
                (403, "Error(3005): Non-premium customers"),
                (200, {"name": "groups/01abc/memberships/m1"}),
                (200, {"roles": "MEMBER"}),
            ],
            "invalid roles",
        ),
        (
            "transitive direct-role lookup 500 fails closed",
            [
                (200, {"name": "groups/01abc"}),
                (200, {"hasMembership": True}),
                (500, "lookup down"),
            ],
            "lookup down",
        ),
    ]
    for name, responses, expected_reason in cases:
      with self.subTest(name):
        fetch = mock.Mock(side_effect=responses)
        gc = groups.GroupChecker(
            sa_token=lambda: self._SA_TOK, fetch=fetch, clock=_FakeClock()
        )
        with self.assertRaises(config.AuthError) as cm:
          gc.check_group(self._USER, self._GROUP)
        self.assertEqual(cm.exception.status, 503)
        self.assertIn(expected_reason, cm.exception.reason)
        self.assertNotIn("alice", cm.exception.reason.lower())
        self.assertEqual(len(gc._memberships), 0)
        self.assertEqual(fetch.call_count, len(responses))

    # Metadata token failure also fails closed with 503.
    gc_no_tok = groups.GroupChecker(
        sa_token=mock.Mock(side_effect=config.ToolError("metadata down")),
        fetch=mock.Mock(),
    )
    with self.assertRaises(config.AuthError) as cm:
      gc_no_tok.check_group(self._USER, self._GROUP)
    self.assertEqual(cm.exception.status, 503)

  def test_is_member_or_and_fail_closed_across_groups(self):
    def make_checker(responses: dict[str, tuple[int, object]]):
      def fetch(url: str, token: str):
        self.assertEqual(token, self._SA_TOK)
        for key, result in responses.items():
          if key in url:
            return result
        raise AssertionError(f"unexpected url {url}")

      return groups.GroupChecker(
          sa_token=lambda: self._SA_TOK, fetch=fetch, clock=_FakeClock()
      )

    # Group 1 errors, group 2 confirms membership -> True (logs warning once).
    gc_recover = make_checker({
        "g1%40corp.example": (500, "g1 down"),
        "g2%40corp.example": (200, {"name": "groups/g2"}),
        "groups/g2/memberships:checkTransitiveMembership": (
            200,
            {"hasMembership": True},
        ),
        "groups/g2/memberships:lookup": (404, "not found"),
    })
    with self.assertLogs(level="WARNING") as logs:
      self.assertTrue(
          gc_recover.is_member(
              self._USER, ("g1@corp.example", "g2@corp.example")
          )
      )
    output = "\n".join(logs.output)
    self.assertIn("g1@corp.example", output)
    self.assertNotIn(self._USER, output)

    # Group 1 errors, group 2 says False -> raises 503 without extra WARNING.
    gc_fail = make_checker({
        "g1%40corp.example": (500, "g1 down"),
        "g2%40corp.example": (200, {"name": "groups/g2"}),
        "groups/g2/": (200, {"hasMembership": False}),
    })
    with self.assertNoLogs(level="WARNING"):
      with self.assertRaises(config.AuthError) as cm:
        gc_fail.is_member(self._USER, ("g1@corp.example", "g2@corp.example"))
    self.assertEqual(cm.exception.status, 503)
    self.assertIn("g1 down", cm.exception.reason)

    # Multiple groups error -> combined reason names every failing group.
    gc_multi_fail = make_checker({
        "g1%40corp.example": (500, "g1 down"),
        "g2%40corp.example": (403, "Error(2028): g2 denied"),
    })
    with self.assertNoLogs(level="WARNING"):
      with self.assertRaises(config.AuthError) as cm:
        gc_multi_fail.is_member(
            self._USER, ("g1@corp.example", "g2@corp.example")
        )
    self.assertEqual(cm.exception.status, 503)
    self.assertIn("g1@corp.example", cm.exception.reason)
    self.assertIn("g2@corp.example", cm.exception.reason)

    # Both cleanly return False -> False.
    gc_none = make_checker({
        "g1%40corp.example": (200, {"name": "groups/g1"}),
        "g2%40corp.example": (200, {"name": "groups/g2"}),
        "groups/g1/": (200, {"hasMembership": False}),
        "groups/g2/": (200, {"hasMembership": False}),
    })
    self.assertFalse(
        gc_none.is_member(self._USER, ("g1@corp.example", "g2@corp.example"))
    )

  def test_cloudidentity_get_http_and_errors(self):
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = b'{"name": "groups/1"}'
    with mock.patch.object(
        auth, "open_no_redirect", return_value=resp
    ) as opener:
      status, data = groups._cloudidentity_get(
          "https://cloudidentity.googleapis.com/v1/groups:lookup", self._SA_TOK
      )
    self.assertEqual((status, data), (200, {"name": "groups/1"}))
    req = opener.call_args[0][0]
    self.assertEqual(req.get_header("Authorization"), f"Bearer {self._SA_TOK}")

    # HTTPError returns (code, extracted message) for JSON, null message, raw
    # text, and unreadable error bodies.
    body = io.BytesIO(b'{"error": {"message": "Error(3005): Non-premium"}}')
    err = urllib.error.HTTPError("u", 403, "Forbidden", {}, body)
    with mock.patch.object(auth, "open_no_redirect", side_effect=err):
      status, msg = groups._cloudidentity_get("https://x", self._SA_TOK)
    self.assertEqual(status, 403)
    self.assertIn("Error(3005)", msg)

    null_msg_err = urllib.error.HTTPError(
        "u", 500, "Error", {}, io.BytesIO(b'{"error": {"message": null}}')
    )
    with mock.patch.object(auth, "open_no_redirect", side_effect=null_msg_err):
      status, msg = groups._cloudidentity_get("https://x", self._SA_TOK)
    self.assertEqual(status, 500)
    self.assertIsInstance(msg, str)

    raw_err = urllib.error.HTTPError(
        "u", 502, "Bad Gateway", {}, io.BytesIO(b"<html>upstream error</html>")
    )
    with mock.patch.object(auth, "open_no_redirect", side_effect=raw_err):
      status, msg = groups._cloudidentity_get("https://x", self._SA_TOK)
    self.assertEqual(status, 502)
    self.assertIn("upstream error", msg)

    broken_fp = mock.Mock(closed=False)
    broken_fp.read.side_effect = TimeoutError("read timed out")
    broken_err = urllib.error.HTTPError("u", 503, "Unavailable", {}, broken_fp)
    with mock.patch.object(auth, "open_no_redirect", side_effect=broken_err):
      status, msg = groups._cloudidentity_get("https://x", self._SA_TOK)
    self.assertEqual((status, msg), (503, ""))
    broken_fp.close.assert_called_once()

    # Network, HTTPException, non-JSON, non-finite, and oversized responses
    # raise 503 without leaking the SA token.
    for side_effect in (
        urllib.error.URLError("down"),
        TimeoutError(),
        http.client.IncompleteRead(b"partial"),
    ):
      with mock.patch.object(auth, "open_no_redirect", side_effect=side_effect):
        with self.assertRaises(config.AuthError) as cm:
          groups._cloudidentity_get("https://x", self._SA_TOK)
      self.assertEqual(cm.exception.status, 503)
      self.assertNotIn("SECRET", cm.exception.reason)

    for bad_body in (
        b"",
        b"<html>",
        b"[]",
        b'{"hasMembership": NaN}',
        b'{"n": 1e999}',
    ):
      resp.__enter__.return_value.read.return_value = bad_body
      with mock.patch.object(auth, "open_no_redirect", return_value=resp):
        with self.assertRaises(config.AuthError) as cm:
          groups._cloudidentity_get("https://x", self._SA_TOK)
      self.assertEqual(cm.exception.status, 503)

    # Valid oversized JSON must trigger the explicit byte-cap guard.
    oversized_json = b'{"a":"' + b"x" * groups._MAX_RESPONSE_BYTES + b'"}'
    resp.__enter__.return_value.read.return_value = oversized_json
    with mock.patch.object(auth, "open_no_redirect", return_value=resp):
      with self.assertRaises(config.AuthError) as cm:
        groups._cloudidentity_get("https://x", self._SA_TOK)
    self.assertEqual(cm.exception.status, 503)
    self.assertIn("too large", cm.exception.reason)


if __name__ == "__main__":
  unittest.main()
