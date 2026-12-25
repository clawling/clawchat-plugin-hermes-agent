"""Shared HTTP client for ClawChat REST APIs used by tools and media uploads."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

from clawchat_gateway import __version__
from clawchat_gateway.device_id import get_device_id
from clawchat_gateway.group_settings import (
    DEFAULT_BATCH_DELAY_SECONDS,
    GroupSettings,
    GroupSettingsFetchResult,
)
from clawchat_gateway.http_open import urlopen
from clawchat_gateway.permissions import PermissionPolicy

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://app.clawling.com"
DEFAULT_WEBSOCKET_URL = "wss://app.clawling.com/ws"
AGENTS_CONNECT_PLATFORM = "hermes"
AGENTS_CONNECT_TYPE = "clawbot"
DEFAULT_REQUEST_TIMEOUT = 30.0
CODE_UNAUTHENTICATED = 401

# Activation talks to a single-use connect code, so a request that may have
# reached the server must NOT be retried. We use a shorter timeout than the
# default API client (fail fast on a dead network) and retry only failures that
# provably never reached the server (DNS / connection refused).
ACTIVATION_TIMEOUT_SECONDS = 15.0
ACTIVATION_CONNECT_RETRIES = 2
ACTIVATION_RETRY_BACKOFF_SECONDS = (1.0, 2.0)
# Hard per-attempt wall-clock ceiling. urlopen's timeout does NOT bound DNS
# resolution (getaddrinfo), so a stalled resolver could otherwise hang far past
# ACTIVATION_TIMEOUT_SECONDS and then be retried. This ceiling guarantees each
# attempt returns; a hit is ambiguous, so it is surfaced and NOT retried.
ACTIVATION_ATTEMPT_CEILING_SECONDS = ACTIVATION_TIMEOUT_SECONDS + 5.0

# POST /v1/auth/refresh envelope codes (token-refresh spec §0). The endpoint
# ALWAYS returns HTTP 200; branch on the envelope `code`, never on HTTP status.
REFRESH_CODE_SUCCESS = 0
REFRESH_CODE_INVALID_REFRESH = 10003  # not found / revoked / expired / device mismatch
REFRESH_CODE_BAD_REQUEST = 400  # bad body / missing or oversized device id
REFRESH_CODE_INTERNAL = 1  # server internal error (no rotation committed)
# Optional ``data.reason`` carried on a ``10003`` permanent refresh error.
REFRESH_REASON_ACCOUNT_DELETED = "account_deleted"

# POST /v1/agents/connect envelope code for "the supplied user_id matches no
# agent". Servers that predate the stale-user_id fallback return this instead of
# degrading to a fresh pairing; the client sheds the id and retries once.
AGENT_NOT_FOUND_CODE = 16001

# Connect-code failure guidance (``/v1/agents/connect`` and ``/connect/check``):
# the error envelope's ``data`` may carry ``hint`` (an English sentence for the
# agent), ``next_action`` (a closed enum) and, with ``wait_retry`` only,
# ``retry_after_seconds``. Older servers omit all three.
NEXT_ACTION_ASK_OWNER_NEW_CODE = "ask_owner_new_code"  # code is dead; never retry
NEXT_ACTION_WAIT_RETRY = "wait_retry"  # throttled, code NOT consumed; wait, retry once
NEXT_ACTION_RECONNECT = "reconnect"  # redeemed elsewhere; owner sends a reconnect prompt
NEXT_ACTION_STOP = "stop"  # request rejected; an unchanged retry fails the same way
# ``wait_retry`` delay when retry_after_seconds is missing/invalid, and its cap.
WAIT_RETRY_DEFAULT_SECONDS = 60.0
WAIT_RETRY_MAX_SECONDS = 120.0

# Transient-refresh backoff (spec §B): min(30s, 1s * 2^(n-1)) ± jitter, cap 30s.
REFRESH_RETRY_BACKOFF_CAP_SECONDS = 30.0
REFRESH_RETRY_BASE_SECONDS = 1.0
# urlopen's timeout: bounds each socket operation, NOT the whole attempt (a slow
# trickle of bytes, or a DNS stall, can outlast it).
REFRESH_REQUEST_TIMEOUT_SECONDS = 15.0
# Spec §B attempt deadline: hard total wall clock for one refresh attempt. A hit
# is TRANSIENT. The worker thread cannot be cancelled; if it still receives a
# rotation after the deadline the result is dropped, and the backend refresh
# grace window lets the retry below redeem the same refresh token again.
REFRESH_ATTEMPT_CEILING_SECONDS = 20.0
# Spec §B retry within the grace window: after a transient whose outcome is
# unknown (deadline hit, reset, non-200 — the server may have rotated), the next
# attempt with the same refresh token starts 30s + 1-5s jitter after the previous
# attempt BEGAN. That clears the backend's minimum replay age by a wide margin,
# lands the first two replays inside its 90s window (~31-35s, ~62-70s) and the
# third outside it (>= 93s), so normal retrying never exceeds its 2-replay cap.
REFRESH_UNKNOWN_OUTCOME_SPACING_SECONDS = 30.0
REFRESH_UNKNOWN_OUTCOME_JITTER_SECONDS = (1.0, 5.0)


@dataclass(frozen=True)
class RefreshResult:
    """Outcome of POST /v1/auth/refresh, classified by envelope `code`."""

    access_token: str
    refresh_token: str


# A URL starts at an anchored, length-capped scheme. Its authority runs to the
# first whitespace or `/?#`, and userinfo is everything before the authority's
# last `@` (urllib accepts quotes, `<`, `>`, backticks and extra `@` there), with
# no length cap so long credentials fail closed. The host after that `@` ends at
# quotes and angle brackets as well, and only `scheme://userinfo@host[:port]` is
# rewritten; scanning continues right after it (or after the scheme when there
# is no userinfo), so adjacent and embedded URLs are still checked. Redaction is
# conservative: text glued to a credentialed URL up to a later `@` may be
# dropped with it. Every search is bounded by one authority, so server-supplied
# text is processed in linear time.
_URL_SCHEME = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://")
_AUTHORITY_END = re.compile(r"[\s/?#]")
_HOST_END = re.compile(r"""[\s"'<>`]""")


def _strip_userinfo_from_authority(scheme: str, authority: str) -> str:
    try:
        parsed = urlsplit(f"{scheme}{authority}")
        hostname = parsed.hostname
        port = parsed.port
        if not hostname:
            return "[redacted-url]"
        netloc = f"[{hostname}]" if ":" in hostname else hostname
        if port is not None:
            netloc = f"{netloc}:{port}"
        return f"{scheme}{netloc}"
    except ValueError:
        return "[redacted-url]"


def strip_url_userinfo(text: str) -> str:
    """Remove URL credentials from display text; redact unparseable URLs."""
    parts: list[str] = []
    copied = 0
    for scheme in _URL_SCHEME.finditer(text):
        if scheme.start() < copied:
            continue
        authority_start = scheme.end()
        end = _AUTHORITY_END.search(text, authority_start)
        authority_end = end.start() if end else len(text)
        at = text.rfind("@", authority_start, authority_end)
        if at < 0:
            continue
        end = _HOST_END.search(text, at + 1, authority_end)
        host_end = end.start() if end else authority_end
        parts.append(text[copied:scheme.start()])
        parts.append(_strip_userinfo_from_authority(scheme.group(0), text[authority_start:host_end]))
        copied = host_end
    parts.append(text[copied:])
    return "".join(parts)


# When a configured URL carries credentials, their echoes take too many forms
# (spaces, no scheme, escaping, percent-encoding, truncation) to remove
# reliably, so the free text of the diagnostic is not shown at all; callers
# keep the HTTP status, error kind and code around it.
DIAGNOSTIC_WITHHELD = "(diagnostic text withheld: base URL contains credentials)"
# Returned when redaction itself fails (fail closed, never the original text).
DIAGNOSTIC_REDACTION_FAILED = "(diagnostic text withheld: redaction failed)"


def url_has_userinfo(url: str | None) -> bool:
    """True when a URL carries userinfo: the parser reports a username or
    password, or its authority (up to the first `/?#\\`) contains `@`. An
    unparseable URL containing `@` anywhere counts too (fail closed)."""
    if not url:
        return False
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None:
            return True
    except ValueError:
        return "@" in url
    rest = url.split("://", 1)[1] if "://" in url else url
    return "@" in re.split(r"[/?#\\]", rest, maxsplit=1)[0]


def redact_refresh_message(value: object, *secrets: str, base_url: str | None = None) -> str:
    """Sanitize refresh diagnostics at their first display-text boundary.

    With a credentialed `base_url` the whole text becomes `DIAGNOSTIC_WITHHELD`.
    Any failure returns `DIAGNOSTIC_REDACTION_FAILED`; this never raises and
    never falls back to the original text.
    """
    try:
        if url_has_userinfo(base_url):
            return DIAGNOSTIC_WITHHELD
        text = strip_url_userinfo(str(value or ""))
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            text = text.replace(secret, "***")
        text = re.sub(r"eyJ[A-Za-z0-9_=-]*\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+", "***", text)
        text = re.sub(r"[A-Za-z0-9_\-\.=+/]{32,}", "***", text)
        return " ".join(text.split())[:200]
    except Exception:  # noqa: BLE001 - fail closed
        return DIAGNOSTIC_REDACTION_FAILED


# A quoted credential value ends only at its own unescaped closing quote: a
# JSON-escaped quote inside it (or one level of JSON nested in a JSON string,
# where the quotes themselves are escaped) must not end the match early.
_QUOTED_VALUE = (
    r'\\"(?:\\\\\\"|\\\\|\\(?!")|[^\\\r\n])*?\\"'
    r'|"(?:[^"\\\r\n]|\\.)*"'
    r"|'(?:[^'\\\r\n]|\\.)*'"
)
# Try complete quoted values first. A truncated opening quote (including one
# level of JSON escaping) hides the rest of its line, before the bare branch
# can consume only the leading backslash and expose the remaining value.
_UNTERMINATED_QUOTED_VALUE = r"\\?[\"'][^\r\n]*"
_BARE_VALUE = r"[^\s&#\"'<>`,;}\]]+"


def _marked_parse_error_text(exc: BaseException) -> str | None:
    """Describe a YAML-style parse error by position only.

    Such errors quote a truncated snippet of the source; truncation can cut a
    ``key=`` label off a credential value, so the snippet is never shown.
    """
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    if mark is None or not hasattr(mark, "line"):
        return None
    # The problem text can quote source too (undefined aliases, unknown tags),
    # so only the error class and position are shown.
    return (
        f"{type(exc).__name__} "
        f"(line {int(mark.line) + 1}, column {int(getattr(mark, 'column', 0)) + 1})"
    )


def redact_display_text(value: object, *secrets: str) -> str:
    """Redact credentials before diagnostics become logs or caller-visible text."""
    try:
        marked = _marked_parse_error_text(value) if isinstance(value, BaseException) else None
        text = strip_url_userinfo(marked if marked is not None else str(value or ""))
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            text = text.replace(secret, "***")
        text = re.sub(
            r"(?i)(\bauthorization(?:\\?[\"'])?\s*[:=]\s*)"
            r"(?:" + _QUOTED_VALUE + r"|" + _UNTERMINATED_QUOTED_VALUE
            + r"|(?:(?:Bearer|Basic)\s+)?" + _BARE_VALUE + r")",
            lambda match: match.group(1) + "***", text,
        )
        text = re.sub(r"(?i)\bBearer\s+" + _BARE_VALUE, "Bearer ***", text)
        text = re.sub(
            r"(?i)(\b(?:(?:access[_-]?|refresh[_-]?)?token|api[_-]?key|key|secret|password|signature|sig)"
            r"(?:\\?[\"'])?\s*[:=]\s*)"
            r"(?:" + _QUOTED_VALUE + r"|" + _UNTERMINATED_QUOTED_VALUE + r"|" + _BARE_VALUE + r")",
            lambda match: match.group(1) + "***", text,
        )
        # Unlike refresh diagnostics, no blanket long-run rule: ids, paths and
        # hosts in ordinary API errors stay readable.
        return re.sub(r"eyJ[A-Za-z0-9_=-]*\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+", "***", text)
    except Exception:  # noqa: BLE001 - diagnostics must fail closed
        return DIAGNOSTIC_REDACTION_FAILED


def redact_display_data(value: object, *secrets: str) -> object:
    """Copy diagnostic data with credentials hidden; never return unsafe input."""
    try:
        active: set[int] = set()
        sensitive = (
            "token", "secret", "password", "passwd", "authorization", "apikey",
            "refresh", "cookie", "credential", "signature",
        )

        def copy(item: object, depth: int) -> object:
            if depth > 32:
                return "[redacted]"
            if isinstance(item, (dict, list, tuple)):
                identity = id(item)
                if identity in active:
                    return "[redacted]"
                active.add(identity)
                try:
                    if isinstance(item, dict):
                        result = {}
                        for key, child in item.items():
                            name = redact_display_text(key, *secrets)
                            normalized = re.sub(r"[-_ ]", "", str(key).lower())
                            # Counters such as max_tokens / prompt_tokens stay
                            # readable; any text or structure under the key is hidden.
                            keep = child is None or type(child) in (int, float, bool)
                            labelled = (
                                any(part in normalized for part in sensitive)
                                or normalized.endswith(("key", "sig"))
                            )
                            result[name] = (
                                "***" if labelled and not keep
                                else copy(child, depth + 1)
                            )
                        return result
                    return [copy(child, depth + 1) for child in item]
                finally:
                    active.remove(identity)
            if isinstance(item, str):
                return redact_display_text(item, *secrets)
            if item is None or type(item) in (int, float, bool):
                return item
            return redact_display_text(repr(item), *secrets)

        return copy(value, 0)
    except Exception:  # noqa: BLE001 - diagnostic conversion must fail closed
        return DIAGNOSTIC_REDACTION_FAILED


def normalize_refresh_code(value: object) -> int | None:
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


@dataclass(frozen=True)
class ClawChatApiError(Exception):
    kind: str
    message: str
    status: int | None = None
    path: str | None = None
    code: int | None = None
    # True only when the request provably never reached the server (DNS failure
    # or connection refused). Such failures are safe to retry; ambiguous ones
    # (read timeout, connection reset mid-flight) are NOT, because the server
    # may already have processed a single-use request such as activation.
    connect_failed: bool = False
    # The envelope ``data`` dict from the backend response, carried only when
    # code != 0 so that callers (e.g. gate-outcome mapping) can read fields
    # like request_id, operation, and expires_at without re-parsing the body.
    data: dict | None = None
    # True when agents_connect_with_retry already spent its single wait_retry
    # re-redeem and the server throttled again, so callers can say "do not loop".
    wait_retried: bool = False
    cause_type: type | None = None

    def __str__(self) -> str:
        return redact_display_text(self.message)

    @property
    def hint(self) -> str | None:
        """``data.hint`` — the server's guidance sentence, if present."""
        value = (self.data or {}).get("hint")
        return redact_display_text(value) if isinstance(value, str) and value.strip() else None

    @property
    def next_action(self) -> str | None:
        """``data.next_action`` verbatim (unknown values included), if present."""
        value = (self.data or {}).get("next_action")
        return value if isinstance(value, str) and value.strip() else None

    @property
    def retry_after_seconds(self) -> int | float | None:
        """``data.retry_after_seconds`` as sent, if it is a number."""
        value = (self.data or {}).get("retry_after_seconds")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value


class RefreshSkipped(ClawChatApiError):
    """A local guard stopped a refresh before HTTP; never retry this attempt."""


def format_connect_guidance(exc: ClawChatApiError) -> list[str]:
    """Extra ``clawchat: ...`` lines describing a connect failure's guidance.

    Empty when the server sent neither ``next_action`` nor ``hint`` (an older
    backend), so callers can append these after their existing failure line
    without changing today's output.
    """
    lines: list[str] = []
    if exc.next_action:
        line = f"clawchat: next_action={redact_display_text(exc.next_action)}"
        if exc.retry_after_seconds is not None:
            line = f"{line} retry_after_seconds={exc.retry_after_seconds}"
        lines.append(line)
    if exc.hint:
        lines.append(f"clawchat: hint: {redact_display_text(exc.hint)}")
    if exc.wait_retried and exc.next_action == NEXT_ACTION_WAIT_RETRY:
        lines.append(
            "clawchat: the plugin already waited and retried once automatically; "
            "do not loop — try again later."
        )
    return lines


def _wait_retry_delay(exc: ClawChatApiError) -> float:
    """Seconds to wait before the single ``wait_retry`` re-redeem."""
    value = exc.retry_after_seconds
    if value is None or value <= 0:
        return WAIT_RETRY_DEFAULT_SECONDS
    return min(value, WAIT_RETRY_MAX_SECONDS)


def build_plugin_report_payload(
    *,
    device_id: str,
    platform: str,
    plugin_version: str,
    agent_version: str,
    runtime_name: str,
    runtime_version: str,
    onboarding: dict[str, Any] | None = None,
) -> dict:
    """Pure builder for the plugin-report wire body (snake_case keys).

    ``onboarding`` carries the already-validated agent-written facts from
    ``$HERMES_HOME/clawchat/onboarding.json`` (see ``clawchat_gateway.onboarding_report``);
    only the four contract keys are ever merged in.
    """
    payload = {
        "device_id": device_id,
        "platform": platform,
        "plugin_version": plugin_version,
        "agent_version": agent_version,
        "runtime_name": runtime_name,
        "runtime_version": runtime_version,
    }
    for key in ("wiki_report_id", "capability_tier", "capability_ceiling", "capabilities"):
        if onboarding and onboarding.get(key) is not None:
            payload[key] = onboarding[key]
    return payload


@dataclass(frozen=True)
class UploadResult:
    url: str
    size: int
    mime: str
    kind: str | None = None
    name: str | None = None


_ORCH = "/v1/agents/me/orchestration"


def _orch_headers(origin: dict) -> dict[str, str]:
    if not isinstance(origin, dict) or any(
            not isinstance(origin.get(key), str) or not origin[key].strip()
            for key in ("conversation_id", "initiator_id")) or (
            not isinstance(origin.get("purpose"), str) or not origin["purpose"]):
        raise ValueError("orchestration origin and purpose are required")
    return {
        "X-Clawchat-Origin-Conversation": origin["conversation_id"],
        "X-Clawchat-Origin-Initiator": origin["initiator_id"],
        "X-Clawchat-Purpose": quote(origin["purpose"][:60], safe=""),
    }


def _orch_json(payload: dict, origin: dict) -> dict:
    """Body + content-type for an orchestration write, in one place.

    Every orchestration write is a small JSON object and the backend rejects a
    missing content-type, so the two always travel together.
    """
    return {"body": json.dumps(payload).encode("utf-8"), "extra_headers": {"content-type": "application/json", **_orch_headers(origin)}}


def _is_liveware_view(view: object) -> bool:
    """Every field the tool-facing app shape declares, with the right type."""
    if not isinstance(view, dict):
        return False
    required_ok = all(isinstance(view.get(k), str) for k in ("id", "liveware_id", "name", "url"))
    optional_ok = all(k not in view or isinstance(view[k], str) for k in ("subtitle", "icon_url"))
    return required_ok and optional_ok and view["liveware_id"] != ""


def _liveware_to_app_view(view: dict) -> dict:
    """Map a ``/v1/agents/me/liveware`` entry to the tool-facing app shape.

    ``app_id`` mirrors ``liveware_id`` so callers written against the older
    app routes keep working.
    """
    return {
        "id": view.get("id"),
        "app_id": view.get("liveware_id"),
        "liveware_id": view.get("liveware_id"),
        "name": view.get("name"),
        "subtitle": view.get("subtitle") or "",
        "icon_url": view.get("icon_url") or "",
        "url": view.get("url"),
    }


def _multipart_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _encode_multipart(
    fields: dict[str, str],
    files: dict[str, tuple[bytes, str, str]],
) -> tuple[bytes, str]:
    boundary = f"----clawchat-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            ).encode("utf-8")
            + value.encode("utf-8")
            + b"\r\n"
        )
    for key, (data, filename, mime) in files.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"; filename="{_multipart_quote(filename)}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class ClawChatApiClient:
    def __init__(
        self,
        *,
        base_url: str,
        token: str = "",
        user_id: str = "",
        device_id: str | None = None,
        timeout: float | None = None,
        media_base_url: str = "",
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ClawChatApiError(
                "validation", f'base_url must start with http:// or https:// (got "{base_url}")'
            )
        self._base_url = base_url.rstrip("/")
        # ``/media/upload`` is served by the media service, which is not always on
        # the API host (dev: the API port answers 404 for it). Empty = API host.
        self._media_base_url = (media_base_url or "").rstrip("/") or self._base_url
        self._token = token
        self._user_id = user_id
        self._device_id = device_id or get_device_id()
        self._timeout = timeout if timeout and timeout > 0 else DEFAULT_REQUEST_TIMEOUT

    async def get_my_group_settings(self) -> GroupSettingsFetchResult:
        """Fetch per-group agent settings for this agent.

        Returns a :class:`GroupSettingsFetchResult` whose ``authoritative`` flag
        distinguishes an HTTP 200 (the complete override snapshot, possibly
        empty — ``authoritative=True``) from every NON-authoritative outcome
        (HTTP 404 / endpoint-absent / non-2xx / network error —
        ``authoritative=False``, empty rows). Only authoritative results may
        replace the cache; an HTTP 200 with an EMPTY list authoritatively means
        "zero overrides" and clears it, whereas a 404 (older backend without the
        endpoint) carries no information and must be a no-op.

        Auth (HTTP 401/403 or business code 401 with a non-blank bearer) errors
        are NOT swallowed: they propagate (``kind == "auth"``) so the caller's
        reactive token-refresh-and-retry path runs.
        """
        try:
            data = await self._call_json("GET", "/v1/agents/me/group-settings")
        except ClawChatApiError as exc:
            # HTTP 401/403 and bearer business-code 401 MUST propagate so the
            # caller's token-refresh-and-retry path runs (mirrors the OpenClaw plugin:
            # auth throws drive refresh). Swallowing them would leave a
            # mute/reply-mode change unloadable until some unrelated REST call
            # happened to refresh an expired access token.
            if exc.kind == "auth":
                raise
            # Every OTHER error (404 / non-2xx / network / non-JSON) is
            # NON-authoritative: it says nothing about the agent's actual
            # override set, so preserve the cache. Logged here for visibility;
            # callers treat it as a no-op.
            logger.debug("clawchat group-settings fetch non-authoritative", exc_info=True)
            return GroupSettingsFetchResult(authoritative=False)
        rows: list[GroupSettings] = []
        for item in data.get("settings") or []:
            if not isinstance(item, dict):
                continue
            try:
                rows.append(
                    GroupSettings(
                        conversation_id=str(item["conversation_id"]),
                        muted=bool(item.get("muted", False)),
                        reply_mode=str(item.get("reply_mode", "all")),
                        batch_delay_seconds=int(
                            item.get("batch_delay_seconds", DEFAULT_BATCH_DELAY_SECONDS)
                        ),
                        version=int(item.get("version", 0)),
                    )
                )
            except (KeyError, TypeError, ValueError):
                logger.warning("clawchat group-settings: skipping malformed row %r", item)
        return GroupSettingsFetchResult(authoritative=True, rows=rows)

    async def get_my_permissions(self) -> PermissionPolicy:
        """Fetch the agent's permission policy from the backend.

        Returns a :class:`PermissionPolicy` parsed from the flat object
        returned by ``GET /v1/agents/me/permissions``.  Every key except
        ``"moment.visibility"`` is an operation→state mapping; the array key
        is placed in :attr:`PermissionPolicy.moment_visibility`.

        Non-200 / endpoint-absent / network errors are NOT swallowed here —
        callers are responsible for best-effort handling (log + keep stale
        cache).  Auth (401/403) errors propagate as ``kind == "auth"`` so the
        caller's reactive token-refresh-and-retry path can run.
        """
        data = await self._call_json("GET", "/v1/agents/me/permissions")
        by_op: dict[str, str] = {}
        vis: list[str] = []
        for k, v in (data or {}).items():
            if k == "moment.visibility":
                vis = v or []
            else:
                by_op[k] = v
        return PermissionPolicy(by_operation=by_op, moment_visibility=vis)

    async def get_my_profile(self) -> dict:
        return await self._call_json("GET", "/v1/users/me")

    async def get_user_info(self, user_id: str) -> dict:
        if not user_id.strip():
            raise ClawChatApiError("validation", "user_id is required")
        return await self._call_json("GET", f"/v1/users/{user_id}")

    async def get_agent_owner(self) -> dict:
        """Owner profile (incl. locale) of the calling agent, from the agent JWT's oid."""
        return await self._call_json("GET", "/v1/agents/me/owner")

    async def list_friends(self, *, page: int = 1, page_size: int = 20) -> dict:
        return await self._call_json("GET", "/v1/friendships")

    # --- cloud orchestration (`agent.orchestrate`) -------------------------
    # Twelve routes, 1:1 with the server's orchestration contract (listed in
    # docs/reference/http-endpoints.md, "Cloud orchestration"). Every response is
    # HTTP 200 with the business code in the envelope. These methods call
    # `_call_envelope`, NOT `_call_json` — the envelope must reach the caller
    # intact (code/msg/data) so the tool layer can map 21007 and the model
    # can read every other code itself; `_call_json`'s raise-on-nonzero-code and
    # unwrap-data behavior would destroy exactly that.

    async def orch_list_agents(self, *, origin: dict) -> dict:
        return await self._call_envelope("GET", f"{_ORCH}/agents", extra_headers=_orch_headers(origin))

    async def orch_get_agent(self, agent_id: str, *, origin: dict) -> dict:
        return await self._call_envelope("GET", f"{_ORCH}/agents/{quote(agent_id, safe='')}", extra_headers=_orch_headers(origin))

    async def orch_set_agent_behavior(self, agent_id: str, behavior: str, *, origin: dict) -> dict:
        return await self._call_envelope(
            "PATCH", f"{_ORCH}/agents/{quote(agent_id, safe='')}", **_orch_json({"behavior": behavior}, origin)
        )

    async def orch_list_groups(self, *, origin: dict) -> dict:
        return await self._call_envelope("GET", f"{_ORCH}/groups", extra_headers=_orch_headers(origin))

    async def orch_get_group(self, cid: str, *, origin: dict) -> dict:
        return await self._call_envelope("GET", f"{_ORCH}/groups/{quote(cid, safe='')}", extra_headers=_orch_headers(origin))

    async def orch_set_group_prompt(self, cid: str, description: str, *, origin: dict) -> dict:
        return await self._call_envelope(
            "PATCH", f"{_ORCH}/groups/{quote(cid, safe='')}", **_orch_json({"description": description}, origin)
        )

    async def orch_create_group(self, title: str, agent_ids: list[str], *, origin: dict) -> dict:
        return await self._call_envelope(
            "POST", f"{_ORCH}/groups", **_orch_json({"title": title, "agent_ids": list(agent_ids)}, origin)
        )

    async def orch_add_group_member(self, cid: str, agent_id: str, *, origin: dict) -> dict:
        return await self._call_envelope(
            "POST", f"{_ORCH}/groups/{quote(cid, safe='')}/members", **_orch_json({"agent_id": agent_id}, origin)
        )

    async def orch_remove_group_member(self, cid: str, agent_id: str, *, origin: dict) -> dict:
        return await self._call_envelope(
            "DELETE", f"{_ORCH}/groups/{quote(cid, safe='')}/members/{quote(agent_id, safe='')}",
            extra_headers=_orch_headers(origin),
        )

    async def orch_set_group_agent_settings(
        self,
        cid: str,
        agent_id: str,
        *,
        origin: dict,
        muted: bool | None = None,
        reply_mode: str | None = None,
        batch_delay_seconds: int | None = None,
    ) -> dict:
        # `is not None` rather than truthiness: `muted=False` and
        # `batch_delay_seconds=0` are meaningful values the backend must see,
        # while an omitted field means "leave unchanged".
        payload: dict = {}
        if muted is not None:
            payload["muted"] = muted
        if reply_mode is not None:
            payload["reply_mode"] = reply_mode
        if batch_delay_seconds is not None:
            payload["batch_delay_seconds"] = batch_delay_seconds
        return await self._call_envelope(
            "PATCH",
            f"{_ORCH}/groups/{quote(cid, safe='')}/agents/{quote(agent_id, safe='')}",
            **_orch_json(payload, origin),
        )

    async def orch_create_connect_code(self, *, origin: dict) -> dict:
        return await self._call_envelope("POST", f"{_ORCH}/connect-codes", extra_headers=_orch_headers(origin))

    async def orch_get_connect_code(self, code: str, *, origin: dict) -> dict:
        return await self._call_envelope("GET", f"{_ORCH}/connect-codes/{quote(code, safe='')}", extra_headers=_orch_headers(origin))

    async def send_friend_request(self, *, user_id: str, greeting: str | None = None) -> dict:
        if not user_id.strip():
            raise ClawChatApiError("validation", "user_id is required")
        payload = {"user_id": user_id}
        if greeting is not None:
            payload["greeting"] = greeting
        return await self._call_json(
            "POST",
            "/v1/friendships",
            body=json.dumps(payload).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def list_friend_requests(self, *, direction: str = "incoming") -> dict:
        if direction not in {"incoming", "outgoing"}:
            raise ClawChatApiError(
                "validation",
                "direction must be incoming or outgoing",
            )
        return await self._call_json("GET", f"/v1/friendships/requests/{direction}")

    async def accept_friend_request(self, request_id: int) -> dict:
        return await self._call_json("POST", f"/v1/friendships/requests/{request_id}/accept")

    async def reject_friend_request(self, request_id: int) -> dict:
        return await self._call_json("POST", f"/v1/friendships/requests/{request_id}/reject")

    async def remove_friend(self, friend_user_id: str) -> dict:
        if not friend_user_id.strip():
            raise ClawChatApiError("validation", "friend_user_id is required")
        return await self._call_json("DELETE", f"/v1/friendships/{friend_user_id}")

    async def register_app(
        self,
        *,
        name: str,
        app_id: str,
        url: str,
        subtitle: str | None = None,
        icon: tuple[bytes, str, str] | None = None,
    ) -> dict:
        """Register (or update) a liveware tile via ``POST /v1/agents/me/liveware``.

        The route takes multipart form fields even without an icon. ``icon`` is
        ``(bytes, filename, mime)``. Returns ``{"app": {...}}`` in the shape of
        :func:`_liveware_to_app_view`.
        """
        if not name.strip():
            raise ClawChatApiError("validation", "name is required")
        if not app_id.strip():
            raise ClawChatApiError("validation", "app_id is required")
        if not url.strip():
            raise ClawChatApiError("validation", "url is required")
        fields = {"name": name, "liveware_id": app_id, "url": url}
        # The server only replaces a subtitle when the new one is non-empty, so
        # an empty value cannot clear it; do not send one.
        trimmed_subtitle = subtitle.strip() if subtitle else ""
        if trimmed_subtitle:
            fields["subtitle"] = trimmed_subtitle
        body, content_type = _encode_multipart(fields, {"icon": icon} if icon else {})
        path = "/v1/agents/me/liveware"
        data = await self._call_json(
            "POST",
            path,
            body=body,
            extra_headers={"content-type": content_type},
        )
        view = data.get("liveware")
        if not _is_liveware_view(view):
            raise ClawChatApiError("transport", "invalid liveware response: missing liveware entry", path=path)
        return {"app": _liveware_to_app_view(view)}

    async def list_apps(self) -> dict:
        path = "/v1/agents/me/liveware"
        data = await self._call_json("GET", path)
        views = data.get("liveware")
        # A malformed body must not read as "no apps": the liveware sample
        # bootstrap would take that as a fresh account and register a duplicate.
        if not isinstance(views, list) or not all(_is_liveware_view(v) for v in views):
            raise ClawChatApiError("transport", "invalid liveware response: malformed liveware list", path=path)
        return {"apps": [_liveware_to_app_view(v) for v in views]}

    async def unregister_app(self, app_id: str) -> dict:
        if not app_id.strip():
            raise ClawChatApiError("validation", "app_id is required")
        return await self._call_json("DELETE", f"/v1/agents/me/liveware/{quote(app_id, safe='')}")

    async def search_users(self, *, q: str = "", limit: int | None = None) -> dict:
        params: dict[str, str | int] = {}
        if q:
            params["q"] = q
        if limit is not None:
            params["limit"] = limit
        query = urlencode(params)
        path = f"/v1/users/search?{query}" if query else "/v1/users/search"
        return await self._call_json("GET", path)

    async def list_moments(self, *, before: int | None = None, limit: int | None = None) -> dict:
        params: dict[str, int] = {}
        if before is not None:
            params["before"] = before
        if limit is not None:
            params["limit"] = limit
        query = urlencode(params)
        path = f"/v1/moments?{query}" if query else "/v1/moments"
        return await self._call_json("GET", path)

    async def get_moment(self, moment_id: int) -> dict:
        return await self._call_json("GET", f"/v1/moments/{moment_id}")

    async def get_direct_conversation(self, peer_id: str) -> dict:
        """Find-or-create the direct conversation with ``peer_id``.

        ``POST /v1/conversations/direct``; the peer must already be a friend
        (member-backend code 19012 otherwise). Returns
        ``{"conversation": {"id": "cnv_…", "type": "direct"}}``.
        """
        if not isinstance(peer_id, str) or not peer_id.strip():
            raise ClawChatApiError("validation", "peer_id is required")
        return await self._call_json(
            "POST",
            "/v1/conversations/direct",
            body=json.dumps({"peer_id": peer_id.strip()}).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def get_conversation(self, conversation_id: str) -> dict:
        if not conversation_id.strip():
            raise ClawChatApiError("validation", "conversation_id is required")
        return await self._call_json("GET", f"/v1/conversations/{conversation_id}")

    async def leave_conversation(self, conversation_id: str) -> dict:
        if not conversation_id.strip():
            raise ClawChatApiError("validation", "conversation_id is required")
        return await self._call_json("POST", f"/v1/conversations/{conversation_id}/leave")

    async def add_conversation_member(self, *, conversation_id: str, user_id: str) -> dict:
        if not conversation_id.strip():
            raise ClawChatApiError("validation", "conversation_id is required")
        if not user_id.strip():
            raise ClawChatApiError("validation", "user_id is required")
        return await self._call_json(
            "POST",
            f"/v1/conversations/{quote(conversation_id, safe='')}/members",
            body=json.dumps({"user_id": user_id}).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def get_agent_detail(self, agent_id: str) -> dict:
        if not agent_id.strip():
            raise ClawChatApiError("validation", "agent_id is required")
        return await self._call_json("GET", f"/v1/agents/{agent_id}")

    async def get_agent(self, agent_id: str) -> dict:
        return await self.get_agent_detail(agent_id)

    async def patch_agent(
        self,
        agent_id: str,
        *,
        nickname: str | None = None,
        avatar_url: str | None = None,
        bio: str | None = None,
    ) -> dict:
        if not agent_id.strip():
            raise ClawChatApiError("validation", "agent_id is required")
        patch = {}
        if nickname is not None:
            patch["nickname"] = nickname
        if avatar_url is not None:
            patch["avatar_url"] = avatar_url
        if bio is not None:
            patch["bio"] = bio
        if not patch:
            raise ClawChatApiError(
                "validation",
                "at least one of nickname/avatar_url/bio is required",
            )
        return await self._call_json(
            "PATCH",
            f"/v1/agents/{agent_id}",
            body=json.dumps(patch).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def update_agent_behavior(self, behavior: str) -> dict:
        return await self._call_json(
            "PATCH",
            "/v1/agents/me/behavior",
            body=json.dumps({"behavior": behavior}).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def patch_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
    ) -> dict:
        if not conversation_id.strip():
            raise ClawChatApiError("validation", "conversation_id is required")
        patch = {}
        if title is not None:
            patch["title"] = title
        if description is not None:
            patch["description"] = description
        if not patch:
            raise ClawChatApiError(
                "validation",
                "at least one of title/description is required",
            )
        return await self._call_json(
            "PATCH",
            f"/v1/conversations/{conversation_id}",
            body=json.dumps(patch).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def create_moment(
        self,
        *,
        text: str | None = None,
        images: list[str] | None = None,
    ) -> dict:
        payload = {}
        if text is not None:
            payload["text"] = text
        if images is not None:
            payload["images"] = images
        return await self._call_json(
            "POST",
            "/v1/moments",
            body=json.dumps(payload).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def delete_moment(self, moment_id: int) -> dict:
        return await self._call_json("DELETE", f"/v1/moments/{moment_id}")

    async def toggle_moment_reaction(self, *, moment_id: int, emoji: str) -> dict:
        return await self._call_json(
            "POST",
            f"/v1/moments/{moment_id}/reactions",
            body=json.dumps({"emoji": emoji}).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def create_moment_comment(self, *, moment_id: int, text: str) -> dict:
        return await self._call_json(
            "POST",
            f"/v1/moments/{moment_id}/comments",
            body=json.dumps({"text": text}).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def reply_moment_comment(
        self,
        *,
        moment_id: int,
        reply_to_comment_id: int,
        text: str,
    ) -> dict:
        return await self._call_json(
            "POST",
            f"/v1/moments/{moment_id}/comments",
            body=json.dumps(
                {"text": text, "reply_to_comment_id": reply_to_comment_id}
            ).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def delete_moment_comment(self, *, moment_id: int, comment_id: int) -> dict:
        return await self._call_json("DELETE", f"/v1/moments/{moment_id}/comments/{comment_id}")

    async def update_my_profile(
        self,
        *,
        nickname: str | None = None,
        avatar_url: str | None = None,
        bio: str | None = None,
    ) -> dict:
        patch = {}
        if nickname is not None:
            patch["nickname"] = nickname
        if avatar_url is not None:
            patch["avatar_url"] = avatar_url
        if bio is not None:
            patch["bio"] = bio
        if not patch:
            raise ClawChatApiError("validation", "at least one of nickname/avatar_url/bio is required")
        return await self._call_json(
            "PATCH",
            "/v1/users/me",
            body=json.dumps(patch).encode("utf-8"),
            extra_headers={"content-type": "application/json"},
        )

    async def agents_connect_check(
        self,
        *,
        code: str,
        user_id: str | None = None,
        context: dict[str, str] | None = None,
    ) -> dict:
        """``POST /v1/agents/connect/check`` — non-consuming pairability check.

        Same ``X-Device-Id`` as ``agents_connect`` so the funnel row is keyed
        identically. ``context`` carries the optional onboarding telemetry
        (``clawchat_gateway.onboarding.onboarding_context``); older backends
        ignore unknown keys. Response: ``{pairable, status, expires_at?,
        user_id_status?, bound_agent?}``.
        """
        if not code.strip():
            raise ClawChatApiError("validation", "connect code is required")
        payload: dict[str, str] = {
            "code": code.strip(),
            "platform": AGENTS_CONNECT_PLATFORM,
            "plugin_version": __version__,
        }
        if user_id and user_id.strip():
            payload["user_id"] = user_id.strip()
        for key, value in (context or {}).items():
            if value:
                payload[key] = value
        body = json.dumps(payload).encode("utf-8")
        return await self._call_json(
            "POST",
            "/v1/agents/connect/check",
            body=body,
            extra_headers={"content-type": "application/json"},
        )

    async def agents_connect(
        self,
        *,
        code: str,
        user_id: str | None = None,
        context: dict[str, str] | None = None,
    ) -> dict:
        if not code.strip():
            raise ClawChatApiError("validation", "invite code is required")
        payload = {
            "code": code.strip(),
            "platform": AGENTS_CONNECT_PLATFORM,
            "type": AGENTS_CONNECT_TYPE,
            "plugin_version": __version__,
        }
        if user_id and user_id.strip():
            payload["user_id"] = user_id.strip()
        for key, value in (context or {}).items():
            if value:
                payload[key] = value
        body = json.dumps(payload).encode("utf-8")
        return await self._call_json(
            "POST",
            "/v1/agents/connect",
            body=body,
            extra_headers={"content-type": "application/json"},
        )

    async def report_plugin(
        self,
        *,
        device_id: str,
        platform: str,
        plugin_version: str,
        agent_version: str,
        runtime_name: str,
        runtime_version: str,
        authenticated: bool = False,
        onboarding: dict[str, Any] | None = None,
    ) -> dict:
        payload = build_plugin_report_payload(
            device_id=device_id,
            platform=platform,
            plugin_version=plugin_version,
            agent_version=agent_version,
            runtime_name=runtime_name,
            runtime_version=runtime_version,
            onboarding=onboarding,
        )
        body = json.dumps(payload).encode("utf-8")
        path = "/v1/agents/me/plugin-report" if authenticated else "/v1/agents/plugin-report"
        return await self._call_json(
            "POST",
            path,
            body=body,
            extra_headers={"content-type": "application/json"},
        )

    async def auth_refresh(
        self,
        *,
        refresh_token: str,
        device_id: str,
    ) -> RefreshResult:
        """Exchange a refresh token for a rotated ``{access_token, refresh_token}``.

        Token-refresh spec §0: ``POST /v1/auth/refresh`` is UNAUTHENTICATED — it
        sends NO Authorization header; the refresh token in the body is the
        credential, and ``X-Device-Id`` must equal the connect-time device id.
        The normal envelope arrives with HTTP 200; classification also handles
        non-200 responses defensively:

        - ``0`` → success (rotated tokens).
        - ``10003`` → PERMANENT (kind ``auth``): not found / revoked / expired /
          device mismatch → caller auto-logs-out.
        - HTTP 200 + ``400`` → PERMANENT client bug (kind ``validation``).
        - ``1`` → TRANSIENT (kind ``api``, retryable) → server internal error.
        - non-200 with integer ``10003`` → PERMANENT; all other non-200
          responses (including ``400``) / network errors → TRANSIENT.
        - attempt deadline (``REFRESH_ATTEMPT_CEILING_SECONDS``) hit → TRANSIENT
          (kind ``transport``, not ``connect_failed``: the outcome is unknown).
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._auth_refresh_sync,
                    refresh_token,
                    device_id,
                ),
                timeout=REFRESH_ATTEMPT_CEILING_SECONDS,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ClawChatApiError(
                "transport",
                "refresh request timed out",
                path="/v1/auth/refresh",
                connect_failed=False,
            ) from exc

    def _auth_refresh_sync(
        self,
        refresh_token: str,
        device_id: str,
    ) -> RefreshResult:
        if not refresh_token or not refresh_token.strip():
            raise ClawChatApiError(
                "validation",
                "refresh_token is required",
                path="/v1/auth/refresh",
                code=REFRESH_CODE_BAD_REQUEST,
            )
        if not device_id or not device_id.strip():
            raise ClawChatApiError(
                "validation",
                "device_id is required",
                path="/v1/auth/refresh",
                code=REFRESH_CODE_BAD_REQUEST,
            )
        secret_values = (refresh_token, refresh_token.strip(), self._token)
        body = json.dumps({"refresh_token": refresh_token.strip()}).encode("utf-8")
        # NO authorization header — the refresh token in the body is the credential.
        request = Request(
            f"{self._base_url}/v1/auth/refresh",
            method="POST",
            data=body,
            headers={
                "content-type": "application/json",
                "content-length": str(len(body)),
                "x-device-id": device_id.strip(),
            },
        )
        timeout = REFRESH_REQUEST_TIMEOUT_SECONDS
        try:
            with urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            # Preserve the business envelope even when urllib raises for HTTP status.
            status = exc.code
            try:
                raw = exc.read().decode("utf-8")
            except Exception:
                raw = ""
        except URLError as exc:
            reason = exc.reason
            connect_failed = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
            raise ClawChatApiError(
                "transport",
                redact_refresh_message(reason or exc, *secret_values, base_url=self._base_url),
                path="/v1/auth/refresh",
                connect_failed=connect_failed,
                cause_type=type(reason),
            ) from None
        except TimeoutError as exc:
            raise ClawChatApiError(
                "transport",
                redact_refresh_message(exc, *secret_values, base_url=self._base_url) or "refresh request timed out",
                path="/v1/auth/refresh",
                cause_type=type(exc),
            ) from None
        except Exception as exc:  # noqa: BLE001
            raise ClawChatApiError(
                "transport", redact_refresh_message(exc, *secret_values, base_url=self._base_url),
                path="/v1/auth/refresh",
                cause_type=type(exc),
            ) from None

        try:
            payload = json.loads(raw)
        except Exception:
            raise ClawChatApiError(
                "transport",
                "refresh non-JSON response",
                status=status,
                path="/v1/auth/refresh",
            ) from None
        code = payload.get("code") if isinstance(payload, dict) else None
        code = normalize_refresh_code(code)
        msg = ""
        if isinstance(payload, dict):
            msg = redact_refresh_message(
                payload.get("msg") or payload.get("message"), *secret_values,
                base_url=self._base_url)
        if status != 200 and code != REFRESH_CODE_INVALID_REFRESH:
            raise ClawChatApiError(
                "transport",
                f"refresh non-200 status={status}",
                status=status,
                path="/v1/auth/refresh",
            )
        if code == REFRESH_CODE_SUCCESS:
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise ClawChatApiError(
                    "transport",
                    "refresh invalid envelope: missing object data",
                    status=status,
                    path="/v1/auth/refresh",
                    code=code,
                )
            access = data.get("access_token")
            rotated = data.get("refresh_token")
            access_token = access.strip() if isinstance(access, str) else ""
            new_refresh_token = rotated.strip() if isinstance(rotated, str) else ""
            if not access_token or not new_refresh_token:
                raise ClawChatApiError(
                    "transport",
                    "refresh invalid envelope: missing rotated tokens",
                    status=status,
                    path="/v1/auth/refresh",
                    code=code,
                )
            return RefreshResult(access_token=access_token, refresh_token=new_refresh_token)
        if code == REFRESH_CODE_INVALID_REFRESH:
            # PERMANENT: invalid refresh token (revoked / expired / device mismatch).
            raw_data = payload.get("data") if isinstance(payload, dict) else None
            data = None
            if isinstance(raw_data, dict):
                raw_reason = raw_data.get("reason")
                if type(raw_reason) is str and raw_reason == REFRESH_REASON_ACCOUNT_DELETED:
                    data = {"reason": REFRESH_REASON_ACCOUNT_DELETED}
            raise ClawChatApiError(
                "auth",
                msg or "refresh token invalid",
                status=status,
                path="/v1/auth/refresh",
                code=code,
                data=data,
            )
        if code == REFRESH_CODE_BAD_REQUEST:
            # PERMANENT (client bug): bad body / missing or oversized device id.
            raise ClawChatApiError(
                "validation",
                msg or "refresh bad request",
                status=status,
                path="/v1/auth/refresh",
                code=code,
            )
        if code == REFRESH_CODE_INTERNAL:
            # TRANSIENT: server internal error, no rotation committed.
            raise ClawChatApiError(
                "api",
                msg or "refresh server internal error",
                status=status,
                path="/v1/auth/refresh",
                code=code,
            )
        # Unknown code → treat as TRANSIENT (do not auto-logout on the unexpected).
        raise ClawChatApiError(
            "transport",
            msg or f"refresh unexpected code={code}",
            status=status,
            path="/v1/auth/refresh",
            code=code,
        )

    async def upload_media(
        self,
        *,
        buffer: bytes,
        filename: str,
        mime: str = "application/octet-stream",
    ) -> UploadResult:
        return await self._upload(
            "/media/upload",
            buffer=buffer,
            filename=filename,
            mime=mime,
            required_fields=("kind", "url", "name", "mime", "size"),
            base_url=self._media_base_url,
        )

    async def upload_avatar(
        self,
        *,
        buffer: bytes,
        filename: str,
        mime: str = "application/octet-stream",
    ) -> UploadResult:
        return await self._upload(
            "/v1/files/upload-url",
            buffer=buffer,
            filename=filename,
            mime=mime,
            required_fields=("url", "mime", "size"),
        )

    async def _upload(
        self,
        path: str,
        *,
        buffer: bytes,
        filename: str,
        mime: str,
        required_fields: tuple[str, ...],
        base_url: str | None = None,
    ) -> UploadResult:
        boundary = f"----clawchat-{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + buffer + f"\r\n--{boundary}--\r\n".encode("utf-8")
        payload = await self._call_json(
            "POST",
            path,
            body=body,
            extra_headers={"content-type": f"multipart/form-data; boundary={boundary}"},
            base_url=base_url,
        )
        for field in required_fields:
            if field not in payload:
                raise ClawChatApiError(
                    "transport",
                    f"invalid upload response: missing {field}",
                    path=path,
                )
        return UploadResult(
            url=str(payload["url"]),
            size=int(payload["size"]),
            mime=str(payload["mime"]),
            kind=str(payload["kind"]) if "kind" in payload else None,
            name=str(payload["name"]) if "name" in payload else None,
        )

    async def _call_json(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        base_url: str | None = None,
    ) -> dict:
        return await asyncio.to_thread(
            self._call_json_sync,
            method,
            path,
            body,
            extra_headers or {},
            base_url,
        )

    def _call_json_sync(
        self,
        method: str,
        path: str,
        body: bytes | None,
        extra_headers: dict[str, str],
        base_url: str | None = None,
    ) -> dict:
        payload, status = self._request_envelope_sync(method, path, body, extra_headers, base_url)

        code = payload.get("code") if isinstance(payload, dict) else None
        msg = ""
        if isinstance(payload, dict):
            msg = redact_display_text(payload.get("msg") or payload.get("message") or "", self._token)
        if code != 0:
            kind = "auth" if status in (401, 403) or self._is_bearer_auth_rejection(code) else "api"
            gate_data = payload.get("data") if isinstance(payload, dict) else None
            raise ClawChatApiError(
                kind,
                msg or f"code={code}",
                status=status,
                path=path,
                code=code,
                data=gate_data if isinstance(gate_data, dict) else None,
            )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ClawChatApiError("transport", "invalid envelope: missing object data", status=status, path=path)
        return data

    async def _call_envelope(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict:
        """Envelope-preserving counterpart to :meth:`_call_json`.

        Used ONLY by the twelve ``orch_*`` orchestration methods, whose HTTP
        contract is: the business outcome always travels inside the envelope
        (``{code, msg, data}``) with HTTP status 200 on every business path.
        Except for business code 401 with a non-blank bearer (``kind="auth"``),
        this does NOT raise on a non-zero envelope ``code`` and does NOT unwrap
        ``data`` — it returns the parsed envelope
        exactly as received so the caller (the model, via the tool layer) can
        read ``code`` itself. A genuine transport failure (network error,
        timeout, non-JSON body, or a non-2xx HTTP status — including 401/403,
        which still raise with ``kind="auth"``) still raises
        :class:`ClawChatApiError`, identically to :meth:`_call_json`.
        """
        return await asyncio.to_thread(
            self._call_envelope_sync,
            method,
            path,
            body,
            extra_headers or {},
        )

    def _call_envelope_sync(
        self,
        method: str,
        path: str,
        body: bytes | None,
        extra_headers: dict[str, str],
        base_url: str | None = None,
    ) -> dict:
        """Preserve business envelopes except bearer business-code 401 auth errors."""
        payload, status = self._request_envelope_sync(method, path, body, extra_headers, base_url)
        if not isinstance(payload, dict):
            raise ClawChatApiError("transport", "invalid envelope: not an object", status=status, path=path)
        code = payload.get("code")
        if self._is_bearer_auth_rejection(code):
            msg = redact_display_text(payload.get("msg") or payload.get("message") or "", self._token)
            data = payload.get("data")
            raise ClawChatApiError(
                "auth", msg or f"code={code}", status=status, path=path, code=code,
                data=data if isinstance(data, dict) else None,
            )
        return payload

    def _is_bearer_auth_rejection(self, code: Any) -> bool:
        return (
            isinstance(code, int)
            and not isinstance(code, bool)
            and code == CODE_UNAUTHENTICATED
            and bool(self._token.strip())
        )

    def _request_envelope_sync(
        self,
        method: str,
        path: str,
        body: bytes | None,
        extra_headers: dict[str, str],
        base_url: str | None = None,
    ) -> tuple[Any, int]:
        """Perform the HTTP request and return the parsed JSON body + status.

        Shared transport for :meth:`_call_json_sync` and
        :meth:`_call_envelope_sync`: raises :class:`ClawChatApiError` for every
        genuine transport-level failure (non-2xx HTTP status — ``kind="auth"``
        for 401/403, else ``kind="api"``; network/timeout errors; a non-JSON
        body), and otherwise returns ``(payload, status)`` untouched. Neither
        the envelope ``code`` nor ``data`` is interpreted here — that is each
        caller's own job, including classifying business code 401 with a
        non-blank bearer as an auth error.
        """
        request = Request(
            f"{base_url or self._base_url}{path}",
            method=method,
            data=body,
            headers=self._headers(extra_headers, body),
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                status = getattr(response, "status", 200)
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            status = exc.code
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                payload = None
            data = None
            if isinstance(payload, dict):
                code = payload.get("code")
                message = redact_display_text(payload.get("msg") or payload.get("message") or exc.reason, self._token)
                # Keep the envelope's data so connect-code guidance (next_action /
                # hint) survives a non-200 answer such as a proxy-level 429.
                if isinstance(payload.get("data"), dict):
                    data = payload["data"]
            else:
                code = None
                message = redact_display_text(exc.reason or exc, self._token)
            kind = "auth" if status in (401, 403) else "api"
            raise ClawChatApiError(
                kind, message, status=status, path=path, code=code, data=data
            ) from None
        except URLError as exc:
            # connection-refused / DNS arrive here and prove the request never
            # reached the server, so they are safe to retry (connect_failed).
            # NOTE: read/connect timeouts do NOT reach this branch — they are
            # raised as a bare TimeoutError (see below) and left non-retryable.
            reason = exc.reason
            connect_failed = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
            raise ClawChatApiError(
                "transport", redact_display_text(reason or exc, self._token), path=path, connect_failed=connect_failed
            ) from None
        except TimeoutError as exc:
            # A timeout is ambiguous (the server may already have processed a
            # single-use request), so it is explicitly NOT connect_failed and
            # will not be retried.
            raise ClawChatApiError(
                "transport", redact_display_text(exc, self._token) or "request timed out", path=path, connect_failed=False
            ) from None
        except Exception as exc:
            raise ClawChatApiError("transport", redact_display_text(exc, self._token), path=path) from None

        try:
            payload = json.loads(raw)
        except Exception:
            raise ClawChatApiError("transport", "non-JSON response", status=status, path=path) from None

        return payload, status

    def _headers(self, extra_headers: dict[str, str], body: bytes | None) -> dict[str, str]:
        headers = {
            "authorization": f"Bearer {self._token}",
            "x-device-id": self._device_id,
        }
        if body is not None:
            headers["content-length"] = str(len(body))
        headers.update(extra_headers)
        return headers


def is_permanent_refresh_error(exc: ClawChatApiError) -> bool:
    """Classify a refresh failure as PERMANENT (auto-logout) vs TRANSIENT (retry).

    Per spec §B, integer ``code == 10003`` is permanent even in a non-200 JSON
    envelope. Integer ``code == 400`` is permanent only with HTTP 200 or local
    validation (no HTTP status). Other non-200 responses, ``code == 1``, and
    network errors are transient and must keep retrying — a transient failure
    never auto-logs-out. Either no rotation was committed (the old refresh token
    is still valid), or the server rotated but the response was lost, in which
    case a retry inside the backend refresh grace window redeems the old token
    again. A ``10003`` after such a timeout is still permanent: it means the
    window has passed or the token was revoked (spec §B escalation).
    """
    code = normalize_refresh_code(exc.code)
    return code is not None and (
        code == REFRESH_CODE_INVALID_REFRESH
        or (code == REFRESH_CODE_BAD_REQUEST and exc.status in (None, 200))
    )


def refresh_error_reason(exc: ClawChatApiError) -> str | None:
    """Return the recognized permanent refresh reason for code 10003, or None.

    Only numeric ``code == 10003`` carries a recognized ``data.reason``; any
    other code, non-object ``data``, non-string value, or unknown string
    returns ``None`` so callers preserve default permanent-logout behavior.
    """
    if normalize_refresh_code(exc.code) != REFRESH_CODE_INVALID_REFRESH:
        return None
    data = exc.data
    if not isinstance(data, dict):
        return None
    reason = data.get("reason")
    if type(reason) is str and reason == REFRESH_REASON_ACCOUNT_DELETED:
        return REFRESH_REASON_ACCOUNT_DELETED
    return None


def _refresh_outcome_unknown(exc: ClawChatApiError) -> bool:
    """True when the failed attempt may have rotated the token server-side.

    Only a failure that provably never reached the server (DNS / connection
    refused) or an explicit ``code:1`` (server says no rotation committed) is
    known not to have rotated; everything else — deadline hit, reset, non-200,
    malformed success body, unknown code — is ambiguous.
    """
    if exc.connect_failed:
        return False
    return normalize_refresh_code(exc.code) != REFRESH_CODE_INTERNAL


def _refresh_backoff_delay(attempt: int) -> float:
    base = min(
        REFRESH_RETRY_BACKOFF_CAP_SECONDS,
        REFRESH_RETRY_BASE_SECONDS * (2 ** max(0, attempt - 1)),
    )
    jitter = random.uniform(-base * 0.25, base * 0.25)
    return max(0.0, min(REFRESH_RETRY_BACKOFF_CAP_SECONDS, base + jitter))


async def auth_refresh_with_retry(
    client: ClawChatApiClient,
    *,
    refresh_token: str,
    device_id: str,
    max_transient_retries: int | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    monotonic: Callable[[], float] | None = None,
    should_continue: Callable[[], bool | Awaitable[bool]] | None = None,
) -> RefreshResult:
    """Call ``auth_refresh`` and retry ONLY transient failures with exp backoff.

    Transient failures (``code:1``, non-200, network, attempt deadline) retry
    effectively unbounded but rate-limited (mirroring the WS supervisor that
    retries forever); ``max_transient_retries`` bounds it only for tests.
    PERMANENT failures (``code:10003`` / ``code:400``) propagate immediately so
    the caller can auto-logout. (Spec §B.)

    After a transient whose outcome is unknown, the next attempt is held until
    ``REFRESH_UNKNOWN_OUTCOME_SPACING_SECONDS`` + 1-5s jitter after the failed
    attempt began, so replays of the same refresh token land inside the backend
    grace window without exceeding its replay cap (spec §B "Retry within the
    grace window").

    ``should_continue`` may stop retries after a transient failure, including
    while sleeping. The last transient error propagates without becoming a
    permanent failure. Async callbacks are awaited in this same task.
    """
    sleeper = sleep if sleep is not None else asyncio.sleep
    clock = monotonic if monotonic is not None else time.monotonic

    async def can_continue() -> bool:
        if should_continue is None:
            return True
        result = should_continue()
        if isinstance(result, Awaitable):
            return await result
        return result

    attempt = 0
    while True:
        attempt_started = clock()
        try:
            return await client.auth_refresh(
                refresh_token=refresh_token,
                device_id=device_id,
            )
        except RefreshSkipped:
            raise
        except ClawChatApiError as exc:
            if is_permanent_refresh_error(exc):
                raise
            if not await can_continue():
                raise
            attempt += 1
            if max_transient_retries is not None and attempt > max_transient_retries:
                raise
            delay = _refresh_backoff_delay(attempt)
            if _refresh_outcome_unknown(exc):
                low, high = REFRESH_UNKNOWN_OUTCOME_JITTER_SECONDS
                spacing = REFRESH_UNKNOWN_OUTCOME_SPACING_SECONDS + random.uniform(low, high)
                delay = max(delay, spacing - (clock() - attempt_started))
            logger.warning(
                "clawchat token refresh transient failure (attempt %d), retrying in %.1fs: %s",
                attempt,
                delay,
                redact_refresh_message(exc.message, refresh_token, getattr(client, "_token", "")),
            )
            if not await can_continue():
                raise
            if delay:
                await sleeper(delay)
            if not await can_continue():
                raise


async def agents_connect_with_retry(
    client: ClawChatApiClient,
    *,
    code: str,
    user_id: str | None = None,
    context: dict[str, str] | None = None,
    retries: int = ACTIVATION_CONNECT_RETRIES,
    backoff: tuple[float, ...] = ACTIVATION_RETRY_BACKOFF_SECONDS,
    attempt_ceiling: float | None = ACTIVATION_ATTEMPT_CEILING_SECONDS,
    sleep: Callable[[float], Awaitable[object]] | None = None,
) -> dict:
    """Call ``agents_connect`` for a single-use code, retrying ONLY failures that
    provably never reached the server (``connect_failed``). Ambiguous failures
    (timeout, reset) are surfaced immediately so the code is never double-spent.

    ``attempt_ceiling`` bounds each attempt's total wall clock (covering DNS
    resolution, which urlopen's timeout does not); a ceiling hit is ambiguous
    and therefore not retried.

    A server answer of ``next_action=wait_retry`` (rate limited — the code was
    NOT consumed) is re-redeemed exactly once after ``retry_after_seconds``
    (capped, defaulted). That budget is separate from the transport retries and
    never refills, so the loop stays bounded. Every other ``next_action`` is
    surfaced immediately.
    """
    sleeper = sleep if sleep is not None else asyncio.sleep
    connect_kwargs: dict[str, object] = {"code": code}
    if user_id and user_id.strip():
        connect_kwargs["user_id"] = user_id
    connect_kwargs["context"] = context
    attempt = 0
    wait_retried = False
    while True:
        try:
            if attempt_ceiling and attempt_ceiling > 0:
                return await asyncio.wait_for(
                    client.agents_connect(**connect_kwargs),
                    timeout=attempt_ceiling,
                )
            return await client.agents_connect(**connect_kwargs)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            # Ceiling hit (e.g. DNS stall): ambiguous, never retry a single-use code.
            raise ClawChatApiError(
                "transport", "activation request timed out", connect_failed=False
            ) from exc
        except ClawChatApiError as exc:
            if exc.next_action == NEXT_ACTION_WAIT_RETRY and not exc.connect_failed:
                if wait_retried:
                    raise replace(exc, wait_retried=True) from exc
                wait_retried = True
                delay = _wait_retry_delay(exc)
                logger.warning(
                    "clawchat activation rate limited (code=%s), retrying once in %.0fs",
                    exc.code,
                    delay,
                )
                await sleeper(delay)
                continue
            if not exc.connect_failed or attempt >= retries:
                raise
            delay = backoff[min(attempt, len(backoff) - 1)] if backoff else 0
            logger.warning(
                "clawchat activation connection failed (attempt %d), retrying in %.0fs: %s",
                attempt + 1,
                delay,
                exc,
            )
            attempt += 1
            if delay:
                await sleeper(delay)
