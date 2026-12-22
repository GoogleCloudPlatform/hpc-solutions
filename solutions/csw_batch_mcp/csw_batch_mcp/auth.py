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

"""OAuth token verification, caches, and Cloud Run metadata credentials."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
import hashlib
import http.client
import json
import logging
import re
import threading
import time
from typing import Any, Protocol
import urllib.error
import urllib.parse
import urllib.request

from . import config

TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email"
METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token"
)

# Upper bound on how long an accepted token is trusted without asking
# tokeninfo again; the token's own expiry caps it further.
TOKEN_CACHE_SECONDS = 300
TOKEN_CACHE_MAX_ENTRIES = 1000
REFUSAL_CACHE_SECONDS = 60
MAX_TOKEN_LENGTH = 4096
_MAX_UPSTREAM_BYTES = 65536
_METADATA_REFRESH_MARGIN_SECONDS = 120

# RFC 6750 b64token, with a length cap; Google access tokens fit easily.
_BEARER_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Refuses HTTP redirects so credentials are never forwarded."""

  def redirect_request(
      self,
      req: urllib.request.Request,
      fp: Any,
      code: int,
      msg: str,
      headers: Any,
      newurl: str,
  ) -> None:
    del req, fp, code, msg, headers, newurl
    return None


def _build_opener() -> urllib.request.OpenerDirector:
  """Builds an opener that refuses redirects and ignores proxy env vars."""
  # Bypass environment proxy variables so caller OAuth tokens and plain-HTTP
  # Cloud Run metadata tokens are never forwarded to an HTTP_PROXY.
  return urllib.request.build_opener(
      urllib.request.ProxyHandler({}), _NoRedirectHandler()
  )


_NO_REDIRECT_OPENER = _build_opener()


def user_audit_hash(email: str) -> str:
  """Returns a 12-char pseudonymous hash for audit logs and Batch labels."""
  return hashlib.sha256(email.lower().encode("utf-8")).hexdigest()[:12]


def safe_str(info: Any, key: str) -> str:
  """Returns `info[key]` if it is a `str`, else `""`."""
  value = info.get(key) if isinstance(info, dict) else None
  return value if isinstance(value, str) else ""


def _int_or_zero(value: Any) -> int:
  if isinstance(value, bool):
    return 0
  try:
    return int(value)
  except (TypeError, ValueError, OverflowError):
    return 0


def bounded_put(
    cache: dict[Any, tuple[Any, float]],
    key: Any,
    value: tuple[Any, float],
    now: float,
) -> None:
  """Stores `value` in `cache`, evicting expired then oldest entries."""
  limit = TOKEN_CACHE_MAX_ENTRIES
  if len(cache) >= limit and key not in cache:
    expired = [k for k, entry in cache.items() if entry[1] <= now]
    for k in expired:
      del cache[k]
    while len(cache) >= limit:
      del cache[next(iter(cache))]
  cache[key] = value


def unauthenticated(
    reason: str,
    www_authenticate: str = 'Bearer error="invalid_token"',
) -> config.AuthError:
  """Creates a 401 AuthError with a generic caller-safe message."""
  return config.AuthError(
      401,
      "unauthorized: this server needs a valid Google OAuth access token in the"
      " Authorization header. If the connector is already authorized,"
      " disconnect and reconnect it.",
      reason,
      www_authenticate,
  )


def forbidden(reason: str) -> config.AuthError:
  """Creates a 403 AuthError with a generic caller-safe message."""
  return config.AuthError(
      403,
      "forbidden: your account is not allowed to use this server. Ask the"
      " server's administrator for access.",
      reason,
  )


def insufficient_scope(reason: str, scopes: Sequence[str]) -> config.AuthError:
  """Creates a 403 AuthError naming the missing OAuth scopes."""
  joined = " ".join(scopes)
  return config.AuthError(
      403,
      "forbidden: the access token lacks permissions this server needs"
      f" ({joined}). Disconnect and reconnect the connector and approve all"
      " requested access.",
      reason,
      f'Bearer error="insufficient_scope", scope="{joined}"',
  )


def unavailable(reason: str) -> config.AuthError:
  """Creates a 503 AuthError when an auth dependency cannot verify the token."""
  return config.AuthError(
      503,
      "could not verify the access token right now; try again.",
      reason,
  )


class GroupCheckerProtocol(Protocol):
  """Interface for checking Cloud Identity group membership."""

  def is_member(self, email: str, groups: Sequence[str]) -> bool:
    """Returns whether `email` belongs to any group; raises AuthError(503)."""


def open_no_redirect(req: urllib.request.Request, timeout: float) -> Any:
  """Opens `req` without following redirects or using environment proxies."""
  return _NO_REDIRECT_OPENER.open(req, timeout=timeout)


def _auth_lookup(req: urllib.request.Request, name: str) -> Any:
  try:
    with open_no_redirect(req, timeout=10) as resp:
      raw = resp.read(_MAX_UPSTREAM_BYTES + 1)
  except urllib.error.HTTPError as e:
    code = e.code
    e.close()
    if code in (400, 401):
      # Unknown, revoked, or expired token.
      raise unauthenticated(f"{name} HTTP {code}") from None
    raise unavailable(f"{name} HTTP {code}") from None
  except (
      urllib.error.URLError,
      OSError,
      http.client.HTTPException,
  ) as e:
    raise unavailable(f"{name} unreachable: {type(e).__name__}") from None
  if len(raw) > _MAX_UPSTREAM_BYTES:
    raise unavailable(f"{name} response too large")
  try:
    return json.loads(
        raw,
        parse_constant=config.reject_json_constant,
        parse_float=config.parse_finite_float,
    )
  except (ValueError, RecursionError):
    raise unavailable(f"{name} returned non-JSON") from None


def _tokeninfo(token: str) -> Any:
  """Asks Google's tokeninfo endpoint about `token` via POST form body."""
  data = urllib.parse.urlencode({"access_token": token}).encode("utf-8")
  req = urllib.request.Request(TOKENINFO_URL, data=data, method="POST")
  return _auth_lookup(req, "tokeninfo")


def _userinfo(token: str) -> Any:
  """Fetches the token owner's OpenID Connect profile (includes `hd`)."""
  req = urllib.request.Request(USERINFO_URL)
  req.add_header("Authorization", f"Bearer {token}")
  return _auth_lookup(req, "userinfo")


class TokenChecker:
  """Validates Google OAuth access tokens and caches decisions briefly.

  `tokeninfo` must recognize the token and report an allowed OAuth client
  (`azp`), a positive `expires_in`, a verified `email`, and any required
  scopes. The caller must then match `allowed_users` by exact email,
  `allowed_domains` by Workspace hosted domain (`userinfo` `hd`, matched by
  `sub` and `email`), or `allowed_groups` via `group_checker` (OR'ed).

  Accepted tokens are cached keyed by SHA-256 hash for at most `ttl` seconds
  and never past the token's own `expires_in`. Tokens refused with 403 are
  cached for `REFUSAL_CACHE_SECONDS` in a separate bounded map so refused
  callers cannot evict accepted tokens.
  """

  def __init__(
      self,
      allowed_client_ids: Iterable[str],
      allowed_users: Iterable[str] = (),
      allowed_domains: Iterable[str] = (),
      allowed_groups: Iterable[str] = (),
      group_checker: GroupCheckerProtocol | None = None,
      fetch: Callable[[str], Any] | None = None,
      fetch_userinfo: Callable[[str], Any] | None = None,
      clock: Callable[[], float] = time.monotonic,
      ttl: int = TOKEN_CACHE_SECONDS,
  ):
    """Initializes the OAuth token checker with fail-closed allowlists.

    Args:
      allowed_client_ids: Non-empty OAuth client IDs matched against `azp`.
      allowed_users: Exact caller email allowlist (case-insensitive).
      allowed_domains: Workspace hosted domains matched against `userinfo` `hd`.
      allowed_groups: Cloud Identity group emails checked via `group_checker`.
      group_checker: Optional membership checker for `allowed_groups`.
      fetch: Optional tokeninfo fetcher override for testing.
      fetch_userinfo: Optional userinfo fetcher override for testing.
      clock: Monotonic clock callable used for cache expiry calculations.
      ttl: Maximum accepted-token cache lifetime in seconds.
    """
    self._clients = frozenset(c for c in allowed_client_ids if c)
    self._users = frozenset(u.lower() for u in allowed_users if u)
    self._domains = frozenset(d.lower() for d in allowed_domains if d)
    self._groups = tuple(dict.fromkeys(g.lower() for g in allowed_groups if g))
    for group in self._groups:
      if not config.is_valid_group_email(group):
        raise ValueError(f"invalid allowed group email: {group!r}")
    if not self._clients:
      raise ValueError("TokenChecker needs at least one allowed client ID")
    if not self._users and not self._domains and not self._groups:
      raise ValueError("TokenChecker needs an allowed user, domain or group")
    # The domain check matches userinfo to tokeninfo by sub, which tokeninfo
    # reports only for tokens with the openid scope.
    self._scopes: tuple[str, ...] = (
        ("openid", EMAIL_SCOPE) if self._domains else ()
    )
    self._fetch = fetch or _tokeninfo
    self._fetch_userinfo = fetch_userinfo or _userinfo
    self._group_checker = group_checker
    self._clock = clock
    self._ttl = ttl
    self._cache: dict[str, tuple[str, float]] = {}
    # Recent 403 refusals, separate from _cache so refused callers cannot evict
    # accepted tokens.
    self._refused: dict[str, tuple[tuple[int, str, str, str | None], float]] = (
        {}
    )
    self._lock = threading.Lock()

  def check(self, token: str) -> str:
    """Returns the caller's verified email, or raises `config.AuthError`."""
    if not token:
      raise unauthenticated("no bearer token", "Bearer")
    if len(token) > MAX_TOKEN_LENGTH or not _BEARER_RE.fullmatch(token):
      raise unauthenticated("malformed bearer token")
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = self._clock()
    with self._lock:
      hit = self._cache.get(key)
      if hit and hit[1] > now:
        return hit[0]
      self._cache.pop(key, None)
      refused = self._refused.get(key)
      if refused and refused[1] > now:
        # Build a fresh exception so cached entries never retain tracebacks
        # whose frames hold the raw token.
        raise config.AuthError(*refused[0])
      self._refused.pop(key, None)
    info: Any = {}
    try:
      info = self._fetch(token)
      if not isinstance(info, dict):
        raise unavailable("tokeninfo returned a non-object")
      email = self._verify(token, info)
    except config.AuthError as e:
      raw_email = safe_str(info, "email")
      logging.debug(
          "token check denied: user_hash=%s azp=%s reason=%s",
          user_audit_hash(raw_email) if raw_email else "-",
          safe_str(info, "azp") or "-",
          e.reason,
      )
      if e.status == 403:
        with self._lock:
          fields = (e.status, str(e), e.reason, e.www_authenticate)
          bounded_put(
              self._refused, key, (fields, now + REFUSAL_CACHE_SECONDS), now
          )
      raise
    logging.info(
        "auth ok: user_hash=%s azp=%s",
        user_audit_hash(email),
        safe_str(info, "azp") or "-",
    )
    expires = now + min(self._ttl, _int_or_zero(info.get("expires_in")))
    with self._lock:
      bounded_put(self._cache, key, (email, expires), now)
    return email

  def _verify(self, token: str, info: dict[str, Any]) -> str:
    if safe_str(info, "azp") not in self._clients:
      raise unauthenticated("azp not in ALLOWED_CLIENT_IDS")
    if _int_or_zero(info.get("expires_in")) <= 0:
      raise unauthenticated("token expired")
    email = safe_str(info, "email").lower()
    if not email:
      raise insufficient_scope("no email in tokeninfo", (EMAIL_SCOPE,))
    if safe_str(info, "email_verified").lower() != "true":
      raise forbidden("email not verified")
    if email in self._users:
      return email
    hosted_domain = ""
    domain_err: config.AuthError | None = None
    if self._domains:
      granted = safe_str(info, "scope").split()
      missing = [scope for scope in self._scopes if scope not in granted]
      if missing:
        scope_err = insufficient_scope(
            f"missing scopes {missing}", self._scopes
        )
        if self._groups:
          domain_err = scope_err
        else:
          raise scope_err
      else:
        try:
          hosted_domain = self._hosted_domain(token, info, email)
        except config.AuthError as e:
          if self._groups and e.status == 503:
            logging.debug(
                "userinfo unavailable while checking ALLOWED_DOMAINS (falling"
                " back to ALLOWED_GROUPS): reason=%s",
                e.reason,
            )
            domain_err = e
          else:
            raise
        else:
          if hosted_domain in self._domains:
            return email
    if self._groups:
      if self._group_checker is None:
        raise unavailable("group checker not configured")
      if self._group_checker.is_member(email, self._groups):
        return email
    if domain_err is not None:
      raise domain_err
    failed = ["email not in ALLOWED_USERS"]
    if self._domains:
      failed.append(f"hd {hosted_domain!r} not in ALLOWED_DOMAINS")
    if self._groups:
      failed.append("not in ALLOWED_GROUPS")
    raise forbidden(", ".join(failed))

  def _hosted_domain(self, token: str, info: dict[str, Any], email: str) -> str:
    """Returns the caller's Workspace domain from userinfo, or `""`."""
    sub = safe_str(info, "sub")
    if not sub:
      raise insufficient_scope("no sub in tokeninfo", self._scopes)
    profile = self._fetch_userinfo(token)
    if not isinstance(profile, dict):
      raise unavailable("userinfo returned a non-object")
    if safe_str(profile, "sub") != sub:
      raise forbidden("userinfo sub does not match tokeninfo")
    if safe_str(profile, "email").lower() != email:
      raise forbidden("userinfo email does not match tokeninfo")
    return safe_str(profile, "hd").lower()


class MetadataToken:
  """Caches an access token for the service's own Cloud Run runtime identity."""

  URL = METADATA_TOKEN_URL

  def __init__(self, clock: Callable[[], float] = time.monotonic):
    """Initializes the metadata token provider."""
    self._token = ""
    self._expires = 0.0
    self._clock = clock
    self._lock = threading.Lock()

  def __call__(self) -> str:
    """Returns a cached or freshly fetched metadata server access token."""
    with self._lock:
      now = self._clock()
      if self._token and now < self._expires - _METADATA_REFRESH_MARGIN_SECONDS:
        return self._token
      req = urllib.request.Request(
          self.URL, headers={"Metadata-Flavor": "Google"}
      )
      try:
        with open_no_redirect(req, timeout=10) as resp:
          raw = resp.read(_MAX_UPSTREAM_BYTES + 1)
        if len(raw) > _MAX_UPSTREAM_BYTES:
          raise ValueError("metadata response too large")
        info = json.loads(
            raw,
            parse_constant=config.reject_json_constant,
            parse_float=config.parse_finite_float,
        )
        if not isinstance(info, dict):
          raise ValueError("metadata response is not an object")
        token = info["access_token"]
        expires_in = int(info["expires_in"])
        if (
            not isinstance(token, str)
            or not token
            or isinstance(info["expires_in"], bool)
            or expires_in <= 0
        ):
          raise ValueError("invalid metadata token payload")
      except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        raise config.ToolError(
            f"could not get the service's credentials: HTTP {code}"
        ) from None
      except (
          urllib.error.URLError,
          OSError,
          ValueError,
          KeyError,
          TypeError,
          OverflowError,
          RecursionError,
          http.client.HTTPException,
      ) as e:
        raise config.ToolError(
            f"could not get the service's credentials: {type(e).__name__}"
        ) from None
      self._token = token
      self._expires = self._clock() + expires_in
      return self._token
