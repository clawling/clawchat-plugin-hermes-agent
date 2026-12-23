"""Gateway-published local database status file and read-only CLI probe."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from clawchat_gateway.atomic_file import atomic_write_text

logger = logging.getLogger(__name__)

_DEFAULT_DB_FILENAME = "clawchat.sqlite"
_CLAWCHAT_DIRNAME = "clawchat"
# Only values this module can have written are echoed by the CLI.
_REASON = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}(?:/SQLITE_[A-Z0-9_]{1,40})?")
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")


def format_db_error_reason(exc: BaseException) -> str:
    """Return a path- and message-free error classification for SQLite / OS failures."""
    name = type(exc).__name__
    sqlite_name = getattr(exc, "sqlite_errorname", None)
    if isinstance(sqlite_name, str) and sqlite_name:
        return f"{name}/{sqlite_name}"
    return name


def database_status_path(db_path: Path | str) -> Path:
    """Return the sidecar status file path beside the configured SQLite file."""
    target = Path(db_path)
    return target.with_name(f"{target.name}.status.json")


def write_database_status(
    db_path: Path | str,
    *,
    reason: str,
    failed_at: str,
    pid: int | None = None,
) -> bool:
    """Atomically publish the gateway's unavailable-database status record."""
    status_path = database_status_path(db_path)
    payload = {
        "state": "unavailable",
        "reason": reason,
        "failed_at": failed_at,
        "pid": os.getpid() if pid is None else pid,
    }
    try:
        atomic_write_text(
            status_path,
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — status publication must not disrupt the gateway
        logger.debug(
            "clawchat database status write failed reason=%s",
            format_db_error_reason(exc),
        )
        return False


def clear_database_status(db_path: Path | str) -> bool:
    """Remove the gateway's unavailable-database status file when the DB is healthy."""
    status_path = database_status_path(db_path)
    try:
        status_path.unlink(missing_ok=True)
        return True
    except Exception as exc:  # noqa: BLE001 — status cleanup must not disrupt the gateway
        logger.debug(
            "clawchat database status clear failed reason=%s",
            format_db_error_reason(exc),
        )
        return False


def _resolve_probe_db_path(configured: Path) -> Path:
    if (
        not configured.exists()
        and configured.name == _DEFAULT_DB_FILENAME
        and configured.parent.name == _CLAWCHAT_DIRNAME
    ):
        legacy = configured.parent.parent / _DEFAULT_DB_FILENAME
        if legacy.exists():
            return legacy
    return configured


def read_database_status(
    db_path: Path | str, *, expected_versions: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Inspect local SQLite health strictly read-only without creating files or directories."""
    configured = Path(db_path)
    status_path = database_status_path(configured)
    try:
        raw = status_path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        raw = None
    except (OSError, UnicodeError):
        return {
            "state": "unavailable",
            "source": "gateway",
            "reason": "unreadable status record",
        }

    if raw is not None:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if (
            isinstance(data, dict)
            and data.get("state") == "unavailable"
            and isinstance(data.get("reason"), str)
            and _REASON.fullmatch(data["reason"])
            and isinstance(data.get("failed_at"), str)
            and _TIMESTAMP.fullmatch(data["failed_at"])
        ):
            return {
                "state": "unavailable",
                "source": "gateway",
                "reason": data["reason"],
                "failed_at": data["failed_at"],
            }
        return {
            "state": "unavailable",
            "source": "gateway",
            "reason": "unreadable status record",
        }

    try:
        probe_path = _resolve_probe_db_path(configured)
        exists = probe_path.exists()
    except OSError as exc:
        return {
            "state": "unavailable",
            "source": "probe",
            "reason": format_db_error_reason(exc),
        }

    if not exists:
        # Nothing here yet, and the gateway could neither create it nor say so.
        existing = next((p for p in probe_path.absolute().parents if p.exists()), None)
        if existing is not None and not os.access(existing, os.W_OK):
            return {"state": "unavailable", "source": "probe", "reason": "not writable"}
        return {"state": "not_created", "source": "probe"}

    try:
        uri = probe_path.expanduser().resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            applied = {int(version) for (version,) in conn.execute("SELECT version FROM schema_migrations")}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return {
            "state": "unavailable",
            "source": "probe",
            "reason": format_db_error_reason(exc),
        }

    if not os.access(probe_path, os.W_OK) or not os.access(probe_path.parent, os.W_OK):
        return {
            "state": "unavailable",
            "source": "probe",
            "reason": "not writable",
        }

    if not expected_versions <= applied:
        # Normal between an upgrade and the next gateway start; otherwise the
        # gateway could neither finish initialization nor record why.
        return {"state": "pending_migrations", "source": "probe"}

    return {"state": "ok", "source": "probe"}
