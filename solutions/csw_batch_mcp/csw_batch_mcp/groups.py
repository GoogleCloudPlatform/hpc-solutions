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

"""Cloud Identity group-membership allowlist checks."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import http.client
import json
import logging
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from . import auth
from . import config

CLOUD_IDENTITY_API = "https://cloudidentity.googleapis.com/v1"
GROUP_CACHE_SECONDS = 300
_MAX_RESPONSE_BYTES = 65536
_MAX_ERROR_BYTES = 16384

_GROUP_NAME_RE = re.compile(r"^groups/[A-Za-z0-9][A-Za-z0-9._-]*$")
_MEMBERSHIP_NAME_RE = re.compile(
    r"^groups/[A-Za-z0-9][A-Za-z0-9._-]*/"
    r"memberships/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
_CEL_SAFE_EMAIL_RE = re.compile(r"^[a-z0-9._+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
_NON_PREMIUM_RE = re.compile(r"^Error\(300[56]\):", re.IGNORECASE)
_ACTIVE_ROLES = frozenset({"MEMBER", "MANAGER", "OWNER"})


def _cloudidentity_get(
    url: str, token: str, timeout: float = 10
) -> tuple[int, dict[str, Any] | str]:
  """Sends one GET to Cloud Identity; returns `(status, dict_or_error_text)`."""
  req = urllib.request.Request(url)
  req.add_header("Authorization", f"Bearer {token}")
  try:
    with auth.open_no_redirect(req, timeout=timeout) as resp:
      raw = resp.read(_MAX_RESPONSE_BYTES + 1)
  except urllib.error.HTTPError as e:
    code = e.code
    try:
      raw_err = e.read(_MAX_ERROR_BYTES)
    except (OSError, http.client.HTTPException):
      raw_err = b""
    finally:
      e.close()
    detail = raw_err.decode(errors="replace")
    try:
      parsed = json.loads(
          detail,
          parse_constant=config.reject_json_constant,
          parse_float=config.parse_finite_float,
      )
      msg = parsed["error"]["message"]
      detail = msg if isinstance(msg, str) else detail[:500]
    except (ValueError, KeyError, TypeError, RecursionError):
      detail = detail[:500]
    return code, detail
  except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
    raise auth.unavailable(
        f"cloudidentity unreachable: {type(e).__name__}"
    ) from None
  if len(raw) > _MAX_RESPONSE_BYTES:
    raise auth.unavailable("cloudidentity response too large")
  try:
    payload = json.loads(
        raw,
        parse_constant=config.reject_json_constant,
        parse_float=config.parse_finite_float,
    )
  except (ValueError, RecursionError):
    raise auth.unavailable("cloudidentity returned non-JSON") from None
  if not isinstance(payload, dict):
    raise auth.unavailable("cloudidentity returned a non-object")
  return 200, payload


def _is_non_premium_error(detail: Any) -> bool:
  return isinstance(detail, str) and bool(_NON_PREMIUM_RE.search(detail))


def _ci_error_detail(data: Any, email: str = "") -> str:
  """Returns a bounded Cloud Identity error snippet with `email` scrubbed."""
  if not isinstance(data, str):
    return ""
  detail = data
  if email:
    variants = dict.fromkeys((
        email,
        urllib.parse.quote(email, safe=""),
        urllib.parse.quote_plus(email),
    ))
    for variant in variants:
      if variant and variant.lower() in detail.lower():
        detail = re.sub(
            re.escape(variant), "<member>", detail, flags=re.IGNORECASE
        )
  return detail[:200]


class GroupChecker:
  """Checks Cloud Identity group membership using the service's own identity.

  Looks up each group's resource name, then calls `checkTransitiveMembership`
  (supports nested groups; requires Workspace Enterprise or Cloud Identity
  Premium). On a 403 indicating a non-premium SKU, or for caller emails that
  cannot be safely embedded in a CEL membership query, routes to direct
  `memberships:lookup` instead (which checks direct membership only and does
  not resolve nested groups).

  Because both `memberships:lookup` and `checkTransitiveMembership` can match
  non-member roles (`BLOCKED`, `APPLICANT`, `INVITEE`, `REJECTED`), every
  positive lookup verifies any direct record on the target group via
  `memberships.get` and requires active roles (`MEMBER`, `MANAGER`, or
  `OWNER`). On the transitive path, if a nested subgroup itself holds a
  non-member role on the allowlisted group, `checkTransitiveMembership` does
  not expose roles; use dedicated closed security groups for `ALLOWED_GROUPS`.

  Fails closed on any error, caches `(email, group)` results for `ttl` seconds
  using a monotonic clock (combined with `TokenChecker`'s 5-minute token cache,
  group removal can take up to ~10 minutes to take effect), and never logs
  tokens or caller emails.
  """

  def __init__(
      self,
      sa_token: Callable[[], str] | None = None,
      fetch: Callable[[str, str], tuple[int, Any]] | None = None,
      clock: Callable[[], float] = time.monotonic,
      ttl: int = GROUP_CACHE_SECONDS,
  ):
    """Initializes the Cloud Identity group membership checker.

    Args:
      sa_token: Runtime service-account access-token provider.
      fetch: Optional Cloud Identity GET override for testing.
      clock: Monotonic clock callable used for cache expiry calculations.
      ttl: Cache lifetime in seconds for group names, memberships, and SKU mode.
    """
    self._sa_token = sa_token or auth.MetadataToken()
    self._fetch = fetch or _cloudidentity_get
    self._clock = clock
    self._ttl = ttl
    self._group_names: dict[str, tuple[str, float]] = {}
    self._memberships: dict[tuple[str, str], tuple[bool, float]] = {}
    # (member_domain, group_email) -> (True, expires) for non-premium SKU.
    self._direct_only: dict[tuple[str, str], tuple[bool, float]] = {}
    self._lock = threading.Lock()

  def is_member(self, email: str, groups: Sequence[str]) -> bool:
    """Returns whether `email` belongs to any group; raises `AuthError`."""
    failed: list[tuple[str, config.AuthError]] = []
    for group in groups:
      try:
        if self.check_group(email, group):
          if failed:
            logging.warning(
                "group check succeeded via %s after errors on %s",
                group,
                ", ".join(f"{g} ({err.reason})" for g, err in failed),
            )
          return True
      except config.AuthError as e:
        logging.debug("group check error: group=%s reason=%s", group, e.reason)
        failed.append((group, e))
    if len(failed) == 1:
      raise failed[0][1]
    if failed:
      raise auth.unavailable(
          "; ".join(f"{group}: {err.reason}" for group, err in failed)
      )
    return False

  def check_group(self, email: str, group_email: str) -> bool:
    """Returns whether `email` is in `group_email`, or raises `AuthError`."""
    email = email.lower()
    group_email = group_email.lower()
    if not config.is_valid_group_email(group_email) or (
        not config.is_valid_email(email)
    ):
      return False
    cache_key = (email, group_email)
    now = self._clock()
    with self._lock:
      hit = self._memberships.get(cache_key)
      if hit and hit[1] > now:
        return hit[0]
      self._memberships.pop(cache_key, None)
    try:
      token = self._sa_token()
    except config.ToolError as e:
      raise auth.unavailable(
          f"cloudidentity credentials unavailable: {e}"
      ) from None
    group_name = self._lookup_group_name(group_email, token, now)
    direct_key = (email.rpartition("@")[2], group_email)
    with self._lock:
      direct_hit = self._direct_only.get(direct_key)
      use_direct = bool(direct_hit and direct_hit[1] > now)
      if direct_hit and not use_direct:
        self._direct_only.pop(direct_key, None)
    # The checkTransitiveMembership query syntax does not support quote
    # escaping, so emails outside [a-z0-9._+-] or containing reserved query
    # field names ('member_id', 'member_key_namespace') use direct
    # memberships:lookup without marking the domain direct-only.
    cel_unsafe = (
        not _CEL_SAFE_EMAIL_RE.fullmatch(email)
        or "member_id" in email
        or "member_key_namespace" in email
    )
    if use_direct or cel_unsafe:
      is_member = self._check_direct(group_name, group_email, email, token)
      path = "direct"
    else:
      query = urllib.parse.urlencode({"query": f"member_key_id == '{email}'"})
      url = (
          f"{CLOUD_IDENTITY_API}/{group_name}"
          f"/memberships:checkTransitiveMembership?{query}"
      )
      status, data = self._fetch(url, token)
      if status == 200:
        if not isinstance(data, dict):
          raise auth.unavailable(
              "cloudidentity checkTransitiveMembership returned non-object"
          )
        val = data.get("hasMembership", False)
        if not isinstance(val, bool):
          raise auth.unavailable(
              "cloudidentity checkTransitiveMembership returned non-bool"
          )
        if val:
          # Confirm the caller does not hold a direct non-member role (e.g.,
          # BLOCKED, APPLICANT, INVITEE, REJECTED) on the allowlisted group;
          # None means no direct edge exists (purely indirect via a subgroup).
          direct_role = self._lookup_direct_role(
              group_name, group_email, email, token
          )
          is_member = direct_role is not False
        else:
          is_member = False
        path = "transitive"
      elif status == 403 and _is_non_premium_error(data):
        logging.warning(
            "cloudidentity checkTransitiveMembership unavailable for %s"
            " (non-premium SKU); falling back to direct memberships:lookup",
            group_email,
        )
        with self._lock:
          auth.bounded_put(
              self._direct_only, direct_key, (True, now + self._ttl), now
          )
        is_member = self._check_direct(group_name, group_email, email, token)
        path = "direct"
      else:
        detail = _ci_error_detail(data, email)
        raise auth.unavailable(
            f"cloudidentity checkTransitiveMembership HTTP {status} for"
            f" {group_email}: {detail}"
        )
    logging.info(
        "group check (%s): group=%s user_hash=%s member=%s",
        path,
        group_email,
        auth.user_audit_hash(email),
        is_member,
    )
    with self._lock:
      auth.bounded_put(
          self._memberships, cache_key, (is_member, now + self._ttl), now
      )
    return is_member

  def _lookup_group_name(self, group_email: str, token: str, now: float) -> str:
    with self._lock:
      hit = self._group_names.get(group_email)
      if hit and hit[1] > now:
        return hit[0]
      self._group_names.pop(group_email, None)
    query = urllib.parse.urlencode({"groupKey.id": group_email})
    url = f"{CLOUD_IDENTITY_API}/groups:lookup?{query}"
    status, data = self._fetch(url, token)
    if status != 200:
      detail = _ci_error_detail(data)
      raise auth.unavailable(
          f"cloudidentity groups:lookup HTTP {status} for {group_email}:"
          f" {detail}"
      )
    name = auth.safe_str(data, "name")
    if not _GROUP_NAME_RE.fullmatch(name) or ".." in name:
      raise auth.unavailable(
          f"cloudidentity groups:lookup returned invalid name for {group_email}"
      )
    with self._lock:
      auth.bounded_put(
          self._group_names, group_email, (name, now + self._ttl), now
      )
    return name

  def _check_direct(
      self, group_name: str, group_email: str, email: str, token: str
  ) -> bool:
    return (
        self._lookup_direct_role(group_name, group_email, email, token) is True
    )

  def _lookup_direct_role(
      self, group_name: str, group_email: str, email: str, token: str
  ) -> bool | None:
    """Checks direct membership and active roles on `group_name`.

    Returns:
      `None` if no direct membership record exists (404 from lookup), `True` if
      a direct record exists with active roles (`MEMBER`, `MANAGER`, `OWNER`),
      or `False` if a direct record exists only with non-member roles.
    """
    query = urllib.parse.urlencode({"memberKey.id": email})
    url = f"{CLOUD_IDENTITY_API}/{group_name}/memberships:lookup?{query}"
    status, data = self._fetch(url, token)
    if status == 404:
      return None
    if status != 200:
      detail = _ci_error_detail(data, email)
      raise auth.unavailable(
          f"cloudidentity memberships:lookup HTTP {status} for {group_email}:"
          f" {detail}"
      )
    membership_name = auth.safe_str(data, "name")
    if (
        not _MEMBERSHIP_NAME_RE.fullmatch(membership_name)
        or ".." in membership_name
        or not membership_name.startswith(f"{group_name}/memberships/")
    ):
      raise auth.unavailable(
          "cloudidentity memberships:lookup returned invalid name for"
          f" {group_email}"
      )
    return self._has_active_role(membership_name, group_email, email, token)

  def _has_active_role(
      self, membership_name: str, group_email: str, email: str, token: str
  ) -> bool:
    url = f"{CLOUD_IDENTITY_API}/{membership_name}"
    status, data = self._fetch(url, token)
    if status == 404:
      # memberships.get returns 404 when the record holds only non-member roles
      # (BLOCKED, APPLICANT, INVITEE, REJECTED) or was just removed.
      return False
    if status != 200:
      detail = _ci_error_detail(data, email)
      raise auth.unavailable(
          f"cloudidentity memberships.get HTTP {status} for {group_email}:"
          f" {detail}"
      )
    if not isinstance(data, dict):
      raise auth.unavailable(
          f"cloudidentity memberships.get returned non-object for {group_email}"
      )
    roles = data.get("roles")
    if not isinstance(roles, list) or not all(
        isinstance(role, dict) for role in roles
    ):
      raise auth.unavailable(
          "cloudidentity memberships.get returned invalid roles for"
          f" {group_email}"
      )
    names = [auth.safe_str(role, "name").upper() for role in roles]
    return bool(names) and all(name in _ACTIVE_ROLES for name in names)
