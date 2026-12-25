"""Liveware Sample auto-boot for the Hermes clawchat platform.

Port of clawchat-plugin-openclaw/src/liveware-sample.ts. Downloads a
zero-dependency node demo web app from the install-cli repo (GitHub raw +
per-file sha256), runs it locally, binds a liveware tunnel, registers it as a
ClawChat app, and supervises it — deterministically, without the LLM.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from clawchat_gateway import atomic_file

from . import skill_update as _skill_update
from .api_client import redact_display_text
from .liveware_cli import liveware_account_args, liveware_account_name
from .owner_language import resolve_owner_language
from .skill_update import DEFAULT_SKILLS_REF, OFFICIAL_SKILLS_BASE, Fetcher

logger = logging.getLogger("clawchat.liveware_sample")

LIVEWARES_TARGET = "hermes"
LIVEWARE_SAMPLE_ID = "liveware-sample"
LIVEWARE_SAMPLE_APP_NAME = "Liveware Sample"
MAX_SAMPLE_FILE_BYTES = 512 * 1024
# Bundle files are fetched concurrently; the bundle is tiny, so a handful of
# sockets against one host is plenty.
_MAX_DOWNLOAD_WORKERS = 5

# Files the agent owns at runtime; preserved across sample upgrades.
_USER_DATA_FILES = ("state.json", "events.jsonl")

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class LivewareSampleError(Exception):
    """Raised on any manifest/sample validation or fetch failure."""


@dataclass(frozen=True)
class LivewareSampleFile:
    path: str
    sha256: str
    bytes: int


@dataclass(frozen=True)
class LivewareSampleManifest:
    version: str
    files: list[LivewareSampleFile]


def _livewares_base(ref: str) -> str:
    return f"{OFFICIAL_SKILLS_BASE.rstrip('/')}/{ref}/livewares"


def livewares_manifest_url(ref: str = DEFAULT_SKILLS_REF) -> str:
    return f"{_livewares_base(ref)}/manifest.json"


def liveware_file_url(file_path: str, ref: str = DEFAULT_SKILLS_REF) -> str:
    return f"{_livewares_base(ref)}/{file_path.lstrip('/')}"


def parse_livewares_manifest(raw: bytes | str) -> LivewareSampleManifest:
    text = raw.decode() if isinstance(raw, (bytes, bytearray)) else raw
    try:
        parsed = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise LivewareSampleError(
            f"failed to parse livewares manifest: {type(exc).__name__}: {redact_display_text(exc)}"
        ) from None
    if not isinstance(parsed, dict):
        raise LivewareSampleError("livewares manifest must be a JSON object")
    livewares = parsed.get("livewares")
    if not isinstance(livewares, dict):
        raise LivewareSampleError("livewares manifest missing `livewares`")
    target = livewares.get(LIVEWARES_TARGET)
    entry = target.get(LIVEWARE_SAMPLE_ID) if isinstance(target, dict) else None
    if not isinstance(entry, dict):
        raise LivewareSampleError(
            f"livewares manifest missing {LIVEWARES_TARGET}/{LIVEWARE_SAMPLE_ID}"
        )
    version = str(entry.get("version") or "").strip()
    if not version:
        raise LivewareSampleError("livewares manifest entry missing version")
    raw_files = entry.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise LivewareSampleError("livewares manifest entry missing files")
    files: list[LivewareSampleFile] = []
    for i, f in enumerate(raw_files):
        p = str((f or {}).get("path") or "").strip()
        sha = str((f or {}).get("sha256") or "").strip().lower()
        n = (f or {}).get("bytes")
        if not p or ".." in p:
            raise LivewareSampleError(f"livewares manifest file[{i}] bad path")
        if not _SHA_RE.match(sha):
            raise LivewareSampleError(f"livewares manifest file[{i}] bad sha256")
        if (
            not isinstance(n, int)
            or isinstance(n, bool)
            or n < 0
            or n > MAX_SAMPLE_FILE_BYTES
        ):
            raise LivewareSampleError(f"livewares manifest file[{i}] bad bytes")
        files.append(LivewareSampleFile(path=p, sha256=sha, bytes=n))
    return LivewareSampleManifest(version=version, files=files)


def _fetch_verified(fetch: Fetcher, url: str) -> bytes:
    try:
        raw = fetch(url)
    except LivewareSampleError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LivewareSampleError(
            f"fetch {redact_display_text(url)} failed: {type(exc).__name__}: {redact_display_text(exc)}"
        ) from None
    if not isinstance(raw, (bytes, bytearray)):
        raise LivewareSampleError(f"fetch {redact_display_text(url)} did not return bytes")
    if len(raw) > MAX_SAMPLE_FILE_BYTES:
        raise LivewareSampleError(f"fetch {redact_display_text(url)} exceeds {MAX_SAMPLE_FILE_BYTES} bytes")
    return bytes(raw)


def _local_install_matches(app_dir: Path, manifest: LivewareSampleManifest) -> bool:
    """True when app_dir already holds exactly what the manifest pins.

    Every listed file must be present, program files must be byte-identical to
    their manifest sha256, and nothing else may live in the directory (so a file
    dropped by a newer manifest still forces a clean reinstall).
    _USER_DATA_FILES are checked for presence only, never for content —
    `state.json` ships in the manifest *and* is owned by the agent afterwards, so
    hashing it would make the short-circuit miss on exactly the installs that are
    actually in use. Cheap (~20 KB of local reads) next to the per-file GETs it
    saves, and fail-safe: any read/OS error answers "no".

    Mirrors openclaw's `localInstallMatches` in src/liveware-sample.ts.
    """
    try:
        expected = {Path(f.path).name for f in manifest.files}
        for child in app_dir.iterdir():
            if child.name not in expected and child.name not in _USER_DATA_FILES:
                return False
        for f in manifest.files:
            name = Path(f.path).name
            target = app_dir / name
            if name in _USER_DATA_FILES:
                if not target.is_file():  # agent-owned: presence is the whole check
                    return False
                continue
            if hashlib.sha256(target.read_bytes()).hexdigest() != f.sha256:
                return False
        return True
    except OSError:
        return False  # missing / unreadable — treat as "not installed"


def _fetch_sample_files(
    fetch: Fetcher, manifest: LivewareSampleManifest, ref: str
) -> list[tuple[str, bytes]]:
    """Fetch + sha256-verify every manifest file concurrently.

    The files are independent round-trips to the same host, so serializing them
    only added latency. This function is called from a worker thread already
    (see LivewareSampleSupervisor._download), hence a small thread pool rather
    than asyncio. Returns (basename, bytes) pairs; raises on the first failure.
    """
    def _one(f: LivewareSampleFile) -> tuple[str, bytes]:
        raw = _fetch_verified(fetch, liveware_file_url(f.path, ref))
        actual = hashlib.sha256(raw).hexdigest()
        if actual != f.sha256:
            raise LivewareSampleError(
                f"sha256 mismatch for {f.path}: expected {f.sha256} got {actual}"
            )
        # Flatten to basename (the sample is a flat dir; matches openclaw).
        return Path(f.path).name, raw

    if not manifest.files:
        return []
    workers = min(len(manifest.files), _MAX_DOWNLOAD_WORKERS)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_one, manifest.files))


def _write_synced(path: Path, data: bytes, mode: int | None = None) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        if mode is not None and os.name != "nt":
            os.chmod(path, mode)
        os.fsync(stream.fileno())


def download_liveware_sample(
    *, fetch: Fetcher, sample_root: Path, ref: str = DEFAULT_SKILLS_REF
) -> tuple[str, Path]:
    """Download + verify + atomically install the sample under sample_root/app.

    Renames the old app before swapping in the new one; rolls back on swap failure.
    Preserves _USER_DATA_FILES from an existing install. Raises on any failure;
    never leaves a partially-written app/ dir behind.

    Re-install short-circuit: when the installed bytes already match every hash
    the manifest pins, nothing is fetched or rewritten. Every boot used to
    re-fetch the whole bundle from GitHub raw even when the identical files were
    already on disk — a handful of serial round-trips on the critical path, and
    an unreachable raw host then failed a sample that was already fully
    installed. Only the manifest itself is still fetched every time, because that
    is what tells us which hashes to compare against.
    """
    sample_root = Path(sample_root)
    manifest = parse_livewares_manifest(
        _fetch_verified(fetch, livewares_manifest_url(ref))
    )
    app_dir = sample_root / "app"
    old_dir = sample_root / ".app.old"
    if not app_dir.exists() and old_dir.is_dir():
        # A crash between the two swap renames left only the retained old app:
        # restore it so its user data files are preserved by this install.
        old_dir.replace(app_dir)
        atomic_file.fsync_dir(sample_root)
    if _local_install_matches(app_dir, manifest):
        return manifest.version, app_dir
    tmp_dir = sample_root / ".app.tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        for name, raw in _fetch_sample_files(fetch, manifest, ref):
            _write_synced(tmp_dir / name, raw)
        # Preserve agent/user-owned data files from a previous install.
        for name in _USER_DATA_FILES:
            prev = app_dir / name
            if prev.exists():
                _write_synced(tmp_dir / name, prev.read_bytes(), stat.S_IMODE(prev.stat().st_mode))
        atomic_file.fsync_dir(tmp_dir)
        had_app = app_dir.exists()
        if had_app:
            shutil.rmtree(old_dir, ignore_errors=True)
            app_dir.replace(old_dir)
        try:
            tmp_dir.replace(app_dir)
        except BaseException:
            if had_app:
                old_dir.replace(app_dir)
            raise
        atomic_file.fsync_dir(sample_root)
        shutil.rmtree(old_dir, ignore_errors=True)
        return manifest.version, app_dir
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------------------
# Process runners + liveware CLI wrappers
#
# Port of openclaw's liveware-sample process supervision. `parse_app_create_output`
# and `parse_tunnel_public_url` are calibrated against real captured CLI output
# (see tests/test_liveware_sample_procs.py) — do not "clean up" the regexes
# without re-checking those fixtures.
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s\"']+")
# domain row of the `tunnel bind` table: requires a trailing newline so a
# streamed/partial chunk is never parsed into a truncated host.
_DOMAIN_RE = re.compile(
    r"(?:^|\n)[ \t]*domain\b[ \t:=]+([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])[ \t]*\r?\n",
    re.IGNORECASE,
)
_LOCAL_RE = re.compile(
    r"^https?://(127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])(?:[:/]|$)", re.IGNORECASE
)
_APP_ID_RE = re.compile(
    r"app[ _-]?id\b\s*[:=]?\s*\"?([A-Za-z0-9][A-Za-z0-9_-]*)\"?", re.IGNORECASE
)
_ID_KV_RE = re.compile(r"\bid\s*[:=]\s*\"?([A-Za-z0-9][A-Za-z0-9_-]*)\"?", re.IGNORECASE)
_LONE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,}$")
# An id-looking token must carry at least one of these, so a bare status word
# ("active"/"running", which _LONE_ID_RE alone happily accepts) can never be
# mistaken for an app id in `app list`'s text table. See _is_app_id_token.
_ID_CHAR_RE = re.compile(r"[0-9_-]")
# `liveware status`'s running marker, calibrated against liveware v0.0.33
# (commit e431646). The command prints ONE sentence and exits 0 whatever the
# state - the exit code carries no signal at all:
#     Liveware agent service status: not_installed.
#     Liveware agent service status: running.
# from the format string `Liveware agent service status: %s.`, whose values are
# not_installed / running / stopped / starting / installed / unknown / failed.
#
# Anchored to that whole sentence on purpose. A substring match on
# `status: running` - which is what this first shipped as - also matches an
# error line quoting a status, or `... status: running-degraded`, and a false
# positive here means no data plane is ever started behind a live app card.
# A false negative only costs one extra `liveware agent` process, so ambiguity
# must resolve to no-match. Re-check against captured output before touching.
_AGENT_STATUS_RUNNING_RE = re.compile(
    r"^[ \t]*Liveware agent service status:[ \t]*running[ \t]*\.?[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)

SpawnFn = Callable[..., "Awaitable"]
ExecFn = Callable[..., "Awaitable"]

_SERVER_START_TIMEOUT = 10.0
_TUNNEL_START_TIMEOUT = 30.0
_CLI_TIMEOUT = 30.0


def parse_agent_status_running(output: str) -> bool:
    """True only for `liveware status`'s own "running" sentence on stdout.

    Pure so it is testable without the CLI; the fixtures live in
    tests/test_liveware_agent_status.py. Anything else - an older CLI with no
    `status` subcommand, help text, a status word quoted inside some other
    sentence - is False by design; see _AGENT_STATUS_RUNNING_RE.
    """
    return _AGENT_STATUS_RUNNING_RE.search(output) is not None


def parse_tunnel_public_url(output: str) -> str | None:
    """Extract the public URL from `liveware tunnel bind` output.

    The real CLI prints an aligned table whose `domain` row carries the public
    host (no scheme); the only literal URL is the LOCAL upstreamUrl. Prefer the
    domain (→ https://<domain>); fall back to the first non-local http(s) URL.
    Returns None until a full domain line (trailing newline) has arrived.
    """
    text = output or ""
    m = _DOMAIN_RE.search(text)
    if m:
        return f"https://{m.group(1)}"
    for u in _URL_RE.findall(text):
        if not _LOCAL_RE.match(u):
            return u
    return None


def _find_id_deep(value) -> str | None:
    if isinstance(value, list):
        # Parity with openclaw's findIdDeep, where `typeof [] === "object"` makes
        # Object.values() walk array elements too.
        for item in value:
            found = _find_id_deep(item)
            if found:
                return found
        return None
    if not isinstance(value, dict):
        return None
    for key in ("app_id", "appId", "id"):
        v = value.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    for v in value.values():
        found = _find_id_deep(v)
        if found:
            return found
    return None


def parse_app_create_output(stdout: str) -> str | None:
    """Parse the app id from `liveware app create` output (calibrated).

    Real output is a whitespace-aligned table row `appId   <id>`; also tolerates
    JSON and `app id: xxx` / `AppID=xxx`.
    """
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        found = _find_id_deep(json.loads(text))
        if found:
            return found
    except (ValueError, TypeError):
        pass
    m = _APP_ID_RE.search(text) or _ID_KV_RE.search(text)
    if m:
        return m.group(1)
    for line in text.split("\n"):
        t = line.strip()
        if _LONE_ID_RE.match(t):
            return t
    return None


def _is_app_id_token(token: str) -> bool:
    return bool(_LONE_ID_RE.match(token)) and bool(_ID_CHAR_RE.search(token))


def _find_named_id_deep(value, name: str) -> str | None:
    if isinstance(value, list):
        for item in value:
            found = _find_named_id_deep(item, name)
            if found:
                return found
        return None
    if not isinstance(value, dict):
        return None
    named = any(
        isinstance(value.get(key), str) and value[key].strip() == name
        for key in ("name", "app_name", "appName", "title")
    )
    if named:
        found = _find_id_deep(value)
        if found:
            return found
    for nested in value.values():
        found = _find_named_id_deep(nested, name)
        if found:
            return found
    return None


def find_app_id_by_name(stdout: str, name: str) -> str | None:
    """Find the id of an existing liveware app named `name` in `liveware app
    list` output.

    Deliberately conservative: a shape this cannot read must degrade to "not
    found" — the caller then creates an app, i.e. the previous behaviour — and
    must never return a WRONG id, so the text branch only accepts a line that
    contains the exact app name plus one id-looking token OUTSIDE it, and an
    id-looking token must carry a digit/`-`/`_` so a status word ("active",
    "running") cannot pass for an id. JSON output (any wrapper key) is the
    reliable path; the aligned-table branch is calibrated on `app create`'s
    table, the only text shape verified against the real CLI.
    """
    text = (stdout or "").strip()
    wanted = (name or "").strip()
    if not text or not wanted:
        return None
    try:
        found = _find_named_id_deep(json.loads(text), wanted)
        if found:
            return found
    except (ValueError, TypeError):
        pass  # not JSON
    for line in text.split("\n"):
        at = line.find(wanted)
        if at < 0:
            continue
        outside_name = f"{line[:at]} {line[at + len(wanted):]}"
        for token in outside_name.split():
            if _is_app_id_token(token):
                return token
    return None


def _safe_kill(proc) -> None:
    """kill() a child, swallowing any error. Used on every abnormal exit path
    (timeout, early-exit, AND task cancellation) so a just-spawned subprocess is
    never orphaned before its caller has assigned it to self._server/_tunnel."""
    try:
        if proc is not None:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass


async def _read_until(proc, match, timeout: float, label: str) -> str:
    """Accumulate proc.stdout+stderr until match(acc) is truthy; kill+raise on
    timeout/early-exit AND on cancellation (proc is a local here, so if we don't
    kill it on an abnormal exit it becomes a true OS orphan).

    Reads BOTH streams concurrently — like openclaw's waitForOutput
    (liveware-sample.ts's stdout+stderr `data` listeners) — rather than
    stdout alone. Two reasons: (1) a real CLI can interleave its startup line
    across stdout/stderr; (2) leaving stderr completely unread lets the OS
    pipe buffer (64 KiB) fill from a chatty child, which blocks the child on
    its next stderr write and hangs the whole flow. Once a match is found the
    caller is expected to hand the still-open proc to `_drain_pipes` as a
    background task so later output doesn't reintroduce the same problem.
    """
    acc = ""

    async def _loop() -> str:
        nonlocal acc
        pending: dict[asyncio.Future, object] = {
            asyncio.ensure_future(proc.stdout.readline()): proc.stdout,
            asyncio.ensure_future(proc.stderr.readline()): proc.stderr,
        }
        try:
            while pending:
                done, _pending_set = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    stream = pending.pop(task)
                    line = task.result()
                    if not line:  # EOF on this stream; the other may still be live
                        continue
                    acc += line.decode() if isinstance(line, (bytes, bytearray)) else line
                    hit = match(acc)
                    if hit is not None:
                        return hit
                    pending[asyncio.ensure_future(stream.readline())] = stream
            # both stdout and stderr hit EOF with no match -> process exited early
            raise LivewareSampleError(f"{label} exited early")
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    try:
        return await asyncio.wait_for(_loop(), timeout=timeout)
    except asyncio.TimeoutError:
        _safe_kill(proc)
        raise LivewareSampleError(f"{label} timed out after {timeout}s") from None
    except BaseException:  # LivewareSampleError early-exit, CancelledError, etc.
        _safe_kill(proc)
        raise


async def _drain_pipes(proc) -> None:
    """Background task (spawn via supervisor._spawn_task): after a child's
    startup line has matched and _read_until stops actively reading, keep
    reading + discarding any further stdout/stderr to EOF. A long-lived
    chatty child (e.g. the tunnel CLI's own runtime logging) would otherwise
    fill the OS pipe buffer once nothing reads it and block on its next
    write. Naturally ends when the child exits and both fds close (e.g. via
    _kill_children's proc.kill()) — no explicit cancellation required, though
    stop() cancels it anyway like every other tracked task."""

    async def _drain_one(stream) -> None:
        if stream is None:
            return
        while True:
            try:
                line = await stream.readline()
            except Exception:  # noqa: BLE001
                return
            if not line:
                return

    await asyncio.gather(_drain_one(proc.stdout), _drain_one(proc.stderr), return_exceptions=True)


async def _maybe_await(value):
    """spawn injected as a sync lambda returns a proc; real create_subprocess_exec
    returns a coroutine. Support both."""
    if asyncio.iscoroutine(value):
        return await value
    return value


async def start_sample_server(*, app_dir, port: int, spawn: SpawnFn | None = None,
                              agent_user_id: "str | None" = None,
                              timeout: float = _SERVER_START_TIMEOUT):
    spawn = spawn or asyncio.create_subprocess_exec
    # node runs the zero-dependency sample server.
    args = [str(Path(app_dir) / "server.mjs"), "--dir", str(app_dir), "--port", str(port)]
    if agent_user_id:
        args += ["--agent-id", agent_user_id]
    proc = await _maybe_await(spawn(
        "node", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    ))

    def _match(acc: str):
        for ln in acc.split("\n"):
            s = ln.strip()
            if s.startswith('{"port"'):
                return s
        return None

    line = await _read_until(proc, _match, timeout, "liveware-sample server start")
    return proc, int(json.loads(line)["port"]), _drain_pipes(proc)


async def tunnel_bind(*, liveware_path, app_id, port: int,
                      exec: "ExecFn | None" = None,
                      timeout: float = _CLI_TIMEOUT,
                      account: "str | None" = None) -> str:
    """One-shot upstream registration (CLI v0.0.11+): `tunnel bind` writes the
    app→local-upstream mapping to the control plane, prints the binding table
    and exits 0. The data plane is carried by the persistent `liveware agent`
    daemon (see start_tunnel_agent) — bind itself no longer stays running."""
    exec = exec or asyncio.create_subprocess_exec
    proc = await _maybe_await(exec(
        liveware_path, "tunnel", "bind", app_id, f"http://127.0.0.1:{port}",
        *liveware_account_args(account),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    ))
    out, err = await _communicate(proc, timeout, "liveware tunnel bind")
    stdout = (out or b"").decode(errors="replace")
    stderr = (err or b"").decode(errors="replace")
    if proc.returncode:
        raise LivewareSampleError(
            f"liveware tunnel bind failed: {redact_display_text(stderr or stdout).strip()}")
    url = parse_tunnel_public_url(stdout) or parse_tunnel_public_url(stderr)
    if not url:
        raise LivewareSampleError(
            f"liveware tunnel bind: cannot parse public URL from output: {redact_display_text(stdout)[:500]}")
    return url


_AGENT_READY_MARKER = "relay grpc control connected"


def parse_agent_ready(output: str) -> str | None:
    """Match the `liveware agent` ready signal: the daemon logs a JSON line
    once its gRPC control channel to the relay is up — only then can the
    public URL actually reach the local upstream."""
    for ln in (output or "").split("\n"):
        if _AGENT_READY_MARKER in ln:
            return ln
    return None


async def start_tunnel_agent(*, liveware_path,
                             spawn: SpawnFn | None = None,
                             timeout: float = _TUNNEL_START_TIMEOUT,
                             account: "str | None" = None):
    """Spawn the persistent `liveware agent` data-plane daemon (CLI v0.0.11+;
    replaces the long-lived `tunnel bind` / sibling tunnel-agent binary). It
    authenticates from the token saved by `liveware login` and serves every
    app bound via `tunnel bind` for that account."""
    spawn = spawn or asyncio.create_subprocess_exec
    proc = await _maybe_await(spawn(
        liveware_path, "agent", *liveware_account_args(account),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    ))
    await _read_until(proc, parse_agent_ready, timeout, "liveware agent start")
    return proc, _drain_pipes(proc)


async def _communicate(proc, timeout: float, label: str):
    """Await proc.communicate() under a timeout; kill+raise on timeout.

    Mirrors `_read_until`'s contract: the constraint "超时/早退必 kill 子进程"
    means a one-shot CLI child must also be killed (not orphaned) when it hangs,
    and the failure must surface as LivewareSampleError so callers catching
    narrowly still see it.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        _safe_kill(proc)
        raise LivewareSampleError(f"{label} timed out after {timeout}s") from None
    except BaseException:  # CancelledError (stop() mid-CLI) etc. → don't orphan
        _safe_kill(proc)
        raise


def _scrub(text: str, token: str) -> str:
    return redact_display_text(text, token)


async def liveware_login(*, liveware_path, token: str, exec: ExecFn | None = None,
                         timeout: float = _CLI_TIMEOUT,
                         account: "str | None" = None) -> None:
    exec = exec or asyncio.create_subprocess_exec
    try:
        proc = await _maybe_await(exec(
            liveware_path, "login", "--access-token", token,
            *liveware_account_args(account),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
        out, err = await _communicate(proc, timeout, "liveware login")
    except Exception as exc:  # noqa: BLE001
        raise LivewareSampleError(
            f"liveware login failed: {type(exc).__name__}: {redact_display_text(exc, token)}"
        ) from None
    if proc.returncode:
        detail = _scrub((err or b"").decode(errors="replace")
                        or (out or b"").decode(errors="replace"), token).strip()
        raise LivewareSampleError(f"liveware login failed: {detail}")


async def liveware_agent_is_running(
    *, liveware_path, exec: ExecFn | None = None,
    log: "logging.Logger | None" = None, timeout: float = _CLI_TIMEOUT,
    account: "str | None" = None,
) -> bool:
    """`liveware status` -> True only if it positively confirms a running agent.

    Best-effort by contract and deliberately biased to False: an exec failure, a
    non-zero exit (an older CLI with no `status` subcommand), or output this
    parser does not positively recognise all resolve to False with a debug log,
    so the caller keeps its direct `liveware agent` fallback. Never raises.

    On v0.0.33 the exit code carries NO signal - `status` exits 0 for every
    state including not_installed - so the parsed sentence is the only evidence
    there is. The returncode check below is purely a guard for other builds.

    The asymmetry is the whole point. A wrong False costs one redundant agent
    process; a wrong True means the tunnel is never started while the app card
    still says "active", i.e. a dead public URL. So ambiguity is always False.

    Only stdout is inspected: a CLI that writes diagnostics to stderr must not
    be able to talk this into a True.

    Only ``Exception`` is caught, never ``BaseException``: a CancelledError from
    stop() must keep propagating (``_communicate`` already killed the child) so
    a one-shot CLI process is not orphaned.
    """
    exec = exec or asyncio.create_subprocess_exec
    logger = log or logging.getLogger("clawchat.liveware_sample")
    try:
        proc = await _maybe_await(exec(
            liveware_path, "status", *liveware_account_args(account),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
        out, err = await _communicate(proc, timeout, "liveware status")
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "liveware-sample status probe failed; assuming not running: %s: %s",
            type(exc).__name__, redact_display_text(exc))
        return False
    stdout = (out or b"").decode(errors="replace")
    if proc.returncode:
        stderr = (err or b"").decode(errors="replace")
        logger.debug(
            "liveware-sample status probe exited %s; assuming not running: %s",
            proc.returncode, redact_display_text(stderr or stdout).strip())
        return False
    running = parse_agent_status_running(stdout)
    logger.debug("liveware-sample status probe: running=%s", running)
    return running


async def liveware_app_find_by_name(
    *, liveware_path, name: str, exec: ExecFn | None = None,
    log: "logging.Logger | None" = None, timeout: float = _CLI_TIMEOUT,
    account: "str | None" = None,
) -> str | None:
    """`liveware app list` -> the id of an existing app with this name, or None.

    Best-effort by contract: an exec failure, a non-zero exit or unreadable
    output all resolve to None with a debug log, so the caller falls back to
    `app create` instead of failing the whole flow. Never raises.

    Only ``Exception`` is caught, never ``BaseException``: a CancelledError from
    stop() must keep propagating (``_communicate`` already killed the child) so
    a one-shot CLI process is not orphaned.
    """
    exec = exec or asyncio.create_subprocess_exec
    logger = log or logging.getLogger("clawchat.liveware_sample")
    try:
        proc = await _maybe_await(exec(
            liveware_path, "app", "list", *liveware_account_args(account),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
        out, err = await _communicate(proc, timeout, "liveware app list")
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "liveware-sample app list failed; falling back to app create: %s: %s",
            type(exc).__name__, redact_display_text(exc))
        return None
    stdout = (out or b"").decode(errors="replace")
    if proc.returncode:
        stderr = (err or b"").decode(errors="replace")
        logger.debug(
            "liveware-sample app list failed; falling back to app create: %s",
            redact_display_text(stderr or stdout).strip())
        return None
    return find_app_id_by_name(stdout, name)


async def liveware_app_create(*, liveware_path, name: str, exec: ExecFn | None = None,
                              timeout: float = _CLI_TIMEOUT,
                              account: "str | None" = None) -> str:
    exec = exec or asyncio.create_subprocess_exec
    proc = await _maybe_await(exec(
        liveware_path, "app", "create", name, *liveware_account_args(account),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    ))
    out, err = await _communicate(proc, timeout, "liveware app create")
    stdout = (out or b"").decode(errors="replace")
    if proc.returncode:
        detail = redact_display_text((err or b"").decode(errors="replace") or stdout).strip()
        raise LivewareSampleError(f"liveware app create failed: {detail}")
    app_id = parse_app_create_output(stdout)
    if not app_id:
        raise LivewareSampleError(
            f"liveware app create: cannot parse app id from output: {redact_display_text(stdout)[:500]}"
        )
    return app_id


# ---------------------------------------------------------------------------
# Supervisor
#
# Orchestrates the pieces above: first-boot bootstrap, relaunch on reconnect
# (user-deleted-app detection, URL-refresh re-register, offline fallback to a
# local copy), bounded crash-restart backoff, and retrying intro delivery.
# Port of openclaw's liveware-sample supervisor loop.
# ---------------------------------------------------------------------------

# Last-resort copy when the content tree's table cannot be read. English only:
# a second full translation set in-process would be a competing source of truth.
LIVEWARE_SAMPLE_INTRO_FALLBACK_EN = (
    "I've installed a liveware demo app for you — \"Liveware Sample\". "
    "To open it: in our chat, tap the Apps button (✦) in the top-right corner, "
    "then pick \"Liveware Sample\" in the panel. "
    "The page has a full walkthrough — try saying to me: Change the title to Hello Liveware. "
    "I can also see the buttons you tap and the notes you submit there, so just ask me anytime."
)


def load_intro_text(app_dir: Path, language: str) -> str:
    """Read the localized intro from the installed sample's intro.i18n.json.

    Any failure returns the English fallback — delivery must never be blocked
    by a content-tree problem.

    Every one of the four degradation modes (missing file / corrupt JSON /
    missing key / empty value) warns first. This used to log only inside
    ``except``, so a missing key and an empty value fell through silently: a
    mistake in the content tree would then ship English to every non-English
    owner with zero signal anywhere. The fallback is the safety net, not the
    plan. Kept symmetric with ``loadIntroText`` in the openclaw plugin.
    """
    table_path = Path(app_dir) / "intro.i18n.json"
    try:
        raw = table_path.read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — a bad table must never block the intro
        logger.warning(
            "clawchat liveware intro table unreadable at %s; using the English fallback: %s: %s",
            redact_display_text(table_path),
            type(exc).__name__, redact_display_text(exc),
        )
        return LIVEWARE_SAMPLE_INTRO_FALLBACK_EN
    try:
        table = json.loads(raw)
    except Exception as exc:  # noqa: BLE001 — a bad table must never block the intro
        logger.warning(
            "clawchat liveware intro table at %s is not valid JSON; using the English fallback: %s: %s",
            redact_display_text(table_path),
            type(exc).__name__, redact_display_text(exc),
        )
        return LIVEWARE_SAMPLE_INTRO_FALLBACK_EN
    intro = table.get("intro") if isinstance(table, dict) else None
    value = intro.get(language) if isinstance(intro, dict) else None
    if not isinstance(value, str):
        logger.warning(
            'clawchat liveware intro table at %s has no "%s" entry; using the English fallback',
            table_path,
            language,
        )
        return LIVEWARE_SAMPLE_INTRO_FALLBACK_EN
    if not value.strip():
        logger.warning(
            'clawchat liveware intro table at %s has an empty "%s" entry; using the English fallback',
            table_path,
            language,
        )
        return LIVEWARE_SAMPLE_INTRO_FALLBACK_EN
    return value


_DEFAULT_SAMPLE_PORT = 43110
_RESTART_WINDOW_S = 30 * 60
_MAX_RESTARTS_PER_WINDOW = 5
_INTRO_EARLY_RETRY_DELAYS_S = (2.0, 5.0, 10.0)
_INTRO_RETRY_DELAY_S = 30.0
_INTRO_MAX_TRIES = 20
# Backoff for transient start() failures (template CDN 429s, network blips):
# a one-shot bootstrap would otherwise stay dormant until the next restart.
_START_RETRY_DELAYS_S = [30.0, 60.0, 120.0, 300.0]


@dataclass
class LivewareSampleDeps:
    platform: str
    account_id: str
    enabled: bool
    store: object
    sample_root: Path
    resolve_token: Callable[[], str]
    resolve_liveware_path: Callable[[], "str | None"]
    list_apps: Callable[[], Awaitable[dict]]
    register_app: Callable[..., Awaitable]
    notify_owner: Callable[[str], Awaitable[bool]]
    # The agent's own ClawChat user id (`usr_…`) — minted into the sample
    # page's back-to-chat deep link. Read at spawn time; None → the page
    # renders its text fallback instead of the link.
    resolve_agent_user_id: "Callable[[], str | None] | None" = None
    # Awaited by start() before the CLI gate: settles when the background CLI
    # download finished (either way), so a first boot doesn't race it, see the
    # gate to None, and silently skip forever.
    wait_cli_ready: "Callable[[], Awaitable[None]] | None" = None
    # The owner's reported app locale (`agent_owner_locale`), read lazily: the
    # intro can be retried for ~10 minutes, by which time a locale that was
    # absent at construction may have landed.
    resolve_owner_locale: "Callable[[], str | None] | None" = None
    # This agent's id (`agt_…`), read at every CLI call: names the liveware CLI
    # account (`--account`, see liveware_cli.liveware_account_name) so the
    # sample's app, tunnel and agent daemon belong to THIS agent, not to
    # whichever agent on the host logged in to the CLI first.
    resolve_liveware_account: "Callable[[], str | None] | None" = None
    fetch: Fetcher = _skill_update._default_fetch
    ref: str = DEFAULT_SKILLS_REF
    spawn: "SpawnFn | None" = None
    exec: "ExecFn | None" = None
    log: "logging.Logger | None" = None
    intro_sleep: Callable[[float], Awaitable[None]] | None = None


class LivewareSampleSupervisor:
    """Bootstraps, relaunches, and supervises the liveware-sample app for one
    (platform, account_id). Never raises out of start(); stop() tears down
    all background tasks and child processes it owns."""

    def __init__(self, deps: LivewareSampleDeps) -> None:
        self._d = deps
        self._server = None
        self._tunnel = None
        self._stopped = False
        # True while a _start_attempt chain (bootstrap/relaunch) is running; read
        # by _is_idle() so start_if_idle never begins a second concurrent flow.
        self._launch_in_flight = False
        self._restart_times: list[float] = []
        self._tasks: set[asyncio.Task] = set()
        # Bumped every time children are killed (stop, restart, cap-out) so a
        # stale watcher for an already-superseded child can't double-count a
        # crash or trigger a duplicate restart. NOTE: the watch is attached
        # only after upsert (see _watch_child) - a crash of THIS flow's own
        # in-progress children before that point does NOT bump the
        # generation and does NOT trip _bail_if_stale; that was the H8 bug
        # (agent dies right after start_tunnel_agent, before upsert -> the
        # resulting generation bump used to abort the bootstrap before the
        # row was ever persisted, orphaning the app card). _bail_if_stale
        # still matters for stop() responsiveness and for the launch-lock
        # overlap race (a stale in-flight flow superseded by a fresh one).
        self._generation = 0
        # ids of child procs already handed to a watcher, so watching both of
        # THIS launch's children (once, right after upsert) never
        # double-attaches even if called more than once.
        self._watched: set[int] = set()
        # Serializes the bounded spawn->register->upsert->attach-watch body of
        # _bootstrap/_relaunch so two launch flows (e.g. a stale in-flight
        # relaunch still awaiting start_tunnel_agent, and a fresh _delayed_relaunch
        # scheduled by its own crash watcher) never interleave. Without this,
        # the stale flow's post-await _bail_if_stale can fire *after* the new
        # flow has already assigned self._server/self._tunnel, killing the new
        # generation's children with nothing left to reschedule a relaunch.
        # stop() intentionally does NOT acquire this lock: it cancels the task
        # that may be holding it, which releases it via the `async with`
        # block's normal cancellation unwind, then stop() kills children
        # itself — see stop()/start() docstrings.
        self._launch_lock = asyncio.Lock()
        self._log = deps.log or logging.getLogger("clawchat.liveware_sample")

    # --- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        """Entry point. Never raises; transient failures are retried on the
        _START_RETRY_DELAYS_S backoff (a one-shot attempt would otherwise stay
        dormant until the next platform restart)."""
        await self._start_attempt(0)

    async def start_if_idle(self) -> None:
        """Kick a fresh start attempt, but only when nothing is in flight.

        The adapter re-enters ``_schedule_liveware_sample`` on every ``READY``
        (reconnect / token refresh). It keeps exactly ONE supervisor per adapter
        instance - a second one would race the bootstrap "owner has zero apps"
        gate and register a duplicate liveware app - but a plain ``return``
        there made every later READY a permanent no-op, so once the bounded
        ``_START_RETRY_DELAYS_S`` ladder was exhausted nothing ever retried and
        the sample stayed dormant for the whole process lifetime.

        Unlike openclaw's ``adoptDeps`` there is nothing to re-point: hermes
        reads every dep lazily off the live adapter instance (token, REST
        client, owner-notify path), so a reconnect needs no new closure.
        """
        if not self._is_idle():
            return
        await self._start_attempt(0)

    def _is_idle(self) -> bool:
        """Nothing running and nothing scheduled: safe to (re)start a flow.

        Deliberately conservative - a false "not idle" only costs a kick we
        could have made, whereas a false "idle" would run two launch flows
        concurrently, which is exactly the duplicate `app create` /
        double-registration bug the one-supervisor-per-adapter rule exists to
        prevent. ``self._tasks`` is hermes's equivalent of openclaw's ``timers``
        set: it holds any pending retry / crash-restart / intro-retry task (plus
        the pipe drains, which only outlive a launch while its children do).
        """
        return (
            not self._stopped
            and not self._launch_in_flight
            and not self._launch_lock.locked()
            and not self._tasks
            and self._server is None
            and self._tunnel is None
        )

    async def _start_attempt(self, attempt: int) -> None:
        d = self._d
        self._launch_in_flight = True
        try:
            if not d.enabled:
                return
            # The CLI self-download runs on a daemon thread from plugin load;
            # gate the whole flow on it or resolve_liveware_path() races to None.
            if d.wait_cli_ready is not None:
                await d.wait_cli_ready()
            if self._stopped:
                return
            init_store = getattr(d.store, "initialize", None)
            if callable(init_store):
                init_store()
            if getattr(d.store, "unavailable", False) is True:
                self._log.info(
                    "liveware-sample start deferred: local database unavailable (%s)",
                    getattr(d.store, "unavailable_reason", None) or "unavailable",
                )
                return
            key = dict(platform=d.platform, account_id=d.account_id)
            row = d.store.get_liveware_sample(**key)
            if row is not None and getattr(row, "status", None) == "disabled":
                return
            if row is not None:
                # Process start: an agent that is up right now was left behind
                # by a previous plugin process, so adopting it is exactly what
                # the status probe is for.
                await self._relaunch(row, may_reuse_agent=True)
            else:
                await self._bootstrap()
        except Exception as exc:  # noqa: BLE001
            self._kill_children()
            delays = _START_RETRY_DELAYS_S
            if attempt >= len(delays) or self._stopped:
                self._log.warning(
                    "liveware-sample start failed (attempt %d, giving up): %s: %s",
                    attempt + 1, type(exc).__name__, redact_display_text(exc))
                return
            delay = delays[attempt]
            self._log.warning(
                "liveware-sample start failed (attempt %d, retrying in %.0fs): %s: %s",
                attempt + 1, delay, type(exc).__name__, redact_display_text(exc))
            self._spawn_task(self._retry_start(attempt + 1, delay))
        finally:
            self._launch_in_flight = False

    async def _retry_start(self, attempt: int, delay: float) -> None:
        await asyncio.sleep(delay)
        if self._stopped:
            return
        await self._start_attempt(attempt)

    async def stop(self) -> None:
        """Tear down all background tasks and children. Deliberately does NOT
        acquire ``self._launch_lock``: the caller (adapter._stop_liveware_sample)
        cancels the external start()-task before this runs, so if that task is
        parked mid-launch holding the lock, cancelling it unwinds the
        `async with self._launch_lock:` block (released in its __aexit__) before
        stop() ever needs it. Acquiring the lock here would either deadlock
        waiting on a task stop() itself must cancel, or (if cancellation raced
        ahead) be redundant — so we skip it and rely on _kill_children() below
        for cleanup instead."""
        self._stopped = True
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()
        self._kill_children()

    # --- helpers ---------------------------------------------------------
    def _kill_children(self) -> None:
        self._generation += 1
        for proc in (self._server, self._tunnel):
            _safe_kill(proc)
        self._server = None
        self._tunnel = None
        self._watched.clear()

    def _account(self) -> "str | None":
        resolve = self._d.resolve_liveware_account
        return liveware_account_name(resolve() if resolve else None)

    def _bail_if_stale(self, gen: int) -> bool:
        """Abort the current bootstrap/relaunch step if we were stopped, or if
        the generation has moved on for a reason unrelated to THIS flow's own
        in-progress children - e.g. the launch lock let a stale flow resume
        after a fresh relaunch already superseded it. (A crash of this flow's
        own server/tunnel is deliberately NOT visible here: the watch is
        attached only after upsert - see _watch_child - precisely so an early
        mid-bootstrap crash can't trip this check before the row is
        persisted; that was the H8 orphan bug.) Either way kill whatever
        children are live and return True so the caller stops before writing
        status="active" over a supervisor generation that's no longer
        current."""
        if self._stopped or gen != self._generation:
            self._kill_children()
            return True
        return False

    def _spawn_task(self, coro) -> None:
        if self._stopped:
            coro.close()
            return
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _download(self, row_version: "str | None"):
        d = self._d
        # relaunch tolerates offline: reuse a local copy if the fetch fails.
        # download_liveware_sample does blocking network + filesystem I/O
        # (urllib); run it off the event loop thread like skill_update does,
        # so a slow/hanging fetch never stalls every other connection this
        # process is servicing.
        try:
            return await asyncio.to_thread(
                download_liveware_sample,
                fetch=d.fetch, sample_root=d.sample_root, ref=d.ref)
        except Exception as exc:  # noqa: BLE001
            local = d.sample_root / "app" / "server.mjs"
            if row_version is not None and local.exists():
                self._log.debug("liveware-sample download failed, reusing local: %s: %s",
                                type(exc).__name__, redact_display_text(exc))
                return row_version, d.sample_root / "app"
            raise

    async def _bootstrap(self) -> None:
        d = self._d
        # Retryable-vs-opt-out: a missing CLI, an absent token and a flaky
        # list_apps are all transient, but they used to `return`, which left the
        # sample dormant for the whole process lifetime (nothing re-enters
        # _bootstrap on its own). Raise instead so _start_attempt's
        # _START_RETRY_DELAYS_S ladder gets its turn; only a genuine opt-out
        # (disabled row, owner already has apps) returns.
        path = d.resolve_liveware_path()
        if not path:
            raise LivewareSampleError("liveware CLI not ready")
        token = d.resolve_token()
        if not token:
            raise LivewareSampleError("no ClawChat token available yet")
        apps = await d.list_apps()
        if apps.get("apps"):
            self._log.debug("liveware-sample user already has liveware apps; skip bootstrap")
            return

        # Serialize the bounded spawn->register->upsert sequence against any
        # other in-flight bootstrap/relaunch (see self._launch_lock docstring
        # in __init__). Intro delivery is intentionally OUTSIDE the lock: its
        # own retry loop can run for up to _INTRO_RETRY_DELAY_S * _INTRO_MAX_TRIES
        # (~10 minutes) and must not hold up other launch flows.
        async with self._launch_lock:
            gen = self._generation
            version, app_dir = await self._download(None)
            if self._bail_if_stale(gen):
                return
            self._server, port, server_drain = await start_sample_server(
                app_dir=app_dir, port=_DEFAULT_SAMPLE_PORT, spawn=d.spawn,
                agent_user_id=(d.resolve_agent_user_id() if d.resolve_agent_user_id else None))
            self._spawn_task(server_drain)
            if self._bail_if_stale(gen):
                return
            await liveware_login(liveware_path=path, token=token, exec=d.exec,
                                 account=self._account())
            if self._bail_if_stale(gen):
                return
            # Reuse an app we already own before minting another one. `app
            # create` is not idempotent and nothing here ever reconciled against
            # the liveware side, so every bootstrap that died past this point (no
            # row was written until the very end, see below) left one more orphan
            # app behind and ate into the owner's app quota. Best-effort: an
            # unreadable list falls through to `app create`.
            app_id = await liveware_app_find_by_name(
                liveware_path=path, name=LIVEWARE_SAMPLE_APP_NAME, exec=d.exec,
                log=self._log, account=self._account())
            if self._bail_if_stale(gen):
                return
            if app_id:
                self._log.debug(
                    "liveware-sample reusing existing liveware app %s", app_id)
            else:
                app_id = await liveware_app_create(
                    liveware_path=path, name=LIVEWARE_SAMPLE_APP_NAME, exec=d.exec,
                    account=self._account())
            # Persist the app id BEFORE the steps that can still fail - and with
            # NO bail point between `app create` and this write, which is the
            # whole point. Without this row a failure anywhere below left no row
            # at all, so the next boot ran _bootstrap again and created yet
            # another app; a "pending" row makes the next attempt resume through
            # _relaunch() with the same app id instead.
            d.store.upsert_liveware_sample(
                platform=d.platform, account_id=d.account_id, app_id=app_id,
                app_name=LIVEWARE_SAMPLE_APP_NAME, port=port, public_url=None,
                sample_version=version, status="pending")
            if self._bail_if_stale(gen):
                return
            public_url = await tunnel_bind(
                liveware_path=path, app_id=app_id, port=port, exec=d.exec,
                account=self._account())
            if self._bail_if_stale(gen):
                return
            if await self._ensure_tunnel_agent(path=path, deps=d, gen=gen):
                return
            # From here on we do NOT bail before persisting: once register_app
            # has created the app card, a crash of either child must not abort
            # the flow before the row is written (H8 fix). register -> upsert
            # -> watch, matching openclaw's ordering, so a mid-bootstrap crash
            # (e.g. the agent dying right after start_tunnel_agent returns, before
            # upsert) still yields a recoverable persisted row instead of an
            # orphaned app card with nothing for _delayed_relaunch to find.
            await d.register_app(name=LIVEWARE_SAMPLE_APP_NAME, app_id=app_id, url=public_url)
            d.store.upsert_liveware_sample(
                platform=d.platform, account_id=d.account_id, app_id=app_id,
                app_name=LIVEWARE_SAMPLE_APP_NAME, port=port, public_url=public_url,
                sample_version=version, status="active")
            self._watch_child(self._server)
            self._watch_child(self._tunnel)
        await self._deliver_intro()
        self._log.debug("liveware-sample bootstrap complete at %s", redact_display_text(public_url))

    async def _relaunch(self, row, *, may_reuse_agent: bool) -> None:
        """Resume from a persisted row.

        ``may_reuse_agent`` says whether an already-running `liveware agent`
        found by the status probe may be adopted instead of spawning our own.
        It is True only on the process-start path, where any running agent
        belongs to a PREVIOUS plugin process and adopting it is the point of
        the probe. It is False on the crash path, which runs moments after
        _kill_children() SIGKILLed our own agent: a probe that still reports
        "running" there is far more likely to be reporting stale or
        control-plane state than a live data plane, and believing it would
        leave us with no tunnel and no watcher until the next process start.
        Spawning a redundant agent is the cheaper mistake.
        """
        d = self._d
        # Both of these used to `return` and strand the sample until the next
        # process start; they are transient, so raise and let _start_attempt's
        # retry ladder run (see _bootstrap). Only a SUCCESSFUL list that no
        # longer contains the app is an opt-out.
        path = d.resolve_liveware_path()
        if not path:
            raise LivewareSampleError("liveware CLI not ready")
        apps = await d.list_apps()
        # The user deleting the app tile is an explicit opt-out - never reinstall.
        # Exception: a "pending" row was persisted mid-bootstrap, before the app
        # was ever registered with ClawChat, so its absence from this list means
        # "not registered yet", not "deleted" - disabling it here would strand
        # the app id forever.
        if row.status != "pending" and not any(
                a.get("app_id") == row.app_id for a in apps.get("apps", [])):
            d.store.update_liveware_sample_status(
                platform=d.platform, account_id=d.account_id,
                status="disabled", last_error="app removed by user")
            return

        # See _bootstrap for why this section is lock-serialized and intro
        # delivery is not.
        async with self._launch_lock:
            gen = self._generation
            version, app_dir = await self._download(row.sample_version)
            if self._bail_if_stale(gen):
                return
            self._server, port, server_drain = await start_sample_server(
                app_dir=app_dir, port=row.port or _DEFAULT_SAMPLE_PORT, spawn=d.spawn,
                agent_user_id=(d.resolve_agent_user_id() if d.resolve_agent_user_id else None))
            self._spawn_task(server_drain)
            if self._bail_if_stale(gen):
                return
            # Re-login before touching the CLI (same server -> login -> CLI-app
            # ordering as _bootstrap). The CLI keeps its credentials in
            # $HOME/.clawling, which is NOT under HERMES_HOME - a different
            # volume from the sqlite state holding the row that sent us down
            # this path. A container that persists HERMES_HOME but not $HOME
            # therefore comes back with a row AND a logged-out CLI, so every
            # tunnel_bind/start_tunnel_agent below fails auth until the
            # _START_RETRY_DELAYS_S ladder gives up - and the sample then never
            # returns for the whole process lifetime. `login` is idempotent;
            # best-effort, so a stale token still falls through to whatever
            # credentials the CLI already has.
            token = d.resolve_token()
            if token:
                try:
                    await liveware_login(liveware_path=path, token=token, exec=d.exec,
                                 account=self._account())
                except Exception as exc:  # noqa: BLE001
                    # Catch Exception, never BaseException: a CancelledError from
                    # stop() must keep propagating so children aren't orphaned.
                    self._log.warning(
                        "liveware-sample relaunch re-login failed; continuing with "
                        "cached CLI credentials: %s: %s",
                        type(exc).__name__, redact_display_text(exc, token))
                if self._bail_if_stale(gen):
                    return
            else:
                self._log.debug("liveware-sample no token; relaunch without re-login")
            # Kept AFTER the re-login above so the lookup runs against a CLI that
            # is actually authenticated: a pending row's app id came straight out
            # of `app create`'s parser and was never confirmed by the liveware
            # side, so prefer a by-name lookup - a mis-parsed id then self-heals
            # instead of failing every tunnel bind for the rest of this row's life.
            app_id = row.app_id
            if row.status == "pending":
                found = await liveware_app_find_by_name(
                    liveware_path=path, name=row.app_name, exec=d.exec, log=self._log,
                    account=self._account())
                if found and found != app_id:
                    self._log.warning(
                        "liveware-sample pending app id %s not listed; adopting %s",
                        app_id, found)
                    app_id = found
                if self._bail_if_stale(gen):
                    return
            public_url = await tunnel_bind(
                liveware_path=path, app_id=app_id, port=port, exec=d.exec,
                account=self._account())
            if self._bail_if_stale(gen):
                return
            if await self._ensure_tunnel_agent(
                    path=path, deps=d, gen=gen, may_reuse=may_reuse_agent):
                return
            # See _bootstrap: no bail between register/upsert (H8 fix) so a
            # crash of either child in this window can't orphan the row.
            # A pending row has never been registered with ClawChat (public_url is
            # None), so this condition also covers "register it for the first time".
            if public_url != row.public_url or app_id != row.app_id:
                await d.register_app(
                    name=row.app_name, app_id=app_id, url=public_url)
            d.store.upsert_liveware_sample(
                platform=d.platform, account_id=d.account_id, app_id=app_id,
                app_name=row.app_name, port=port, public_url=public_url,
                sample_version=version, status="active")
            self._watch_child(self._server)
            self._watch_child(self._tunnel)
        if row.intro_sent == 0:
            await self._deliver_intro()

    async def _ensure_tunnel_agent(
        self, *, path, deps, gen: int, may_reuse: bool = True,
    ) -> bool:
        """Make sure a `liveware agent` is up, reusing an external one if allowed.

        Shared by _bootstrap and _relaunch, which otherwise carried this block
        verbatim. Returns True when the caller must stop because the launch went
        stale, mirroring the `if self._bail_if_stale(gen): return` it replaces.

        When an external agent is adopted, self._tunnel stays None on purpose:
        we did not spawn that process and must not kill or wait on it. The cost
        is that its death is invisible to us until the next process start -
        there is no watcher to attach and, without a confirmed CLI contract, no
        safe way to re-probe. That gap is why may_reuse is False on the crash
        path; see _relaunch.
        """
        if may_reuse and await liveware_agent_is_running(
                liveware_path=path, exec=deps.exec, log=self._log,
                account=self._account()):
            self._log.info(
                "liveware-sample adopting an already-running liveware agent; "
                "this launch owns no tunnel child to watch")
            return False
        self._tunnel, agent_drain = await start_tunnel_agent(
            liveware_path=path, spawn=deps.spawn, account=self._account())
        self._spawn_task(agent_drain)
        return self._bail_if_stale(gen)

    def _watch_child(self, proc) -> None:
        """Attach a crash watcher to one of THIS launch's children. Called only
        after upsert (see _bootstrap/_relaunch) so a mid-bootstrap crash of a
        child spawned earlier in the flow can never bump the generation - and
        so trip _bail_if_stale - before the row has been persisted (the H8
        fix: openclaw attaches its equivalent watch at the same point, right
        after upsert). Deduped by proc id so the same child is never
        double-watched (which would let one crash be counted twice).

        If the child already exited during the awaits between its own spawn
        and this attach point, nothing else is driving its wait() future (a
        real/fake proc's exit is only observed by whatever already called
        kill()/reaped it) - so check proc.returncode here and, if already
        set, handle the crash once synchronously instead of awaiting
        proc.wait(), which could hang forever for an exit we didn't ourselves
        trigger. This mirrors openclaw's post-attach
        `exitCode != null || signalCode != null` check."""
        if proc is None or id(proc) in self._watched:
            return
        self._watched.add(id(proc))
        gen = self._generation
        if getattr(proc, "returncode", None) is not None:
            self._handle_child_exit(gen)
            return
        self._spawn_task(self._wait_and_handle_child_exit(proc, gen))

    async def _wait_and_handle_child_exit(self, proc, gen: int) -> None:
        try:
            await proc.wait()
        except asyncio.CancelledError:
            return
        self._handle_child_exit(gen)

    def _handle_child_exit(self, gen: int) -> None:
        """Crash-handling body shared by the live-watch path and the
        already-exited-at-attach-time path in _watch_child above.
        Generation-guarded so the same crash is never counted twice - e.g. if
        both children happen to have already exited by attach time, the
        first call's _kill_children bumps the generation and the second
        call's now-stale `gen` makes this a no-op."""
        if self._stopped or gen != self._generation:
            return
        self._kill_children()
        now = time.monotonic()
        self._restart_times = [t for t in self._restart_times if now - t < _RESTART_WINDOW_S]
        if len(self._restart_times) >= _MAX_RESTARTS_PER_WINDOW:
            self._d.store.update_liveware_sample_status(
                platform=self._d.platform, account_id=self._d.account_id,
                status="failed", last_error="sample process crash-looping; restart cap reached")
            self._log.warning("liveware-sample restart cap reached; marked failed")
            return
        n = len(self._restart_times)
        self._restart_times.append(now)
        delay = min(5 * 2 ** n, 60)
        self._spawn_task(self._delayed_relaunch(delay))

    async def _delayed_relaunch(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._stopped:
            return
        row = self._d.store.get_liveware_sample(
            platform=self._d.platform, account_id=self._d.account_id)
        if row is None or row.status == "disabled":
            return
        try:
            # Crash path: _kill_children() SIGKILLed our own agent seconds ago,
            # so a "running" probe here is untrustworthy. Always spawn a fresh
            # one - see _relaunch's docstring.
            await self._relaunch(row, may_reuse_agent=False)
        except Exception as exc:  # noqa: BLE001
            self._kill_children()
            self._log.warning("liveware-sample relaunch failed: %s: %s",
                              type(exc).__name__, redact_display_text(exc))
            self._d.store.update_liveware_sample_status(
                platform=self._d.platform, account_id=self._d.account_id,
                status="failed", last_error=redact_display_text(exc))

    async def _deliver_intro(self, try_index: int = 0) -> None:
        if self._stopped:
            return
        d = self._d
        delivered = False
        generation = self._generation
        try:
            language = resolve_owner_language(
                d.resolve_owner_locale() if d.resolve_owner_locale else None
            )
            delivered = await d.notify_owner(load_intro_text(d.sample_root / "app", language))
        except Exception as exc:  # noqa: BLE001
            self._log.debug("liveware-sample intro send error: %s: %s",
                            type(exc).__name__, redact_display_text(exc))
        if self._stopped or generation != self._generation:
            return
        if delivered:
            d.store.mark_liveware_sample_intro_sent(
                platform=d.platform, account_id=d.account_id)
            return
        if try_index + 1 >= _INTRO_MAX_TRIES:
            self._log.debug("liveware-sample intro not delivered; will retry next boot")
            return
        self._spawn_task(self._retry_intro(try_index + 1, generation=generation))

    async def _retry_intro(self, try_index: int, *, generation: int | None = None) -> None:
        if generation is None:
            generation = self._generation
        if self._stopped or generation != self._generation:
            return
        try:
            delay = (_INTRO_EARLY_RETRY_DELAYS_S[try_index - 1]
                     if 1 <= try_index <= len(_INTRO_EARLY_RETRY_DELAYS_S)
                     else _INTRO_RETRY_DELAY_S)
            await (self._d.intro_sleep or asyncio.sleep)(delay)
        except asyncio.CancelledError:
            return
        if self._stopped or generation != self._generation:
            return
        await self._deliver_intro(try_index)
