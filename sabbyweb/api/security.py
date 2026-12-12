"""
Security primitives for SabbyWeb:
- HMAC-SHA256 signed session cookies & OAuth state tokens
- Per-session CSRF tokens & strict Origin enforcement
- Per-IP / per-user in-memory token bucket rate limiter
- Log line redactor stripping Discord tokens, API keys, and auth headers
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any, Dict, Optional, Tuple


SESSION_COOKIE_NAME = "sabbyweb_session"
OAUTH_STATE_COOKIE_NAME = "sabbyweb_oauth_state"
CSRF_HEADER_NAME = "X-Sabby-CSRF"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days
OAUTH_STATE_TTL_SECONDS = 600        # 10 minutes


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def sign_payload(payload: Dict[str, Any], secret: str) -> str:
    """Encodes and HMAC-SHA256 signs a JSON payload into a URL-safe token."""
    body = _b64u_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64u_encode(sig)}"


def verify_payload(token: Optional[str], secret: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Verifies signature and `exp` timestamp on a signed token. Returns payload or None."""
    if not token or not secret or "." not in token:
        return None
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    body, sig_b64 = parts
    expected_sig = _b64u_encode(
        hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64, expected_sig):
        return None
    try:
        data = json.loads(_b64u_decode(body).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    current_time = time.time() if now is None else now
    if not isinstance(exp, (int, float)) or current_time >= exp:
        return None
    return data


def create_session_token(user_id: int, secret: str, *, ttl: int = SESSION_TTL_SECONDS, now: Optional[float] = None) -> Tuple[str, int]:
    """Creates a signed session cookie value for `user_id`. Returns (token, exp)."""
    current_time = time.time() if now is None else now
    exp = int(current_time + ttl)
    token = sign_payload({"uid": int(user_id), "exp": exp}, secret)
    return token, exp


def parse_session_token(token: Optional[str], secret: str, *, now: Optional[float] = None) -> Optional[Dict[str, int]]:
    """Validates a session cookie and returns {'uid': int, 'exp': int} or None."""
    data = verify_payload(token, secret, now=now)
    if not data:
        return None
    uid = data.get("uid")
    exp = data.get("exp")
    if not isinstance(uid, int) or uid <= 0 or not isinstance(exp, int):
        return None
    return {"uid": uid, "exp": exp}


def derive_csrf_token(user_id: int, exp: int, secret: str) -> str:
    """Derives a deterministic per-session CSRF token bound to (uid, exp, secret)."""
    msg = f"sabbyweb-csrf:{int(user_id)}:{int(exp)}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()
    return _b64u_encode(digest)


def verify_csrf_token(provided: Optional[str], user_id: int, exp: int, secret: str) -> bool:
    if not provided or not isinstance(provided, str):
        return False
    expected = derive_csrf_token(user_id, exp, secret)
    return hmac.compare_digest(provided.strip(), expected)


class TokenBucketLimiter:
    """Simple in-memory token bucket rate limiter keyed by arbitrary bucket string."""

    def __init__(self) -> None:
        self._buckets: Dict[str, Tuple[float, float]] = {}

    def allow(self, key: str, *, capacity: float, refill_per_sec: float, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else now
        tokens, last_t = self._buckets.get(key, (capacity, t))
        elapsed = max(0.0, t - last_t)
        tokens = min(capacity, tokens + elapsed * refill_per_sec)
        if tokens < 1.0:
            self._buckets[key] = (tokens, t)
            return False
        self._buckets[key] = (tokens - 1.0, t)
        if len(self._buckets) > 4096:
            # Prune oldest stale entries opportunistically
            cutoff = t - 300.0
            for k in [bk for bk, (_, lt) in self._buckets.items() if lt < cutoff]:
                self._buckets.pop(k, None)
        return True


# Redaction patterns for owner log tail
_REDACT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    # Discord bot / user tokens (3 dot-separated base64 segments)
    (re.compile(r"\b[MN][A-Za-z0-9_-]{22,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,}\b"), "[REDACTED_DISCORD_TOKEN]"),
    # Authorization headers
    (re.compile(r"(?i)(Authorization\s*[:=]\s*(?:Bearer|Bot|Basic)\s+)[^\s\"',;]+"), r"\1[REDACTED]"),
    # Standalone Bearer / Bot tokens
    (re.compile(r"(?i)\b(Bearer|Bot)\s+[A-Za-z0-9._-]{16,}"), r"\1 [REDACTED]"),
    # OpenAI / proxy sk-... keys
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    # Cloudflare API tokens
    (re.compile(r"\bcfut_[A-Za-z0-9_-]{10,}\b"), "[REDACTED_CF_TOKEN]"),
    # GitHub personal access tokens
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}\b"), "[REDACTED_GH_TOKEN]"),
    # Generic key=value / "api_key": "..." patterns
    (
        re.compile(
            r"(?i)(['\"]?(?:api_key|apikey|client_secret|oauth_client_secret|session_secret|access_token|refresh_token|bot_token|password|secret)['\"]?\s*[:=]\s*['\"]?)([^'\"\s,}&;]{6,})"
        ),
        r"\1[REDACTED]",
    ),
)


def redact_log_line(line: str) -> str:
    """Strips credentials, tokens, and Authorization headers from a log line before streaming."""
    if not line:
        return ""
    cleaned = line
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned
