"""Resolve and keep up to date the liveware CLI for the ClawChat Hermes plugin.

The plugin follows the CLI publisher's latest release instead of shipping a
pinned version. At startup, and every 24 hours after that, a background check
reads ``version.txt`` from the release CDN, takes this platform's digest from
the same release's ``SHA256SUMS``, downloads and verifies the binary into
``<HERMES_HOME>/clawchat/liveware/<version>/`` and then switches
``current.json`` to it. Contract and trust model: ``docs/liveware-sample.md``
("CLI verification").
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from pathlib import Path

from clawchat_gateway import atomic_file
from clawchat_gateway.api_client import redact_display_text

logger = logging.getLogger(__name__)

LIVEWARE_BASE_URL = "https://media.clawling.chat/liveware/"
_LIVEWARE_HOST = "media.clawling.chat"
# Operator override: pin one release (``v<major>.<minor>.<patch>``). Unset by
# default; a pinned version may be older than the cached one.
LIVEWARE_CLI_VERSION_ENV = "CLAWCHAT_LIVEWARE_CLI_VERSION"
CURRENT_FILE = "current.json"
_VERSION_RE = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)", re.ASCII)
_SUMS_LINE_RE = re.compile(r"([0-9a-fA-F]{64}) [ *](.+)", re.ASCII)
_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
# Only names this module creates: ``tempfile.mkstemp`` downloads and
# ``atomic_file`` staging files for the flat binary and ``current.json``.
_TEMP_NAME_RE = re.compile(
    r"tmp[a-z0-9_]{8}|\.(?:liveware(?:\.exe)?|current\.json)\.[a-z0-9_]{8}\.tmp", re.ASCII)
_META_TIMEOUT = 10.0
_VERSION_MAX_BYTES = 1024
_SUMS_MAX_BYTES = 64 * 1024
_MAX_REDIRECTS = 3
_RECHECK_INTERVAL = 24 * 60 * 60.0
_DOWNLOAD_TIMEOUT = 60
_DOWNLOAD_DEADLINE = 240.0
_DOWNLOAD_MAX_BYTES = 64 * 1024 * 1024
_DOWNLOAD_RETRY_DELAY = 2.0
# Two metadata fetches (each up to two attempts) plus the binary download.
_INSTALL_LOCK_TIMEOUT = _DOWNLOAD_DEADLINE + 4 * _META_TIMEOUT + 30.0
_verified: tuple[object, ...] | None = None
_install_lock = threading.Lock()
# A non-default User-Agent is required: the CDN (Cloudflare) returns 403 for the
# stdlib default "Python-urllib/x.y" UA, so requests must identify themselves.
_USER_AGENT = "clawchat-liveware-installer"

_started_lock = threading.Lock()
_started = False
# Set only by tests: ends the 24-hour recheck loop.
_stop_event = threading.Event()


def _hermes_home() -> Path:
    """Process-wide ON PURPOSE — do NOT route this through the scoped resolver.

    This is a host-level binary CACHE. One background thread per process
    (``ensure_liveware_cli_background``) checks it at startup and every 24
    hours, so under a multiplexing gateway a per-profile path would send every
    named profile looking for a binary only the default profile's home ever
    received. Sharing one copy is the intent;
    nothing per-profile or mutable lives here.
    """
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def liveware_dir() -> Path:
    """Cache root: <HERMES_HOME>/clawchat/liveware (``<version>/`` + current.json)."""
    return _hermes_home() / "clawchat" / "liveware"


def liveware_account_name(agent_id: str | None) -> str | None:
    """The liveware CLI account that belongs to this ClawChat agent.

    The CLI keeps every login in one host-wide file (``~/.clawling/liveware.json``,
    under the OS home, not ``$HERMES_HOME``) keyed by account, and ``login``
    names the account after the token's ``aid`` claim, lowercased. Two Hermes
    profiles on one host are two agents sharing that file, and a command
    without ``--account`` runs as the DEFAULT account, i.e. whichever agent
    logged in first. So every CLI call names this agent's account explicitly.
    ``None`` when the agent id is unknown: the call then falls back to the
    CLI's default account, the pre-isolation behaviour.
    """
    value = (agent_id or "").strip().lower()
    return value or None


def liveware_account_args(account: str | None) -> list[str]:
    """``["--account", account]`` — appended to every ``liveware`` argv — or ``[]``."""
    return ["--account", account] if account else []


def liveware_binary_name(system: str | None = None) -> str:
    """Local filename for the downloaded binary; Windows needs a .exe suffix."""
    sys_name = (system or platform.system()).lower()
    return "liveware.exe" if sys_name == "windows" else "liveware"


def platform_assets(
    system: str | None = None, machine: str | None = None
) -> str | None:
    """Map host platform/arch to the liveware asset filename, or None."""
    sys_name = (system or platform.system()).lower()
    mach = (machine or platform.machine()).lower()
    os_name = (
        "darwin"
        if sys_name == "darwin"
        else "linux"
        if sys_name == "linux"
        else "windows"
        if sys_name == "windows"
        else None
    )
    arch = (
        "amd64"
        if mach in ("x86_64", "amd64")
        else "arm64"
        if mach in ("arm64", "aarch64")
        else None
    )
    if not os_name or not arch:
        return None
    if os_name == "windows":
        return f"liveware-windows-{arch}.exe"
    return f"liveware-{os_name}-{arch}"


def parse_version(text: str) -> str | None:
    """``v<major>.<minor>.<patch>`` with trailing whitespace dropped, else None."""
    value = text.rstrip()
    return value if _VERSION_RE.fullmatch(value) else None


def _version_key(version: str) -> tuple[int, int, int]:
    match = _VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError("not a liveware version")
    return int(match[1]), int(match[2]), int(match[3])


def parse_sha256sums(text: str, asset: str) -> str | None:
    """This asset's lowercase digest from ``SHA256SUMS``.

    Lines are ``<64 hex> <space|*><name>``; other lines are ignored. A missing
    entry, or two entries for the asset with different digests, means the
    release is unavailable for this platform.
    """
    found: str | None = None
    for line in text.splitlines():
        match = _SUMS_LINE_RE.fullmatch(line.rstrip())
        if match is None or match[2] != asset:
            continue
        digest = match[1].lower()
        if found is not None and found != digest:
            return None
        found = digest
    return found


def _version_binary(root: Path, version: str) -> Path:
    return root / version / liveware_binary_name()


def read_current(root: Path | None = None) -> dict[str, str] | None:
    """The validated ``current.json``; unreadable or malformed means not installed."""
    path = (root or liveware_dir()) / CURRENT_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    version, digest, checked = data.get("version"), data.get("sha256"), data.get("checkedAt")
    if (not isinstance(version, str) or _VERSION_RE.fullmatch(version) is None
            or not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None
            or not isinstance(checked, str)):
        return None
    return {"version": version, "sha256": digest, "checkedAt": checked}


def _write_current(root: Path, version: str, digest: str) -> None:
    checked = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    record = {"version": version, "sha256": digest,
              "checkedAt": checked.replace("+00:00", "Z")}
    atomic_file.atomic_write_text(root / CURRENT_FILE, json.dumps(record) + "\n", mode=0o600)


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verified_local(dest: Path, digest: str | None, *, cached: bool = True) -> bool:
    global _verified
    if not digest:
        return False
    try:
        info = dest.stat()
        if not dest.is_file() or (os.name != "nt" and not os.access(dest, os.X_OK)):
            return False
        # Inode / device / ctime too: an external same-size, same-mtime atomic
        # replacement must not hit the memoized verification.
        key = (str(dest), *_file_identity(info), digest)
        if cached and key == _verified:
            return True
        with dest.open("rb") as binary:
            actual = hashlib.file_digest(binary, "sha256").hexdigest()
        # Identity and content fields only: hashing itself may bump st_atime.
        if actual != digest or _file_identity(dest.stat()) != _file_identity(info):
            return False
        _verified = key
        return True
    except (OSError, UnicodeError):
        return False


def resolve_liveware_path() -> str | None:
    """PATH first; else the ``current.json`` binary, only after verification.

    Each call resolves afresh, so a switch made by the background check only
    affects CLI commands started after it; running commands keep their binary.
    """
    if shutil.which("liveware") is not None:
        return "liveware"
    root = liveware_dir()
    current = read_current(root)
    if current is None:
        return None
    local = _version_binary(root, current["version"])
    return str(local) if _verified_local(local, current["sha256"]) else None


def _allowed_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname == _LIVEWARE_HOST
            and port in (None, 443) and parts.username is None and parts.password is None)


class LivewareRedirectRefused(RuntimeError):
    """A redirect left HTTPS on the fixed liveware host."""


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = _MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Count every hop: the stdlib limits only distinct URLs (and repeats).
        hops = getattr(req, "_clawchat_redirect_hops", 0) + 1
        if not _allowed_url(newurl) or hops > _MAX_REDIRECTS:
            try:
                fp.close()
            except OSError:
                pass
            raise LivewareRedirectRefused(
                "liveware redirect to another origin refused" if hops <= _MAX_REDIRECTS
                else "liveware redirect limit exceeded")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new._clawchat_redirect_hops = hops
        return new


_opener = urllib.request.build_opener(_SameHostRedirect())


def _open(url: str, timeout: float):
    """Open a liveware CDN URL: HTTPS, fixed host, same-origin redirects only."""
    if not _allowed_url(url):
        raise LivewareRedirectRefused("liveware URL outside the fixed CDN origin")
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    response = _opener.open(request, timeout=timeout)
    final = getattr(response, "geturl", lambda: url)()
    if not _allowed_url(final):
        response.close()
        raise LivewareRedirectRefused("liveware redirect to another origin refused")
    return response


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    if isinstance(exc, (LivewareRedirectRefused, ValueError)):
        return False
    return isinstance(exc, (OSError, TimeoutError))


def _read_metadata(url: str, limit: int, deadline: float,
                   monotonic: Callable[[], float]) -> bytes:
    with _open(url, _META_TIMEOUT) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise urllib.error.HTTPError(url, status, "liveware metadata non-200 response",
                                         None, None)
        body = b""
        while True:
            if monotonic() >= deadline:
                raise TimeoutError("liveware metadata deadline exceeded")
            chunk = resp.read(limit + 1 - len(body))
            if not chunk:
                return body
            body += chunk
            if len(body) > limit:
                raise ValueError("liveware metadata exceeds size cap")


def _fetch_once(url: str, limit: int, monotonic: Callable[[], float]) -> bytes:
    """One metadata attempt, bounded by a total deadline.

    A response trickling bytes within the socket timeout could hold a read
    (and the install locks) far beyond the deadline, so the request runs on
    a worker and is abandoned at the deadline; its late result is ignored.
    """
    deadline = monotonic() + _META_TIMEOUT
    result: Future[bytes] = Future()

    def work() -> None:
        try:
            result.set_result(_read_metadata(url, limit, deadline, monotonic))
        except BaseException as exc:  # noqa: BLE001 - surfaced through the future
            result.set_exception(exc)
    threading.Thread(target=work, daemon=True, name="clawchat-liveware-metadata").start()
    try:
        return result.result(timeout=max(0.0, deadline - monotonic()))
    except FutureTimeout:
        if result.done():
            raise
        raise TimeoutError("liveware metadata deadline exceeded") from None


def _fetch_small(url: str, limit: int, *, sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> bytes:
    """GET a small metadata file: 10s per attempt, one retry on transient errors."""
    for attempt in range(2):
        try:
            return _fetch_once(url, limit, monotonic)
        except Exception as exc:
            if attempt or not _retryable(exc):
                raise
            sleep(_DOWNLOAD_RETRY_DELAY)
    raise AssertionError("unreachable")


def _lock_install_file(fd: int, *, release: bool = False) -> None:
    """Lock the shared cache with bounded, nonblocking OS lock attempts."""
    if os.name == "nt":
        import msvcrt
    else:
        import fcntl
    if release:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        return
    deadline = time.monotonic() + _INSTALL_LOCK_TIMEOUT
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("liveware install lock timed out")
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK,
                                 errno.EDEADLK}:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("liveware install lock timed out") from exc
            time.sleep(min(0.05, remaining))


def _stream_download(fd: int, url: str, expected: str, deadline: float,
                     timeout: float, cancelled: threading.Event,
                     monotonic: Callable[[], float], result: Future[None]) -> None:
    try:
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "wb") as stream:
            with _open(url, timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    raise RuntimeError("liveware download non-200 response")
                while True:
                    if cancelled.is_set() or monotonic() >= deadline:
                        raise TimeoutError("liveware download deadline exceeded")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > _DOWNLOAD_MAX_BYTES:
                        raise RuntimeError("liveware download exceeds size cap")
                    digest.update(chunk)
                    stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        if not size:
            raise RuntimeError("liveware download empty body")
        actual = digest.hexdigest()
        if actual != expected:
            logger.warning("ClawChat: liveware digest mismatch asset=%s expected=%s actual=%s",
                           url.rsplit("/", 1)[-1], expected, actual)
            raise RuntimeError("liveware download digest mismatch")
        if cancelled.is_set() or monotonic() >= deadline:
            raise TimeoutError("liveware download deadline exceeded")
        result.set_result(None)
    except Exception as exc:
        result.set_exception(exc)


def _download(url: str, dest: Path, expected: str, *,
              sleep: Callable[[float], None] = time.sleep,
              monotonic: Callable[[], float] = time.monotonic) -> None:
    """Download ``url`` into ``dest`` only when its sha256 equals ``expected``."""
    deadline = monotonic() + _DOWNLOAD_DEADLINE
    for attempt in range(2):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("liveware download deadline exceeded")
        fd, name = tempfile.mkstemp(dir=dest.parent)
        tmp = Path(name)
        # Only this caller installs. A worker blocked in DNS/read can outlive
        # the deadline, but its late completion never publishes a binary.
        result: Future[None] = Future()
        cancelled = threading.Event()
        worker = threading.Thread(
            target=_stream_download,
            args=(fd, url, expected, deadline, min(_DOWNLOAD_TIMEOUT, remaining),
                  cancelled, monotonic, result),
            daemon=True, name="clawchat-liveware-download")
        try:
            try:
                worker.start()
            except Exception:
                os.close(fd)
                raise
            result.result(timeout=max(0.0, deadline - monotonic()))
            if monotonic() >= deadline:
                raise TimeoutError("liveware download deadline exceeded")
            if os.name != "nt":
                os.chmod(tmp, 0o755)
                with tmp.open("rb") as stream:
                    os.fsync(stream.fileno())
            # Verified bytes only; a running process keeps its open inode.
            os.replace(tmp, dest)
            atomic_file.fsync_dir(dest.parent)
            return
        except Exception as exc:
            if isinstance(exc, FutureTimeout) and (not result.done() or result.exception() is not exc):
                cancelled.set()
                raise TimeoutError("liveware download deadline exceeded") from None
            # A refused redirect is a policy failure, never a transient one.
            if (attempt or isinstance(exc, LivewareRedirectRefused)
                    or monotonic() + _DOWNLOAD_RETRY_DELAY >= deadline):
                raise
            sleep(_DOWNLOAD_RETRY_DELAY)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except PermissionError:
                # Windows cannot unlink an open file: clean it as soon as the
                # cancelled worker closes its handle. It still cannot install.
                result.add_done_callback(lambda _future, path=tmp: path.unlink(missing_ok=True))


def _prune(root: Path, keep: set[str | None]) -> None:
    """Best effort: drop version directories other than current and previous."""
    try:
        children = list(root.iterdir())
    except OSError:
        return
    for child in children:
        if child.name in keep or _VERSION_RE.fullmatch(child.name) is None:
            continue
        if child.is_dir() and not child.is_symlink():
            # A binary still running on Windows stays until a later prune.
            shutil.rmtree(child, ignore_errors=True)


def _sweep_orphan_temps(root: Path) -> None:
    """Best effort: delete temporary files left by processes that exited early.

    Downloads run on daemon threads, so a process that exits mid-download
    never reaches its own cleanup. The caller holds the install lock and every
    writer holds it while its temporary file is live, so a match is an orphan.
    """
    removed = 0
    try:
        with os.scandir(root) as entries:
            children = list(entries)
        dirs = [root, *(Path(child.path) for child in children
                        if _VERSION_RE.fullmatch(child.name)
                        and child.is_dir(follow_symlinks=False))]
    except OSError:
        return
    for directory in dirs:
        try:
            with os.scandir(directory) as entries:
                orphans = [entry for entry in entries if _TEMP_NAME_RE.fullmatch(entry.name)
                           and entry.is_file(follow_symlinks=False)]
        except OSError:
            continue
        for entry in orphans:
            try:
                os.unlink(entry.path)
                removed += 1
            except OSError:
                pass  # e.g. still open on Windows: a later check retries
    if removed:
        logger.info("ClawChat: removed %d leftover liveware temporary file(s)", removed)


def _publish_legacy_copy(root: Path, version: str, digest: str) -> None:
    """Keep ``<dir>/liveware[.exe]`` equal to the current verified binary.

    Bundled skills written for the pinned-CLI layout run that flat path
    directly. The plugin never resolves through it. Best effort: a copy that
    cannot be replaced (e.g. a running ``.exe`` on Windows) stays until a
    later check.
    """
    flat = root / liveware_binary_name()
    if _verified_local(flat, digest, cached=False):
        return
    try:
        data = _version_binary(root, version).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("current liveware binary changed before copying")
        atomic_file.atomic_write_bytes(flat, data, mode=0o755)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ClawChat: liveware legacy path not updated (retried next check): %s: %s",
                       type(exc).__name__, redact_display_text(exc))


def _check_and_install(root: Path, asset: str) -> None:
    """One update check; caller holds both install locks."""
    current = read_current(root)
    pinned = os.environ.get(LIVEWARE_CLI_VERSION_ENV, "").rstrip()
    if pinned:
        target = parse_version(pinned)
        if target is None:
            logger.warning("ClawChat: ignoring invalid %s (expected v<major>.<minor>.<patch>); "
                           "liveware CLI update skipped", LIVEWARE_CLI_VERSION_ENV)
            return
    else:
        raw = _fetch_small(LIVEWARE_BASE_URL + "version.txt", _VERSION_MAX_BYTES)
        target = parse_version(raw.decode("utf-8"))
        if target is None:
            logger.warning("ClawChat: liveware version.txt is malformed; keeping current CLI")
            return
        if current and _version_key(target) < _version_key(current["version"]):
            logger.warning("ClawChat: liveware version.txt %s is older than current %s; "
                           "not downgrading", target, current["version"])
            return
    if current and current["version"] == target and _verified_local(
            _version_binary(root, target), current["sha256"], cached=False):
        _write_current(root, target, current["sha256"])
        logger.info("ClawChat: liveware CLI %s is current sha256=%s", target, current["sha256"])
        _publish_legacy_copy(root, target, current["sha256"])
        return
    release = f"{LIVEWARE_BASE_URL}releases/{target}/"
    sums = _fetch_small(release + "SHA256SUMS", _SUMS_MAX_BYTES)
    expected = parse_sha256sums(sums.decode("utf-8"), asset)
    if expected is None:
        logger.warning("ClawChat: liveware %s has no usable SHA256SUMS entry for %s; "
                       "keeping current CLI", target, asset)
        return
    version_dir = root / target
    version_dir.mkdir(mode=0o700, exist_ok=True)
    dest = version_dir / liveware_binary_name()
    if not _verified_local(dest, expected, cached=False):
        _download(release + asset, dest, expected)
        if not _verified_local(dest, expected, cached=False):
            raise RuntimeError("liveware binary failed verification after install")
    previous = current["version"] if current else None
    _write_current(root, target, expected)
    logger.info("ClawChat: liveware CLI switched to %s sha256=%s (previous %s)",
                target, expected, previous or "none")
    _publish_legacy_copy(root, target, expected)
    _prune(root, {target, previous})


def ensure_liveware_cli() -> None:
    """Run one update check; never raise. Failures keep the current CLI."""
    try:
        with _install_lock:
            if shutil.which("liveware") is not None:
                return
            asset = platform_assets()
            if asset is None:
                logger.warning("ClawChat: no liveware CLI build for %s/%s",
                               platform.system(), platform.machine())
                return
            d = liveware_dir()
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(d / ".install.lock", os.O_RDWR | os.O_CREAT, 0o600)
            locked = False
            try:
                _lock_install_file(fd)
                locked = True
                _sweep_orphan_temps(d)
                _check_and_install(d, asset)
            finally:
                try:
                    if locked:
                        _lock_install_file(fd, release=True)
                finally:
                    os.close(fd)
                # Keep the lock file: waiters must continue using the same inode.
    except Exception as exc:  # noqa: BLE001
        logger.warning("ClawChat: liveware CLI download skipped: %s: %s",
                       type(exc).__name__, redact_display_text(exc))


def ensure_liveware_cli_background() -> None:
    """Start the update thread once: check now, then every 24 hours."""
    global _started
    with _started_lock:
        if _started:
            return
        _started = True
    threading.Thread(
        target=_ensure_and_signal,
        name="clawchat-liveware-cli",
        daemon=True,
    ).start()


def _ensure_and_signal() -> None:
    try:
        ensure_liveware_cli()
    finally:
        _done_event.set()
    while not _stop_event.wait(_RECHECK_INTERVAL):
        ensure_liveware_cli()


# Signals wait_liveware_cli_ready: the first check finished (either way).
_done_event = threading.Event()
_WAIT_CLI_READY_TIMEOUT = 300  # seconds; downloader is bounded by per-request timeouts


async def wait_liveware_cli_ready() -> None:
    """Await the first background CLI check kicked off at plugin load.

    The liveware-sample supervisor must call this before gating on
    resolve_liveware_path(): on a first-ever boot the supervisor starts while
    the ~28MB download is still in flight, and skipping there is permanent
    for the process lifetime. Returns immediately when the check was never
    started (feature disabled at load) or already finished.
    """
    if not _started or _done_event.is_set():
        return
    await asyncio.to_thread(_done_event.wait, _WAIT_CLI_READY_TIMEOUT)
