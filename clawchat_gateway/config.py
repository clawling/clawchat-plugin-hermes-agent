import base64
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

from clawchat_gateway.api_client import DEFAULT_BASE_URL, DEFAULT_WEBSOCKET_URL
from clawchat_gateway.hermes_home import hermes_home
from clawchat_gateway.tool_grants import TOOL_GRANTS_CONFIG_KEY

logger = logging.getLogger("clawchat_gateway.config")
DEFAULT_MEDIA_PROXY_MODE = "auto"


def _read_media_proxy_mode(value: Any) -> str:
    # YAML 1.1 may parse unquoted on/off as booleans.
    if isinstance(value, bool):
        normalized = "on" if value else "off"
    else:
        normalized = str(value).strip().lower()
    if normalized in {"auto", "on", "off"}:
        return normalized
    logger.warning("clawchat: invalid media_proxy_mode; using auto")
    return DEFAULT_MEDIA_PROXY_MODE


def _read_env_file_entry(name: str, *, strict: bool = False) -> tuple[bool, str]:
    """``(present, value)`` for ``name`` in this profile's ``.env``.

    Presence is reported separately because an EMPTY managed value is a
    tombstone, not an absence — see ``_env_tombstoned``. With ``strict``, a
    missing file still reads as absent but any other read error is raised, so
    callers can tell "no key" from "could not read".
    """
    env_path = hermes_home().expanduser() / ".env"
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False, ""
    except OSError:
        if strict:
            raise
        return False, ""

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        key, sep, value = stripped.partition("=")
        if sep and key.strip() == name:
            return True, value.strip().strip("\"'")
    return False, ""


def _read_env_file_value(name: str) -> str:
    return _read_env_file_entry(name)[1]


# The only keys auto-logout writes back empty to mean "revoked"
# (``activate.clear_persisted_credentials``). The rule CANNOT be widened to
# every ``CLAWCHAT_*`` key: an empty value is ordinary elsewhere — activation
# always writes ``CLAWCHAT_HOME_CHANNEL_THREAD_ID=`` when it records a home
# channel — and treating those as tombstones strips optional settings of the
# env fallback this module documents.
_TOMBSTONE_KEYS = frozenset({"CLAWCHAT_TOKEN", "CLAWCHAT_REFRESH_TOKEN"})


def _env_tombstoned(name: str) -> bool:
    """True when ``name`` is a revoked credential: in ``.env``, but EMPTY.

    ``clear_persisted_credentials`` (auto-logout on a permanent refresh
    failure) writes the key back empty instead of deleting the line, because
    deleting it is indistinguishable from "this profile never had one" — and
    the two must resolve differently:

    * never had one — a value may legitimately arrive from elsewhere: the
      profile secret scope (which Hermes builds from ``.env`` PLUS external
      secret sources) or, for an env-only deployment, ``os.environ``.
    * logged out — every one of those is a stale copy of the credential we
      just revoked. The scope snapshot in particular is frozen at gateway
      start, so without a tombstone the next adapter reads the revoked token
      straight back out of it and retries authentication forever.

    So a tombstone short-circuits every fallback and resolves to "".
    """
    if name not in _TOMBSTONE_KEYS:
        return False
    present, value = _read_env_file_entry(name)
    return present and not value


def _read_hermes_env_value(name: str) -> str:
    """Resolve through Hermes' own reader, preferring this profile's ``.env``.

    ``get_env_value_prefer_dotenv`` is the API Hermes documents for its
    *managed* credentials — ours are managed too (activation writes them with
    ``save_env_value``). It puts ``$HERMES_HOME/.env`` ahead of ``os.environ``
    and routes the fallback through ``agent.secret_scope``, which is exactly
    the cross-profile isolation Hermes says must happen at read time. Older
    hosts that only expose ``get_env_value`` degrade to that.
    """
    try:
        from hermes_cli import config as hermes_config
    except Exception:
        return ""

    reader = getattr(hermes_config, "get_env_value_prefer_dotenv", None) or getattr(
        hermes_config, "get_env_value", None
    )
    if reader is None:
        return ""
    try:
        return (reader(name) or "").strip()
    except Exception:
        return ""


def _get_env(*names: str) -> str:
    """Resolve a ``CLAWCHAT_*`` value, profile-scoped sources first.

    Unscoped order: Hermes env store (profile ``.env`` -> scope-checked
    ``os.environ``) -> ``$HERMES_HOME/.env`` parsed directly (standalone CLI,
    where ``hermes_cli`` is not importable) -> raw ``os.environ``.

    ``os.environ`` is LAST on purpose. Hermes launches a named profile's
    gateway as a child of a default-profile process with only an env overlay,
    and its inherited-key scrub covers a hardcoded first-party allow-list that
    a plugin's keys can never join — so a raw ``os.getenv`` here returned the
    DEFAULT profile's token/home-channel and the second agent silently became
    the first one. It stays in the chain because env-only deployments (a pod
    with credentials injected and no ``.env``) legitimately have nowhere else
    to put them.

    A multiplexing gateway serves every profile from ONE process, so that last
    resort has to be re-decided per read. The branch below covers both
    multiplex shapes at once and leans on ``get_scoped_secret`` to sort them
    out — do NOT narrow the condition to
    ``is_multiplex_active() and current_secret_scope() is not None`` (Hermes'
    own ``profile_scoped()``) thinking it is equivalent, and do NOT swap
    ``get_scoped_secret`` for a bare ``get_secret``. Both would cut a fallback
    the host deliberately keeps (``agent/secret_scope.py``,
    Hermes' ``website/docs/developer-guide/multiplexing-gateway.md``):

    * Multiplex ON, NO scope installed — the DEFAULT profile, which constructs
      and sends unscoped. A bare ``get_secret`` raises ``UnscopedSecretError``;
      ``get_scoped_secret`` catches it and reads ``os.environ``, which for that
      profile is its OWN value.
    * Own-home scope installed, multiplex OFF — a single-profile deployment
      whose scope is a ``.env`` overlay. ``get_secret`` falls through to
      ``os.environ`` itself; credentials injected by systemd / ``op run`` /
      a container live nowhere else, and cutting it 401s every cron delivery.
    * Foreign-home scope installed, multiplex OFF — a routed profile whose
      ambient env belongs to the launch profile. Hermes 0.21.6+ treats a miss
      as fail-closed; the plugin follows the host's decision.
    * Scope installed AND multiplex ON — a secondary profile. A miss correctly
      resolves to "".

    Ahead of all of that, a tombstone (``_env_tombstoned``) wins outright: a
    revoked credential must never be resurrected from a scope snapshot or from
    ambient env. Only the two credential keys qualify — see ``_TOMBSTONE_KEYS``
    for why an empty value cannot mean "revoked" anywhere else, aliases
    included.

    ``tests/test_multiplex_isolation.py`` pins these fallback cases.
    """
    for name in names:
        if _env_tombstoned(name):
            return ""
    try:
        from agent.secret_scope import current_secret_scope, is_multiplex_active
        from gateway.platforms._shared import get_scoped_secret
    except ImportError:
        pass  # Standalone plugin CLI without Hermes.
    else:
        if current_secret_scope() is not None or is_multiplex_active():
            for name in names:
                # Managed .env edits (including rotation) beat an old scope snapshot.
                value = _read_env_file_value(name).strip()
                if not value:
                    value = str(get_scoped_secret(name, "") or "").strip()
                if value:
                    return value
            return ""
    for name in names:
        value = _read_hermes_env_value(name)
        if value:
            return value
    for name in names:
        value = _read_env_file_value(name).strip()
        if value:
            return value
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def resolve_activation_base_url() -> str:
    """Base URL for `clawchat activate`.

    The installer writes the deployment's CLAWCHAT_BASE_URL into the Hermes
    .env, so activation must honor it (env -> hermes env -> .env file) instead
    of always hitting the public default — otherwise a connect code minted on a
    custom backend is sent to app.clawling.com and rejected as invalid.
    """
    return _get_env("CLAWCHAT_BASE_URL") or DEFAULT_BASE_URL


def _get_config_value(data: dict[str, Any], key: str, default: Any = None) -> Any:
    if key in data:
        return data[key]
    return default


def _path_string(value: Any) -> str:
    if value is None:
        return ""
    try:
        text = os.fspath(value).strip()
    except TypeError:
        return ""
    if not text:
        return ""
    try:
        return str(Path(text).expanduser())
    except Exception:
        return ""


def _memory_root_from_home(home: str) -> str:
    return str(Path(home) / "memories") if home else ""


def _resolve_memory_root() -> str:
    try:
        import hermes_constants
    except Exception:
        hermes_constants = None
    if hermes_constants is not None:
        get_hermes_home = getattr(hermes_constants, "get_hermes_home", None)
        if callable(get_hermes_home):
            try:
                home = _path_string(get_hermes_home())
            except Exception:
                home = ""
            if home:
                return _memory_root_from_home(home)

    return _memory_root_from_home(_path_string(os.environ.get("HERMES_HOME", "")))


def _jwt_claim(token: str, claim: str) -> str:
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except Exception:
        return ""
    value = data.get(claim) if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _resolve_user_id(token: str, configured: str) -> str:
    """Bot-account user id, validated against the token's ``sub`` claim.

    The WS session authenticates with the access token, so the backend binds
    the session to the token's ``sub`` — that IS the bot's user id for this
    session. Unlike ``owner_user_id`` (explicit config wins over the ``oid``
    claim), a configured user_id that disagrees with ``sub`` is always wrong
    for the session this token creates, and it silently breaks self-echo
    detection: with the OWNER's id here, every owner message is dropped as the
    bot's own echo (2026-07-02 production incident — a provisioner wrote the
    owner id into ``extra.user_id``). Token wins; the mismatch is logged.

    Also derives user_id from ``sub`` when nothing is configured, mirroring
    the ``aid``/``oid`` fallbacks, so a provisioner that injects only
    CLAWCHAT_TOKEN still passes the ``_has_connect_credentials`` gate.
    """
    token_sub = _jwt_claim(token, "sub")
    if not token_sub:
        return configured
    if configured and configured != token_sub:
        logger.warning(
            "clawchat user_id mismatch: configured %r does not equal the access "
            "token's sub claim %r; using the token value. A misconfigured "
            "user_id (e.g. the owner's id) breaks self-echo detection and "
            "mention gating — fix CLAWCHAT_USER_ID / extra.user_id.",
            configured,
            token_sub,
        )
    return token_sub


def _jwt_exp(token: str) -> int | float | None:
    """Decode the access token's ``exp`` claim (epoch seconds).

    Returns ``None`` when the token is empty / malformed / has no numeric
    ``exp`` — callers fall back to ``activated_at + 24h`` (spec A.0). No expiry
    column is persisted: the value is derived from the live token on each load.
    """
    if not isinstance(token, str) or not token:
        return None
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if type(exp) not in (int, float):
        return None
    try:
        return exp if math.isfinite(exp) else None
    except OverflowError:
        return None


def _jwt_iat(token: str) -> int | float | None:
    """Decode the access token's ``iat`` claim (epoch seconds) or ``None``."""
    if not isinstance(token, str) or not token:
        return None
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    iat = data.get("iat")
    if type(iat) not in (int, float):
        return None
    try:
        return iat if math.isfinite(iat) else None
    except OverflowError:
        return None


def _read_group_mode(value: Any) -> str:
    return "mention" if value == "mention" else "all"


def _read_tool_grants(value: Any) -> str:
    # Hermes' YAML 1.1 reader turns unquoted on/off into True/False.
    return "off" if value is False or (isinstance(value, str) and value.strip().lower() == "off") else "on"


def tool_grants() -> str:
    """Read the optional on/off switch from this profile's config.yaml extra."""
    try:
        from clawchat_gateway.memory_scope import _config_extra

        return _read_tool_grants((_config_extra() or {}).get(TOOL_GRANTS_CONFIG_KEY))
    except Exception:  # noqa: BLE001 - same fallback as the other optional switches
        return "on"


def public_tools_override() -> frozenset[str] | None:
    """Read the same profile extra live, including edits made during a turn."""
    try:
        from clawchat_gateway.memory_scope import _config_extra
        from clawchat_gateway.tool_capabilities import PUBLIC_TOOLS_CONFIG_KEY, get_public_tools_override
        return get_public_tools_override((_config_extra() or {}).get(PUBLIC_TOOLS_CONFIG_KEY), logger)
    except Exception:  # noqa: BLE001 - an unreadable override adds no public tools
        return None


def _read_group_command_mode(value: Any) -> str:
    return value if value in {"owner", "all", "off"} else "owner"


def _read_optional_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return None


def _read_group_sessions_per_user(value: Any) -> bool:
    # One Hermes session per group is the default. ``true`` (one session per
    # group *speaker*) is no longer offered, but an existing config that sets
    # it explicitly keeps working; see warn_if_group_sessions_per_user_set.
    parsed = _read_optional_bool(value)
    return False if parsed is None else parsed


def operator_clawchat_extra() -> Optional[dict[str, Any]]:
    """``platforms.clawchat.extra`` exactly as written in config.yaml, or None.

    Needed where the runtime ``PlatformConfig.extra`` cannot tell an operator's
    value from one the host filled in. Every supported Hermes (v0.12.0 through
    v0.21.x) runs ``config.extra.setdefault("group_sessions_per_user",
    self.config.group_sessions_per_user)`` before building an adapter, and that
    host setting defaults to true, so the key is always in the runtime extra.
    ``read_raw_config`` reads the served profile's config.yaml as-is (no
    defaults merged); a multiplexing gateway builds each profile's adapter under
    that profile's home override. None when the host config cannot be read.
    """
    try:
        from hermes_cli.config import read_raw_config

        raw = read_raw_config() or {}
    except Exception:  # noqa: BLE001 - standalone use, or an unreadable config
        return None
    platforms = raw.get("platforms") if isinstance(raw, dict) else None
    block = platforms.get("clawchat") if isinstance(platforms, dict) else None
    extra = block.get("extra") if isinstance(block, dict) else None
    return extra if isinstance(extra, dict) else {}


_GROUP_SESSIONS_PER_USER_WARNED = False


def warn_if_group_sessions_per_user_set(config: "ClawChatConfig") -> None:
    """Log once per process when a config still opts into per-speaker groups."""
    global _GROUP_SESSIONS_PER_USER_WARNED
    if _GROUP_SESSIONS_PER_USER_WARNED:
        return
    scopes = ["platforms.clawchat.extra"] if config.group_sessions_per_user else []
    scopes += [
        f"groups[{chat_id!r}]"
        for chat_id, group in config.groups.items()
        if group.get("group_sessions_per_user") is True
    ]
    if not scopes:
        return
    _GROUP_SESSIONS_PER_USER_WARNED = True
    logger.warning(
        "clawchat: group_sessions_per_user=true is deprecated (set in %s). It is still "
        "honoured, so those groups keep one Hermes session per speaker; remove the key to "
        "give each group one shared session, the default.",
        ", ".join(scopes),
    )


def _read_positive_float(value: Any, default: float) -> float:
    """Coerce a user-supplied duration, never raising.

    Unlike most `extra.*` values, this one previously went through a bare
    ``float()`` call with no try/except, so an empty YAML value (``None``) or
    a typo (``"abc"``, ``""``) raised and took down the whole
    `from_platform_config` call — not just this one tuning knob. Fall back to
    ``default`` on any coercion failure, and also on `0`/negative input: there
    is no documented "disable the TTL" sentinel, and silently accepting a
    non-positive value would suppress typing after the very first frame.
    """
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return default
    return parsed


def _read_media_limit(value: Any, default: int | float) -> int | float:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value) if isinstance(default, int) else float(value)
        return parsed if parsed > 0 and math.isfinite(parsed) else default
    except (TypeError, ValueError, OverflowError):
        return default


# Session / note keys, named and valued as in the other ClawChat agent channels
# (hyphenated, read from platforms.clawchat.extra). The factory value and the
# safe range live only here: an out-of-range value is clamped to the nearest
# bound, an unparsable one falls back to the factory value. Every key in this
# table has a reader; keys from the shared set that this host has no use for
# are deliberately absent (docs/configuration.md lists them).
#   extra key -> (ClawChatConfig field, factory, minimum, maximum)
SESSION_INT_KEYS: dict[str, tuple[str, int, int, int]] = {
    "note-cap-user": ("note_cap_user", 1500, 300, 6000),
    "note-cap-group": ("note_cap_group", 2000, 300, 8000),
    "note-cap-turn": ("note_cap_turn", 4000, 1000, 16000),
    "rebuild-recent-messages": ("rebuild_recent_messages", 20, 5, 100),
    "rebuild-recent-chars": ("rebuild_recent_chars", 4000, 1000, 32000),
    "delta-budget-chars": ("delta_budget_chars", 8000, 2000, 32000),
    "session-cap-tokens": ("session_cap_tokens", 150000, 50000, 1000000),
    "sediment-margin-tokens": ("sediment_margin_tokens", 10000, 2000, 50000),
}
#   extra key -> (ClawChatConfig field, factory); values on/off (or true/false).
SESSION_BOOL_KEYS: dict[str, tuple[str, bool]] = {
    "sediment-on-compact": ("sediment_on_compact", True),
    "sediment-on-reset": ("sediment_on_reset", True),
}


def _read_clamped_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(str(value).strip()) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _read_session_keys(extra: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for key, (field_name, default, minimum, maximum) in SESSION_INT_KEYS.items():
        values[field_name] = _read_clamped_int(
            _get_config_value(extra, key, default), default, minimum, maximum
        )
    for key, (field_name, default) in SESSION_BOOL_KEYS.items():
        parsed = _read_optional_bool(_get_config_value(extra, key, default))
        values[field_name] = default if parsed is None else parsed
    return values


# Conversation-local history maintenance settings.
HISTORY_INT_KEYS = {
    "history-summary-max-tokens": ("history_summary_max_tokens", 4000, 1000, 32000),
    "history-budget-dm": ("history_budget_dm", 25000, 5000, 200000),
    "history-budget-group": ("history_budget_group", 15000, 5000, 200000),
    "keep-recent-turns": ("keep_recent_turns", 8, 1, 50),
}
HISTORY_SPAN_KEYS = {
    "recent-window": ("recent_window", timedelta(days=3), False),
    "idle-reset-dm": ("idle_reset_dm", timedelta(hours=24), True),
    "idle-reset-group": ("idle_reset_group", timedelta(hours=6), True),
}
HISTORY_KEYS = frozenset((*HISTORY_INT_KEYS, *HISTORY_SPAN_KEYS, "budget-compaction"))


def _parse_history_duration(raw: Any) -> timedelta | None:
    """Dart _parseDuration grammar and rounding to the nearest whole minute."""
    text = re.sub(r"\s", "", str(raw).strip().lower())
    match = re.fullmatch(
        r"([0-9]+(?:\.[0-9]+)?)(m|min|mins|minutes?|分钟|分|h|hr|hrs|hours?|小时|时|d|days?|天)",
        text,
    )
    if match is None:
        return None
    amount = float(match[1])
    unit = match[2]
    if unit in {"m", "min", "mins", "minute", "minutes", "分钟", "分"}:
        multiplier = 1
    elif unit in {"h", "hr", "hrs", "hour", "hours", "小时", "时"}:
        multiplier = 60
    else:
        multiplier = 1440
    # Use the same double arithmetic as Dart, rounding halves away from zero.
    # Cap before constructing timedelta so even a very large valid span clamps.
    minutes = min(amount * multiplier, 30 * 24 * 60 + 1)
    whole = math.floor(minutes)
    return timedelta(minutes=whole + (minutes - whole >= 0.5))


def _read_history_value(key: str, value: Any) -> Any:
    bad = False
    clamped = False
    if key in HISTORY_INT_KEYS:
        _, default, minimum, maximum = HISTORY_INT_KEYS[key]
        try:
            if isinstance(value, bool) or not re.fullmatch(r"[+-]?[0-9]+", str(value).strip()):
                raise ValueError
            parsed = int(str(value).strip())
        except (ValueError, TypeError):
            bad, parsed = True, default
        result = max(minimum, min(maximum, parsed))
        clamped = result != parsed
    elif key in HISTORY_SPAN_KEYS:
        _, default, allow_off = HISTORY_SPAN_KEYS[key]
        if allow_off and (value is False or isinstance(value, str) and value.strip().lower() == "off"):
            return None
        parsed = _parse_history_duration(value)
        if parsed is None:
            bad, parsed = True, default
        result = max(timedelta(hours=1), min(timedelta(days=30), parsed))
        clamped = result != parsed
    else:
        parsed = _read_optional_bool(value)
        bad = parsed is None
        result = True if bad else parsed
    if bad or clamped:
        effective = (f"{int(result.total_seconds())}s" if isinstance(result, timedelta)
                     else "on" if result is True else "off" if result is False else str(result))
        logger.warning("clawchat history setting %s %s; using %s", key,
                       "invalid" if bad else "clamped", effective)
    return result


def _read_history_keys(extra: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for key, (name, default, *_) in (*HISTORY_INT_KEYS.items(), *HISTORY_SPAN_KEYS.items()):
        result[name] = _read_history_value(key, extra[key]) if key in extra else default
    result["budget_compaction"] = (
        _read_history_value("budget-compaction", extra["budget-compaction"])
        if "budget-compaction" in extra else True
    )
    return result


def _read_chats(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        return {}
    return {chat_id: {key: raw[key] for key in HISTORY_KEYS if key in raw}
            for chat_id, raw in value.items()
            if isinstance(chat_id, str) and chat_id and isinstance(raw, dict)}


@dataclass(frozen=True)
class HistorySettings:
    history_summary_max_tokens: int
    recent_window: timedelta
    history_budget_dm: int
    history_budget_group: int
    keep_recent_turns: int
    idle_reset_dm: timedelta | None
    idle_reset_group: timedelta | None
    budget_compaction: bool
    history_budget_tokens: int
    idle_reset: timedelta | None


def effective_history_settings(
    config: "ClawChatConfig", chat_id: str, is_group: bool,
) -> HistorySettings:
    values = {key: getattr(config, key) for key in _read_history_keys({})}
    conversations = config.groups if is_group else config.chats
    # Match the established group wildcard convention; a DM override is exact.
    scopes = ([conversations.get("*", {}), conversations.get(chat_id, {})]
              if is_group else [conversations.get(chat_id, {})])
    for scope in scopes:
        for key in HISTORY_KEYS:
            if key in scope:
                values[key.replace("-", "_")] = _read_history_value(key, scope[key])
    return HistorySettings(
        **values,
        history_budget_tokens=values["history_budget_group" if is_group else "history_budget_dm"],
        idle_reset=values["idle_reset_group" if is_group else "idle_reset_dm"],
    )


def _read_groups(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        return {}
    groups: dict[str, dict[str, Any]] = {}
    for chat_id, raw_group in value.items():
        if not isinstance(chat_id, str) or not chat_id:
            continue
        group = raw_group if isinstance(raw_group, dict) else {}
        parsed_group: dict[str, Any] = {}
        parsed_group.update({key: group[key] for key in HISTORY_KEYS if key in group})
        if "group_mode" in group:
            parsed_group["group_mode"] = _read_group_mode(group.get("group_mode"))
        if "group_command_mode" in group:
            parsed_group["group_command_mode"] = _read_group_command_mode(
                group.get("group_command_mode")
            )
        if "group_sessions_per_user" in group:
            parsed = _read_optional_bool(group.get("group_sessions_per_user"))
            if parsed is not None:
                parsed_group["group_sessions_per_user"] = parsed
        groups[chat_id] = parsed_group
    return groups


_REPLY_TO_MODES = frozenset({"off", "first", "all"})


def _normalize_reply_to_mode(value: Any, *, source: str) -> str:
    if value is None:
        return "first"
    if value is False:
        return "off"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _REPLY_TO_MODES:
            return normalized
    logger.warning(
        "clawchat %s reply_to_mode %r is invalid (expected off, first, or all); using first",
        source,
        value,
    )
    return "first"


def _is_valid_reply_to_mode(value: Any) -> bool:
    if value is False:
        return True
    return isinstance(value, str) and value.strip().lower() in _REPLY_TO_MODES


def _reply_to_mode(platform_config: Any, extra: dict[str, Any]) -> str:
    env = _get_env("CLAWCHAT_REPLY_TO_MODE")
    if env:
        return _normalize_reply_to_mode(env, source="env")
    top_raw = getattr(platform_config, "reply_to_mode", None)
    if top_raw is not None:
        top_mode = _normalize_reply_to_mode(top_raw, source="config")
        # An invalid top-level value already warned "using first"; honor that.
        # A valid "first" is the host default, so extra may still override it.
        if top_mode in {"off", "all"} or not _is_valid_reply_to_mode(top_raw):
            return top_mode
    if isinstance(extra, dict) and "reply_to_mode" in extra:
        return _normalize_reply_to_mode(extra.get("reply_to_mode"), source="config")
    return "first"


def _reply_to_agents(extra: dict[str, Any]) -> bool:
    value = extra.get("reply_to_agents", False)
    if not isinstance(value, bool):
        logger.warning("clawchat config reply_to_agents must be a bool; disabling")
        value = False
    env = _get_env("CLAWCHAT_REPLY_TO_AGENTS")
    if env:
        parsed = _read_optional_bool(env)
        if parsed is None:
            logger.warning("clawchat env reply_to_agents is invalid; disabling")
            return False
        return parsed
    return value


def _reliable_delivery_v2(extra: dict[str, Any]) -> bool:
    value = extra.get("reliable_delivery_v2")
    if value is None:
        value = True  # default on; explicit false (YAML or env) opts out
    elif not isinstance(value, bool):
        logger.warning("clawchat config reliable_delivery_v2 must be a bool; disabling")
        value = False
    env = _get_env("CLAWCHAT_RELIABLE_DELIVERY_V2")
    if env:
        normalized = env.lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
        logger.warning("clawchat env reliable_delivery_v2 is invalid; disabling")
        return False
    return value


@dataclass(frozen=True)
class ClawChatConfig:
    websocket_url: str
    base_url: str = ""
    media_base_url: str = ""
    token: str = ""
    refresh_token: str = ""
    user_id: str = ""
    agent_id: str = ""
    owner_user_id: str = ""
    memory_root: str = ""
    group_mode: str = "all"
    reply_to_agents: bool = False
    reply_to_mode: str = "first"
    group_command_mode: str = "owner"
    group_sessions_per_user: bool = False
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    reconnect_initial_delay_ms: int = 500
    reconnect_max_delay_ms: int = 15000
    reconnect_jitter_ratio: float = 0.3
    reconnect_max_retries: float = float("inf")
    heartbeat_interval_ms: int = 20000
    heartbeat_timeout_ms: int = 10000
    ack_timeout_ms: int = 15000
    ack_auto_resend_on_timeout: bool = False
    reliable_delivery_v2: bool = True
    media_local_roots: tuple[str, ...] = field(default_factory=tuple)
    media_download_dir: str = "/tmp/clawchat-media"
    media_allow_http: bool = False
    media_allow_private_network: bool = False
    media_proxy_mode: str = DEFAULT_MEDIA_PROXY_MODE
    media_max_bytes: int = 104857600
    media_download_timeout_seconds: float = 30.0
    media_download_deadline_seconds: float = 300.0
    enable_rich_interactions: bool = False
    # Experimental: relay host reply streaming as Protocol-v2 §8 frames.
    stream_replies: bool = False
    runtime_status_messages: bool = False
    awareness_note: bool = False
    friend_greeting: bool = True
    tool_grants: str = "on"
    typing_max_continuous_seconds: float = 900.0
    liveware_sample: bool = True
    note_cap_user: int = 1500
    note_cap_group: int = 2000
    note_cap_turn: int = 4000
    rebuild_recent_messages: int = 20
    rebuild_recent_chars: int = 4000
    delta_budget_chars: int = 8000
    session_cap_tokens: int = 150000
    sediment_margin_tokens: int = 10000
    sediment_on_compact: bool = True
    sediment_on_reset: bool = True
    interrupted_turn_notice: bool = True
    history_summary_max_tokens: int = HISTORY_INT_KEYS["history-summary-max-tokens"][1]
    recent_window: timedelta = HISTORY_SPAN_KEYS["recent-window"][1]
    history_budget_dm: int = HISTORY_INT_KEYS["history-budget-dm"][1]
    history_budget_group: int = HISTORY_INT_KEYS["history-budget-group"][1]
    keep_recent_turns: int = HISTORY_INT_KEYS["keep-recent-turns"][1]
    idle_reset_dm: timedelta | None = HISTORY_SPAN_KEYS["idle-reset-dm"][1]
    idle_reset_group: timedelta | None = HISTORY_SPAN_KEYS["idle-reset-group"][1]
    budget_compaction: bool = True
    history_sources: dict[str, str] = field(default_factory=dict)
    chats: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_platform_config(
        cls, platform_config: Any, operator_extra: Optional[dict[str, Any]] = None,
        *, read_only: bool = False,
    ) -> "ClawChatConfig":
        """Build from the host's platform config.

        ``operator_extra`` is ``platforms.clawchat.extra`` as written in
        config.yaml (see ``operator_clawchat_extra``). The top-level
        ``group_sessions_per_user`` is read only from it, never from the runtime
        extra, where the host always fills it in; without it, groups share one
        session (per-group overrides under ``groups`` still apply).
        ``read_only`` inspects existing storage without creating or migrating it.
        """
        extra = getattr(platform_config, "extra", None) or {}
        media_roots_env = _get_env("CLAWCHAT_MEDIA_LOCAL_ROOTS")
        media_local_roots = (
            tuple(p.strip() for p in media_roots_env.split(os.pathsep) if p.strip())
            if media_roots_env
            else _get_config_value(extra, "media_local_roots", ())
        )
        # Backward compat: old configs stored the token under extra.token /
        # extra.refresh_token. The activation flow now keeps tokens out of
        # config.yaml (env/.env/SQLite only), but a config written by an older
        # plugin must still boot — fall back to extra when env is empty.
        token = _get_env("CLAWCHAT_TOKEN") or _get_config_value(extra, "token", "")
        refresh_token = _get_env("CLAWCHAT_REFRESH_TOKEN") or _get_config_value(extra, "refresh_token", "")
        from clawchat_gateway.storage import get_clawchat_store, refresh_token_fingerprint

        rejected = None
        try:
            rejected = get_clawchat_store().get_revoked_refresh_fingerprint(
                platform="hermes", account_id="default",
                **({"read_only": True} if read_only else {}),
            )
        except Exception:  # noqa: BLE001
            logger.warning("clawchat revoked-refresh guard read failed; using existing credentials")
        if rejected and (
            not refresh_token or not refresh_token.strip()
            or refresh_token_fingerprint(refresh_token) == rejected
        ):
            token = refresh_token = ""
        return cls(
            websocket_url=_get_env("CLAWCHAT_WEBSOCKET_URL", "CLAWCHAT_WS_URL")
            or _get_config_value(extra, "websocket_url", "")
            or DEFAULT_WEBSOCKET_URL,
            base_url=_get_env("CLAWCHAT_BASE_URL")
            or _get_config_value(extra, "base_url", "")
            or DEFAULT_BASE_URL,
            media_base_url=_get_env("CLAWCHAT_MEDIA_BASE_URL")
            or _get_config_value(extra, "media_base_url", ""),
            token=token,
            refresh_token=refresh_token,
            user_id=_resolve_user_id(
                token,
                _get_env("CLAWCHAT_USER_ID") or _get_config_value(extra, "user_id", ""),
            ),
            # Token ``aid`` before extra: the token is resolved per profile,
            # while ``extra`` handed in by a multi-profile host can be another
            # profile's (it is only a fallback for tokens without ``aid``).
            agent_id=_get_env("CLAWCHAT_AGENT_ID")
            or _jwt_claim(token, "aid")
            or _get_config_value(extra, "agent_id", ""),
            owner_user_id=_get_env("CLAWCHAT_OWNER_USER_ID")
            or _get_config_value(extra, "owner_user_id", "")
            or _jwt_claim(token, "oid"),
            memory_root=_resolve_memory_root(),
            group_mode=_read_group_mode(
                _get_env("CLAWCHAT_GROUP_MODE")
                or _get_config_value(extra, "group_mode", "all")
            ),
            reply_to_agents=_reply_to_agents(extra),
            reply_to_mode=_reply_to_mode(platform_config, extra),
            group_command_mode=_read_group_command_mode(
                _get_env("CLAWCHAT_GROUP_COMMAND_MODE")
                or _get_config_value(extra, "group_command_mode", "owner")
            ),
            group_sessions_per_user=_read_group_sessions_per_user(
                _get_config_value(operator_extra or {}, "group_sessions_per_user", False)
            ),
            groups=_read_groups(_get_config_value(extra, "groups", {})),
            tool_grants=_read_tool_grants(_get_config_value(extra, TOOL_GRANTS_CONFIG_KEY)),
            reconnect_initial_delay_ms=_get_config_value(
                extra, "reconnect_initial_delay_ms", 500
            ),
            reconnect_max_delay_ms=_get_config_value(
                extra, "reconnect_max_delay_ms", 15000
            ),
            reconnect_jitter_ratio=_get_config_value(
                extra, "reconnect_jitter_ratio", 0.3
            ),
            reconnect_max_retries=_get_config_value(
                extra, "reconnect_max_retries", float("inf")
            ),
            heartbeat_interval_ms=_get_config_value(
                extra, "heartbeat_interval_ms", 20000
            ),
            heartbeat_timeout_ms=_get_config_value(
                extra, "heartbeat_timeout_ms", 10000
            ),
            ack_timeout_ms=_get_config_value(extra, "ack_timeout_ms", 15000),
            reliable_delivery_v2=_reliable_delivery_v2(extra),
            ack_auto_resend_on_timeout=_get_config_value(
                extra, "ack_auto_resend_on_timeout", False
            ),
            media_local_roots=tuple(media_local_roots),
            media_download_dir=_get_config_value(
                extra, "media_download_dir", "/tmp/clawchat-media"
            ),
            media_allow_http=_read_optional_bool(
                _get_env("CLAWCHAT_MEDIA_ALLOW_HTTP")
                or _get_config_value(extra, "media_allow_http", False)
            ) is True,
            media_allow_private_network=_read_optional_bool(
                _get_env("CLAWCHAT_MEDIA_ALLOW_PRIVATE_NETWORK")
                or _get_config_value(extra, "media_allow_private_network", False)
            ) is True,
            media_proxy_mode=_read_media_proxy_mode(
                _get_env("CLAWCHAT_MEDIA_PROXY_MODE")
                or _get_config_value(extra, "media_proxy_mode", DEFAULT_MEDIA_PROXY_MODE)
            ),
            media_max_bytes=_read_media_limit(
                _get_env("CLAWCHAT_MEDIA_MAX_BYTES")
                or _get_config_value(extra, "media_max_bytes", 104857600), 104857600,
            ),
            media_download_timeout_seconds=_read_media_limit(
                _get_env("CLAWCHAT_MEDIA_DOWNLOAD_TIMEOUT_SECONDS")
                or _get_config_value(extra, "media_download_timeout_seconds", 30.0), 30.0,
            ),
            media_download_deadline_seconds=_read_media_limit(
                _get_env("CLAWCHAT_MEDIA_DOWNLOAD_DEADLINE_SECONDS")
                or _get_config_value(extra, "media_download_deadline_seconds", 300.0), 300.0,
            ),
            enable_rich_interactions=bool(
                _get_config_value(
                    extra,
                    "enable_rich_interactions",
                    False,
                )
            ),
            stream_replies=_read_optional_bool(
                _get_config_value(extra, "stream_replies", False)
            )
            is True,
            awareness_note=bool(
                _get_config_value(
                    extra,
                    "awareness_note",
                    False,
                )
            ),
            friend_greeting=bool(
                _get_config_value(
                    extra,
                    "friend_greeting",
                    True,
                )
            ),
            typing_max_continuous_seconds=_read_positive_float(
                _get_config_value(
                    extra,
                    "typing_max_continuous_seconds",
                    900.0,
                ),
                900.0,
            ),
            liveware_sample=bool(
                _get_config_value(
                    extra,
                    "liveware_sample",
                    True,
                )
            ),
            runtime_status_messages=_read_optional_bool(
                _get_config_value(extra, "runtime_status_messages", False)
            )
            is True,
            **_read_session_keys(extra if isinstance(extra, dict) else {}),
            interrupted_turn_notice=_read_optional_bool(
                _get_config_value(extra, "interrupted-turn-notice", True)) is not False,
            **_read_history_keys(extra if isinstance(extra, dict) else {}),
            history_sources={key: "account" if key in extra else "factory" for key in HISTORY_KEYS}
            if isinstance(extra, dict) else {},
            chats=_read_chats(_get_config_value(extra, "chats", {})),
        )


def effective_group_mode(config: ClawChatConfig, chat_id: str) -> str:
    exact = config.groups.get(chat_id)
    if exact is not None and "group_mode" in exact:
        return _read_group_mode(exact.get("group_mode"))
    wildcard = config.groups.get("*")
    if wildcard is not None and "group_mode" in wildcard:
        return _read_group_mode(wildcard.get("group_mode"))
    return _read_group_mode(config.group_mode)


def effective_group_command_mode(config: ClawChatConfig, chat_id: str) -> str:
    exact = config.groups.get(chat_id)
    if exact is not None and "group_command_mode" in exact:
        return _read_group_command_mode(exact.get("group_command_mode"))
    wildcard = config.groups.get("*")
    if wildcard is not None and "group_command_mode" in wildcard:
        return _read_group_command_mode(wildcard.get("group_command_mode"))
    return _read_group_command_mode(config.group_command_mode)


def effective_group_sessions_per_user(config: ClawChatConfig, chat_id: str) -> bool:
    exact = config.groups.get(chat_id)
    if exact is not None and "group_sessions_per_user" in exact:
        return bool(exact.get("group_sessions_per_user"))
    wildcard = config.groups.get("*")
    if wildcard is not None and "group_sessions_per_user" in wildcard:
        return bool(wildcard.get("group_sessions_per_user"))
    return bool(config.group_sessions_per_user)
