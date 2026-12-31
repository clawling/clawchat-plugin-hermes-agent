"""Conversational, adapter-driven hot-update of ClawChat skill markdown.

This module is the Python (Hermes) re-implementation of the cross-language
skill-update contract; this repo's end of the flow is documented in
``docs/skill-updates.md``.
It re-implements the semantics of the install-cli TypeScript reference
(``packages/core/src/skills/check-update.ts`` + ``installers/metadata.ts``)
WITHOUT taking any dependency on it.

Scope (deliberately narrow):
- Only ``SKILL.md`` markdown is ever fetched/written — never executable ``.py``
  tool code.
- The official source is a hard-coded constant; a trigger signal never carries
  a URL or ref. The git ref is derived locally from a target version, defaulting
  to ``main``.
- Writes are ALWAYS atomic (tmp + ``os.replace``). The registered SKILL.md is
  never deleted-then-written: ``hermes`` treats a missing registered file as
  stale and clears the registration.

The module owns no network policy of its own beyond a size cap + sha256 check;
the adapter owns the owner-consent flow and decides when to call ``apply``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from clawchat_gateway import atomic_file
from clawchat_gateway.state_lock import StateLockError, state_file_lock
from clawchat_gateway.hermes_home import hermes_home

logger = logging.getLogger(__name__)

# --- Fixed contract constants (other repos depend on these) -----------------

# Canonical official skill source. A trigger signal NEVER carries a URL; the
# adapter only ever fetches from this base. ``clawling`` is a public org so the
# raw fetch is unauthenticated.
OFFICIAL_SKILLS_BASE = (
    "https://raw.githubusercontent.com/clawling/clawchat-plugin-install-cli"
)
# Default git ref for the skills tree — an immutable ``skills-vX.Y.Z`` tag, not
# ``main``. The trigger signal is content-free, so nothing supplies a ref at
# runtime and this constant is the only one every fetch uses: on ``main`` a
# released agent would silently follow whatever landed in the skills tree
# since, including work in progress. (A ``ref_for_target_version`` helper once
# mapped a signalled version to a tag; no signal ever carried one, so it was
# removed rather than left as an unused second source of truth.)
#
# Moving the pin is therefore a deliberate plugin release: publish the new
# ``skills-vX.Y.Z`` tag in the install-cli repo, bump this constant, ship it.
# ``liveware_sample`` imports this same ref, so the pin covers the ``livewares``
# tree at that tag too.
DEFAULT_SKILLS_REF = "skills-v1.19.3"
# Defence in depth: refuse an absurdly large response before hashing/writing.
MAX_SKILL_BYTES = 256 * 1024
# Which host's skill set this plugin consumes from ``skills.<target>``.
TARGET = "hermes"
# Managed (writable) skills root, relative to ``$HERMES_HOME``.
MANAGED_DIRNAME = "clawchat-skills"
# How long an unanswered owner-consent prompt stays pending.
PENDING_TTL_SECONDS = 30 * 60

# A fetcher takes an absolute URL and returns the raw response bytes.
Fetcher = Callable[[str], bytes]


def bundled_skills_dir() -> Path:
    """The plugin's read-only bundled skills snapshot (plugin_root/skills)."""
    return Path(__file__).resolve().parents[1] / "skills"


def bundled_skill_ids() -> tuple[str, ...]:
    """Skill ids bundled with this plugin, discovered by scanning skills/."""
    try:
        return tuple(sorted(p.parent.name for p in bundled_skills_dir().glob("*/SKILL.md")))
    except OSError:
        return ()


class SkillUpdateError(Exception):
    """Raised on any manifest/skill validation or fetch failure."""


class SkillUpdateIncomplete(SkillUpdateError):
    """Local skills kept changing during the update; nothing was published."""

    def __init__(self, skill_ids: list[str]) -> None:
        super().__init__(f"skills changed during update: {', '.join(skill_ids)}")
        self.skill_ids = list(skill_ids)


# --- Version comparison (mirrors install-cli parseComparableVersion) --------

_VERSION_RE = re.compile(r"^(\d+(?:\.\d+){1,3})(?:-(\d+))?$")


def _parse_comparable_version(version: str) -> tuple[list[int], int]:
    match = _VERSION_RE.match(str(version or "").strip())
    if not match:
        raise SkillUpdateError(f"unsupported version: {version!r}")
    parts = [int(p) for p in match.group(1).split(".")]
    build = int(match.group(2)) if match.group(2) else 0
    return parts, build


def compare_version(a: str, b: str) -> int:
    """Return -1/0/1 for a<b / a==b / a>b. Matches install-cli ``compareVersions``."""
    left_parts, left_build = _parse_comparable_version(a)
    right_parts, right_build = _parse_comparable_version(b)
    width = max(len(left_parts), len(right_parts))
    for i in range(width):
        left = left_parts[i] if i < len(left_parts) else 0
        right = right_parts[i] if i < len(right_parts) else 0
        if left != right:
            return 1 if left > right else -1
    if left_build != right_build:
        return 1 if left_build > right_build else -1
    return 0


def is_version_older(current: str, candidate: str) -> bool:
    """True if ``current`` is strictly older than ``candidate``."""
    return compare_version(current, candidate) < 0


# --- Frontmatter parsing ----------------------------------------------------


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Parse the leading ``---`` YAML frontmatter block of a SKILL.md.

    Returns an empty dict when there is no frontmatter or it cannot be parsed.
    """
    if not text.startswith("---"):
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        return {}
    block = "\n".join(lines[1:end])
    try:
        from clawchat_gateway._yaml import safe_load

        data = safe_load(block) or {}
    except Exception:  # noqa: BLE001 — tolerate malformed frontmatter
        return {}
    return data if isinstance(data, dict) else {}


def skill_version(path: Path) -> str | None:
    """Read the frontmatter ``version`` of a SKILL.md file, or None."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    version = parse_frontmatter(text).get("version")
    if version is None:
        return None
    version = str(version).strip()
    return version or None


# --- Managed-dir layout -----------------------------------------------------


# ``hermes_home`` comes from the shared resolver, and must not be re-inlined
# here: the managed skills dir, its manifest and pending.json are per-profile
# MUTABLE state, so a bare ``os.environ["HERMES_HOME"]`` read pointed a
# multiplexed named profile at the DEFAULT profile's skill state — profiles
# consumed each other's pending approvals and installed updates into the wrong
# home. (It also restores the Windows-native default.)


def managed_skills_dir() -> Path:
    return hermes_home() / MANAGED_DIRNAME


def managed_skill_path(skill_id: str) -> Path:
    return managed_skills_dir() / skill_id / "SKILL.md"


def managed_manifest_path() -> Path:
    return managed_skills_dir() / "manifest.json"


def ensure_external_skills_dir() -> bool:
    """Idempotently list the managed dir in the host's ``skills.external_dirs``.

    Directories in ``skills.external_dirs`` (host config.yaml) are scanned into
    the system prompt's ``<available_skills>`` index and ``skills_list``, and
    the host treats them as externally owned (read-only for its autonomous
    skill lifecycle) — exactly the semantics of the managed dir. The entry is
    the **relative** form ``clawchat-skills``: the host resolves relative
    entries against ``HERMES_HOME``, so one value stays correct across
    containers and home relocations.

    Returns True when the config is known to contain the entry. Any failure
    (managed-config rejection, IO error, host API absent) is logged and
    swallowed — degraded behavior is today's behavior (qualified
    ``skill_view`` only), and the skill mechanism must never break load.
    """
    try:
        from hermes_cli.config import load_config, save_config

        config = load_config()
        if not isinstance(config, dict):
            config = {}
        skills_cfg = config.get("skills")
        if not isinstance(skills_cfg, dict):
            skills_cfg = {}
            config["skills"] = skills_cfg
        raw = skills_cfg.get("external_dirs")
        if isinstance(raw, str):
            dirs: list = [raw]
        elif isinstance(raw, list):
            dirs = list(raw)
        else:
            dirs = []
        if MANAGED_DIRNAME in (str(d).strip() for d in dirs):
            return True
        dirs.append(MANAGED_DIRNAME)
        skills_cfg["external_dirs"] = dirs
        save_config(config)
        logger.info(
            "clawchat added %s to skills.external_dirs (managed skills now "
            "appear in the host skills index)",
            MANAGED_DIRNAME,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — never let the skill mechanism crash load
        logger.warning("clawchat external skills dir config skipped: %s", exc)
        return False


def pending_path() -> Path:
    return managed_skills_dir() / "pending.json"


# --- Atomic IO --------------------------------------------------------------


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically (tmp in same dir + ``os.replace``).

    NEVER delete-then-write the destination: a transient missing file at a
    registered skill path makes ``hermes`` clear the registration.

    Opens the tmp file with ``newline=""`` for raw-byte fidelity: the bytes
    written to disk must exactly match the bytes that were downloaded and
    checksum-verified, because sha convergence (``local_skill_sha`` vs. the
    manifest ``sha256``) depends on it — with the default universal-newline
    translation, ``"\\n"`` would be rewritten to ``os.linesep`` on hosts where
    that differs from ``"\\n"``, permanently diverging the on-disk sha from the
    manifest sha and livelocking the update check as "needs update" forever.
    """
    atomic_file.atomic_write_text(path, text, newline="")


# --- Local managed manifest -------------------------------------------------


def _manifest_lock():
    return state_file_lock(managed_manifest_path())


def read_local_manifest() -> dict[str, str]:
    """Return ``{"<skill_id>": "<version>"}``; callers must hold _manifest_lock()."""
    try:
        text = managed_manifest_path().read_text(encoding="utf-8")
        data = json.loads(text)
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001 — a corrupt manifest reseeds from scratch
        logger.warning("clawchat skill manifest unreadable; treating as empty")
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int, float))}


def write_local_manifest(manifest: dict[str, str]) -> None:
    """Publish the manifest; callers must hold _manifest_lock()."""
    atomic_write_text(
        managed_manifest_path(),
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def _set_local_version(skill_id: str, version: str) -> None:
    with _manifest_lock():
        manifest = read_local_manifest()
        manifest[skill_id] = version
        write_local_manifest(manifest)


def local_skill_sha(skill_id: str) -> str | None:
    """sha256 hex of the managed SKILL.md raw bytes, or None when missing."""
    try:
        raw = managed_skill_path(skill_id).read_bytes()
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()


# --- Seeding managed skills from the bundled snapshot -----------------------


def seed_managed_skill(skill_id: str, bundled_path: Path) -> Path:
    """Ensure a writable managed copy of ``skill_id`` exists; return its path.

    Seeds the managed copy from the bundled snapshot when the managed file is
    missing, corrupt (no parseable version), or older than the bundled version.
    A managed file that is equal-or-newer is kept (it may already hold a
    hot-update). Errors other than lock failures fall back to the read-only
    bundled path. Lock failures propagate and prevent publication.
    """
    with _manifest_lock():
        bundled_path = Path(bundled_path)
        try:
            managed = managed_skill_path(skill_id)
            bundled_version = skill_version(bundled_path)
            managed_version = skill_version(managed) if managed.exists() else None

            need_seed = False
            if not managed.exists():
                need_seed = True
            elif managed_version is None:
                # Corrupt/unversioned managed file — reseed from bundled.
                need_seed = True
            elif bundled_version is not None and is_version_older(
                managed_version, bundled_version
            ):
                need_seed = True

            if need_seed:
                content = bundled_path.read_text(encoding="utf-8")
                atomic_write_text(managed, content)
                seeded_version = skill_version(managed) or bundled_version
                if seeded_version:
                    _set_local_version(skill_id, seeded_version)
                logger.info(
                    "clawchat seeded managed skill %s -> %s (version=%s)",
                    skill_id,
                    managed,
                    seeded_version,
                )
            else:
                # Managed kept; make sure the manifest reflects what is on disk.
                if managed_version and read_local_manifest().get(skill_id) != managed_version:
                    _set_local_version(skill_id, managed_version)
            return managed
        except StateLockError:
            raise
        except Exception:  # noqa: BLE001 — never let seeding break plugin load
            logger.warning(
                "clawchat managed-skill seeding failed for %s; using bundled path",
                skill_id,
                exc_info=True,
            )
            return bundled_path


# --- Remote source ----------------------------------------------------------


def _skills_base(ref: str) -> str:
    return f"{OFFICIAL_SKILLS_BASE.rstrip('/')}/{ref}/skills"


def manifest_url(ref: str = DEFAULT_SKILLS_REF) -> str:
    return f"{_skills_base(ref)}/manifest.json"


def skill_content_url(entry_path: str, ref: str = DEFAULT_SKILLS_REF) -> str:
    return f"{_skills_base(ref)}/{entry_path.lstrip('/')}"


def _default_fetch(url: str) -> bytes:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
        status = getattr(response, "status", 200)
        if status and int(status) >= 400:
            raise SkillUpdateError(f"fetch {url} returned status {status}")
        return response.read(MAX_SKILL_BYTES + 1)


@dataclass(frozen=True)
class SkillManifestEntry:
    version: str
    path: str
    sha256: str
    bytes: int


@dataclass(frozen=True)
class ParsedSkillsManifest:
    """Validated ``skills/manifest.json``: live entries + per-target tombstones."""

    skills: dict[str, dict[str, SkillManifestEntry]]
    removed: dict[str, tuple[str, ...]]


def _as_entry(value: Any, where: str) -> SkillManifestEntry:
    if not isinstance(value, dict):
        raise SkillUpdateError(f"skills manifest entry {where} is not an object")
    version = str(value.get("version") or "").strip()
    path = str(value.get("path") or "").strip()
    sha256 = str(value.get("sha256") or "").strip().lower()
    raw_bytes = value.get("bytes")
    if not version:
        raise SkillUpdateError(f"skills manifest entry {where} missing version")
    if not path:
        raise SkillUpdateError(f"skills manifest entry {where} missing path")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise SkillUpdateError(f"skills manifest entry {where} has invalid sha256")
    if not isinstance(raw_bytes, int) or isinstance(raw_bytes, bool) or raw_bytes < 0:
        raise SkillUpdateError(f"skills manifest entry {where} has invalid bytes")
    return SkillManifestEntry(version=version, path=path, sha256=sha256, bytes=raw_bytes)


def parse_skills_manifest(text: str) -> ParsedSkillsManifest:
    """Parse + validate the raw ``skills/manifest.json`` text."""
    try:
        parsed = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise SkillUpdateError(f"failed to parse skills manifest: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SkillUpdateError("skills manifest must be a JSON object")
    if parsed.get("schema") != 1:
        raise SkillUpdateError(
            f"unsupported skills manifest schema: {parsed.get('schema')!r}"
        )
    skills = parsed.get("skills")
    if not isinstance(skills, dict):
        raise SkillUpdateError("skills manifest missing `skills`")
    out: dict[str, dict[str, SkillManifestEntry]] = {}
    for target, entries in skills.items():
        if not isinstance(entries, dict):
            raise SkillUpdateError(f"skills manifest target {target} is not an object")
        out[target] = {
            skill_id: _as_entry(entry, f"{target}.{skill_id}")
            for skill_id, entry in entries.items()
        }

    removed: dict[str, tuple[str, ...]] = {}
    removed_raw = parsed.get("removed")
    if removed_raw is not None:
        if not isinstance(removed_raw, dict):
            raise SkillUpdateError("skills manifest `removed` must be an object")
        for target, ids in removed_raw.items():
            if not isinstance(ids, list) or not all(
                isinstance(i, str) and i.strip() for i in ids
            ):
                raise SkillUpdateError(
                    f"skills manifest removed[{target}] must be a list of skill ids"
                )
            cleaned = tuple(i.strip() for i in ids)
            for skill_id in cleaned:
                if skill_id in out.get(target, {}):
                    raise SkillUpdateError(
                        f"skill {target}.{skill_id} is in both skills and removed"
                    )
            removed[str(target)] = cleaned
    return ParsedSkillsManifest(skills=out, removed=removed)


def _fetch_text(url: str, fetcher: Fetcher) -> str:
    try:
        raw = fetcher(url)
    except SkillUpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SkillUpdateError(f"fetch {url} failed: {exc}") from exc
    if len(raw) > MAX_SKILL_BYTES:
        raise SkillUpdateError(
            f"response {url} is over the {MAX_SKILL_BYTES} byte cap"
        )
    return raw.decode("utf-8")


@dataclass(frozen=True)
class PendingSkillUpdate:
    """One skill whose content differs from the official source."""

    skill_id: str
    current: str | None
    target: str
    path: str
    sha256: str
    bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "current": self.current,
            "target": self.target,
            "path": self.path,
            "sha256": self.sha256,
            "bytes": self.bytes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingSkillUpdate":
        return cls(
            skill_id=str(data["skill_id"]),
            current=(data.get("current") if data.get("current") is None else str(data.get("current"))),
            target=str(data["target"]),
            path=str(data["path"]),
            sha256=str(data["sha256"]),
            bytes=int(data["bytes"]),
        )


@dataclass(frozen=True)
class PendingSkillRemoval:
    """One locally installed skill tombstoned by the official source."""

    skill_id: str
    current: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"skill_id": self.skill_id, "current": self.current}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingSkillRemoval":
        current = data.get("current")
        return cls(
            skill_id=str(data["skill_id"]),
            current=None if current is None else str(current),
        )


@dataclass
class SkillCheckResult:
    updates: list[PendingSkillUpdate] = field(default_factory=list)
    removals: list[PendingSkillRemoval] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.updates or self.removals)


def check_skill_update(
    *,
    fetcher: Fetcher | None = None,
    ref: str | None = None,
    local_manifest: dict[str, str] | None = None,
    local_sha: Callable[[str], str | None] | None = None,
) -> SkillCheckResult:
    """Fetch the official manifest; report skills to converge and to remove.

    Convergence is sha-based: a skill whose LOCAL managed file bytes hash
    differently from the manifest entry (or is missing) is an update — this
    covers upgrades, rollbacks, and same-version content fixes alike. A skill
    listed in ``removed[hermes]`` that is locally installed (per the local
    manifest) and not bundled is reported for removal. Raises
    ``SkillUpdateError`` on any manifest problem.
    """
    fetch = fetcher or _default_fetch
    use_ref = ref or DEFAULT_SKILLS_REF
    local = local_manifest if local_manifest is not None else read_local_manifest()
    sha_of = local_sha or local_skill_sha
    text = _fetch_text(manifest_url(use_ref), fetch)
    manifest = parse_skills_manifest(text)
    target_skills = manifest.skills.get(TARGET)
    if target_skills is None:
        raise SkillUpdateError(f"skills manifest has no entry for target {TARGET}")

    updates: list[PendingSkillUpdate] = []
    for skill_id, entry in target_skills.items():
        if sha_of(skill_id) == entry.sha256:
            continue
        updates.append(
            PendingSkillUpdate(
                skill_id=skill_id,
                current=local.get(skill_id),
                target=entry.version,
                path=entry.path,
                sha256=entry.sha256,
                bytes=entry.bytes,
            )
        )

    removals: list[PendingSkillRemoval] = []
    for skill_id in manifest.removed.get(TARGET, ()):
        if skill_id in bundled_skill_ids():
            logger.warning(
                "clawchat ignoring tombstone for bundled skill %s", skill_id
            )
            continue
        if skill_id not in local:
            continue
        removals.append(
            PendingSkillRemoval(skill_id=skill_id, current=local.get(skill_id))
        )
    return SkillCheckResult(updates=updates, removals=removals)


def fetch_skill_markdown(
    update: PendingSkillUpdate,
    *,
    fetcher: Fetcher | None = None,
    ref: str | None = None,
) -> str:
    """Download + integrity-check one skill markdown file.

    Validates: size cap, exact sha256 (lowercase hex) against the manifest
    entry, and frontmatter ``name == skill_id`` and ``version == entry.target``.
    Raises ``SkillUpdateError`` on any mismatch.
    """
    fetch = fetcher or _default_fetch
    use_ref = ref or DEFAULT_SKILLS_REF
    url = skill_content_url(update.path, use_ref)
    try:
        raw = fetch(url)
    except SkillUpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SkillUpdateError(f"fetch {url} failed: {exc}") from exc
    if len(raw) > MAX_SKILL_BYTES:
        raise SkillUpdateError(
            f"skill {update.path} is {len(raw)} bytes, over the {MAX_SKILL_BYTES} cap"
        )
    digest = hashlib.sha256(raw).hexdigest()
    if digest != update.sha256.lower():
        raise SkillUpdateError(
            f"skill {update.path} sha256 mismatch: got {digest}, expected {update.sha256}"
        )
    text = raw.decode("utf-8")
    front = parse_frontmatter(text)
    name = str(front.get("name") or "").strip()
    version = str(front.get("version") or "").strip()
    if name != update.skill_id:
        raise SkillUpdateError(
            f"skill {update.path} frontmatter name {name!r} != expected {update.skill_id!r}"
        )
    if version != update.target:
        raise SkillUpdateError(
            f"skill {update.path} frontmatter version {version!r} != expected {update.target!r}"
        )
    return text


def apply_skill_update(
    updates: list[PendingSkillUpdate],
    *,
    fetcher: Fetcher | None = None,
    ref: str | None = None,
) -> list[str]:
    """Fetch, validate, then atomically overwrite the managed SKILL.md files.

    Validates EVERY update before writing ANY (all-or-nothing on validation),
    then writes each managed file atomically (tmp + ``os.replace``) and updates
    the local manifest. Idempotent: an update whose target is already the local
    version is skipped. Returns the list of applied skill ids.
    """
    if not updates:
        return []

    # Downloads and validation run outside the manifest lock so a slow fetch
    # never makes other processes time out on it. Under the lock the local
    # state is re-read before publishing; a skill that diverged after the
    # unlocked check gets one more unlocked fetch. If it still is not covered,
    # nothing is published and the caller sees SkillUpdateIncomplete.
    fetched: dict[str, str] = {}
    missing: list[str] = []
    for _round in range(2):
        for update in updates:
            if update.skill_id in fetched or local_skill_sha(update.skill_id) == update.sha256:
                continue
            fetched[update.skill_id] = fetch_skill_markdown(update, fetcher=fetcher, ref=ref)

        with _manifest_lock():
            local = read_local_manifest()
            manifest_changed = False
            staged: list[tuple[PendingSkillUpdate, str]] = []
            missing = []
            for update in updates:
                if local_skill_sha(update.skill_id) == update.sha256:
                    # Idempotent: on-disk bytes already converged to the manifest.
                    # Keep the local manifest's version in sync anyway.
                    if local.get(update.skill_id) != update.target:
                        local[update.skill_id] = update.target
                        manifest_changed = True
                    continue
                content = fetched.get(update.skill_id)
                if content is None:
                    missing.append(update.skill_id)
                    continue
                staged.append((update, content))
            if missing:
                continue  # Publish nothing; fetch the diverged skills unlocked.

            applied: list[str] = []
            for update, content in staged:
                atomic_write_text(managed_skill_path(update.skill_id), content)
                local[update.skill_id] = update.target
                applied.append(update.skill_id)
            if applied or manifest_changed:
                write_local_manifest(local)
            if applied:
                logger.info("clawchat applied skill updates: %s", applied)
            return applied

    logger.warning("clawchat skill update incomplete; skills changed during update: %s", missing)
    raise SkillUpdateIncomplete(missing)


def apply_skill_removal(removals: list[PendingSkillRemoval]) -> list[str]:
    """Delete managed files + local manifest entries for tombstoned skills.

    This is the ONE legitimate delete of a registered skill path: the Hermes
    host lazily clears a registration whose file is missing, and the next
    plugin load skips manifest-absent ids. Bundled ids are refused (deleting
    them would only trigger a reseed). Idempotent: an already-absent file
    still clears the manifest entry. Returns the removed skill ids.
    """
    with _manifest_lock():
        if not removals:
            return []
        local = read_local_manifest()
        removed: list[str] = []
        for removal in removals:
            skill_id = removal.skill_id
            if skill_id in bundled_skill_ids():
                logger.warning("clawchat refusing to remove bundled skill %s", skill_id)
                continue
            skill_path = managed_skill_path(skill_id)
            try:
                skill_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning(
                    "clawchat could not delete managed skill %s", skill_id, exc_info=True
                )
                continue
            try:
                skill_path.parent.rmdir()
            except OSError:
                pass  # non-empty or already gone — best-effort
            local.pop(skill_id, None)
            removed.append(skill_id)
        if removed:
            write_local_manifest(local)
            logger.info("clawchat removed tombstoned skills: %s", removed)
        return removed


def apply_bundled_tombstones() -> list[str]:
    """Delete managed copies of ids tombstoned by the bundled manifest snapshot.

    Load-time counterpart of the dynamic removal path: stale ids left in the
    managed dir from before a rename must not be re-registered on every load.
    """
    with _manifest_lock():
        manifest_path = bundled_skills_dir() / "manifest.json"
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception:  # noqa: BLE001 — a bad snapshot must never break load
            logger.warning("clawchat bundled manifest snapshot unreadable; skipping tombstones")
            return []
        if not isinstance(data, dict):
            logger.warning("clawchat bundled manifest snapshot is not an object; skipping tombstones")
            return []
        removed_raw = data.get("removed", {})
        ids = removed_raw.get(TARGET, []) if isinstance(removed_raw, dict) else []
        bundled = set(bundled_skill_ids())
        local = read_local_manifest()
        removals = [
            PendingSkillRemoval(skill_id=str(skill_id), current=local.get(str(skill_id)))
            for skill_id in ids
            if isinstance(skill_id, str)
            and skill_id not in bundled
            and (skill_id in local or managed_skill_path(skill_id).exists())
        ]
        return apply_skill_removal(removals)


# --- Host hot-registration ---------------------------------------------------

# The host's ``ctx.register_skill``, captured at plugin load. Registration is a
# plain registry write on the Hermes side, so calling it after load is safe and
# makes a just-applied skill resolvable via ``skill_view`` without a restart.
_skill_registrar: Callable[..., None] | None = None


def set_skill_registrar(registrar: Callable[..., None] | None) -> None:
    """Capture ``ctx.register_skill`` for post-apply hot registration."""
    global _skill_registrar
    _skill_registrar = registrar if callable(registrar) else None


def skill_description(path: Path) -> str:
    """Frontmatter ``description`` of a SKILL.md, or empty string."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    description = parse_frontmatter(text).get("description")
    return str(description).strip() if description else ""


def hot_register_new_skills(updates: list[PendingSkillUpdate]) -> list[str]:
    """Register brand-new applied skills with the host; returns registered ids.

    Only skills the local manifest had never seen (``current is None``) need
    registration — pre-existing ids were registered at plugin load and their
    managed file was overwritten in place. Per-skill failures are logged and
    skipped so one bad skill can never break the consent flow.
    """
    registrar = _skill_registrar
    if registrar is None:
        return []
    registered: list[str] = []
    for update in updates:
        if update.current is not None:
            continue
        path = managed_skill_path(update.skill_id)
        try:
            registrar(update.skill_id, path, description=skill_description(path))
        except Exception as exc:  # noqa: BLE001 — never break the consent flow
            logger.warning(
                "clawchat hot-register failed for skill %s: %s", update.skill_id, exc
            )
            continue
        registered.append(update.skill_id)
    return registered


def clear_host_skills_index_cache() -> None:
    """Drop the host's rendered ``<available_skills>`` index cache.

    The host rebuilds the index from the filesystem (including
    ``skills.external_dirs``) on the next session, but only after its
    in-process LRU is invalidated — without this, a just-applied or
    just-removed managed skill stays invisible until a restart. Safe no-op
    outside a Hermes host process.
    """
    try:
        from agent.prompt_builder import clear_skills_system_prompt_cache

        clear_skills_system_prompt_cache()
    except Exception as exc:  # noqa: BLE001 — never break the consent flow
        logger.debug("clawchat skills index cache clear skipped: %s", exc)


# --- Owner-consent classification -------------------------------------------

# Whole replies, already normalized (lowercase, no whitespace or apostrophes).
# Matching is exact per segment, never "contains": 「不更新」 contains 「更新」.
# 「是」 / 「要」 are left out: they often answer some other question from the agent.
# Keep in step with the OpenClaw plugin and tests/fixtures/skill_consent_vectors.json.
_AFFIRM_EXACT = {
    "更新", "更新吧", "更新一下", "帮我更新", "帮我更新一下", "请更新", "要更新", "我要更新", "现在更新", "立即更新",
    "马上更新", "可以更新", "好的更新", "ok更新", "确认", "确认更新", "我确认", "确定", "确定更新", "同意",
    "同意更新", "我同意", "升级", "升级吧", "确认升级", "同意升级", "可以升级", "好", "好的", "好的好的", "好啊",
    "行", "可以", "可以的", "可以啊", "yes", "y", "ok", "okay", "sure",
    "update", "confirm",
}
_DENY_EXACT = {
    "取消", "取消吧", "取消更新", "取消升级", "不", "不了", "否", "不要", "不要了", "不要更新", "不要升级",
    "不用", "不用了", "不用更新", "不用升级", "不必", "不必了", "不需要", "不需要更新", "不需要升级", "不想更新",
    "不想升级", "不更新", "不更新了", "我不更新", "不升级", "不升级了", "不同意", "我不同意", "不同意更新", "不可以",
    "不可以更新", "不行", "不好", "别", "别了", "别更新", "别更新了", "别升级", "別更新", "先不", "先不要",
    "先不用", "先不更新", "先不升级", "先别", "先别更新", "先别升级", "先別更新", "暂不", "暂不更新", "暂不升级",
    "暫不更新", "暂时不", "暂时不要", "暂时不用", "暂时不更新", "暂时不升级", "现在不更新", "今天不更新", "以后再说",
    "以后再更新", "以后再升级", "下次再说", "下次再更新", "晚点再说", "晚点再更新", "拒绝", "拒绝更新", "算了",
    "算了吧", "忽略", "跳过", "no", "n", "nope", "notok", "notnow", "noupdate",
    "dontupdate", "donotupdate", "cancel", "deny", "skip",
}
# Courtesy segments that carry no answer of their own (「不用了，谢谢」).
_POLITE_EXACT = {
    "谢谢", "谢谢你", "thanks", "thankyou",
}

_CONSENT_SEPARATORS = re.compile(r"""[\r\n。.!！,，、~～;；:：…·"“”「」『』()（）【】\[\]]+""")
_CONSENT_IGNORED = re.compile(r"[\s'‘’]+")


def classify_consent(text: str) -> str:
    """Conservatively classify an owner reply as affirm / deny / ambiguous.

    The reply is split on punctuation, and every segment must be a known answer
    of the same polarity. Questions, mixed answers and anything unrecognized are
    ``ambiguous``, so they are NOT consumed and flow to the normal LLM.
    """
    normalized = str(text or "").lower()
    if "?" in normalized or "？" in normalized:
        return "ambiguous"
    segments = {
        _CONSENT_IGNORED.sub("", part) for part in _CONSENT_SEPARATORS.split(normalized)
    } - _POLITE_EXACT - {""}
    if not segments:
        return "ambiguous"
    if segments <= _AFFIRM_EXACT:
        return "affirm"
    if segments <= _DENY_EXACT:
        return "deny"
    return "ambiguous"


# --- Pending-consent record (in-memory mirror + small file) -----------------


def _describe_update(update: PendingSkillUpdate) -> str:
    if update.current is None:
        return f"「{update.skill_id}」v— → v{update.target}"
    try:
        cmp = compare_version(update.current, update.target)
    except SkillUpdateError:
        cmp = -1
    if cmp == 0:
        return f"「{update.skill_id}」v{update.target}(内容修订)"
    if cmp > 0:
        return f"「{update.skill_id}」v{update.current} → v{update.target}(回滚)"
    return f"「{update.skill_id}」v{update.current} → v{update.target}"


@dataclass
class PendingConsent:
    updates: list[PendingSkillUpdate]
    owner_user_id: str
    chat_id: str
    created_at: float = field(default_factory=time.time)
    ttl_seconds: float = PENDING_TTL_SECONDS
    removals: list[PendingSkillRemoval] = field(default_factory=list)

    def is_expired(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return now - self.created_at > self.ttl_seconds

    def summary(self) -> str:
        return "、".join(_describe_update(u) for u in self.updates)

    def removal_summary(self) -> str:
        return "、".join(f"「{r.skill_id}」" for r in self.removals)

    def to_dict(self) -> dict[str, Any]:
        return {
            "updates": [u.to_dict() for u in self.updates],
            "owner_user_id": self.owner_user_id,
            "chat_id": self.chat_id,
            "created_at": self.created_at,
            "ttl_seconds": self.ttl_seconds,
            "removals": [r.to_dict() for r in self.removals],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingConsent":
        return cls(
            updates=[PendingSkillUpdate.from_dict(u) for u in data.get("updates", [])],
            owner_user_id=str(data.get("owner_user_id") or ""),
            chat_id=str(data.get("chat_id") or ""),
            created_at=float(data.get("created_at") or time.time()),
            ttl_seconds=float(data.get("ttl_seconds") or PENDING_TTL_SECONDS),
            removals=[PendingSkillRemoval.from_dict(r) for r in data.get("removals", [])],
        )


def write_pending(pending: PendingConsent) -> None:
    atomic_write_text(
        pending_path(),
        json.dumps(pending.to_dict(), ensure_ascii=False, indent=2) + "\n",
    )


def read_pending() -> PendingConsent | None:
    try:
        text = pending_path().read_text(encoding="utf-8")
        data = json.loads(text)
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001
        logger.warning("clawchat pending skill-update record unreadable; clearing")
        clear_pending()
        return None
    if not isinstance(data, dict) or not (data.get("updates") or data.get("removals")):
        return None
    try:
        return PendingConsent.from_dict(data)
    except Exception:  # noqa: BLE001
        return None


def clear_pending() -> None:
    try:
        pending_path().unlink()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("clawchat could not clear pending skill-update record")
