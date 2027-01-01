from __future__ import annotations

import logging
import sys
from copy import copy
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger(__name__)


def _plugin_dir() -> Path:
    return Path(__file__).resolve().parent


# Hermes loads this plugin as ``hermes_plugins.clawchat`` and only sets up
# its ``__path__`` for relative submodule imports. The plugin's own helpers
# reach for the package via absolute imports, so the plugin root must be on
# ``sys.path``.
_PLUGIN_ROOT = str(_plugin_dir())
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

from clawchat_gateway.api_client import redact_display_text


def _setup_clawchat_platform() -> None:
    from clawchat_gateway.setup import setup_clawchat_platform

    setup_clawchat_platform()


def _hermes_home() -> Path:
    from clawchat_gateway.hermes_home import hermes_home

    return hermes_home()


def _clawchat_home_extra() -> dict:
    config_path = _hermes_home() / "config.yaml"
    try:
        from clawchat_gateway._yaml import safe_load

        data = safe_load(config_path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.debug(
            "ClawChat could not read Hermes config.yaml for registry check: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )
        return {}

    platform_block = (data.get("platforms") or {}).get("clawchat") or {}
    if not isinstance(platform_block, dict):
        return {}
    extra = platform_block.get("extra") or {}
    return extra if isinstance(extra, dict) else {}


def _clawchat_platform_config_with_home_extra(config):
    """Merge config.yaml ClawChat extra into sparse plugin PlatformConfig values.

    Hermes v0.12 can load gateway config before user plugin platform names are
    registered. In that path the dynamic platform may be enabled but its
    ``extra`` block is empty. Once the plugin is registered, use the canonical
    config.yaml data as a fallback while letting explicit runtime config win.
    """
    home_extra = _clawchat_home_extra()
    current_extra = getattr(config, "extra", None) or {}
    if not home_extra:
        return config
    if not isinstance(current_extra, dict):
        current_extra = {}

    merged_extra = dict(home_extra)
    for key, value in current_extra.items():
        if value is None or value == "":
            continue
        merged_extra[key] = value

    if merged_extra == current_extra:
        return config

    try:
        merged_config = copy(config)
        merged_config.extra = merged_extra
        return merged_config
    except Exception:
        return SimpleNamespace(extra=merged_extra)


def _clawchat_env_enablement() -> dict | None:
    """Seed the platform config Hermes builds for the profile it is serving.

    Reads go through ``config._get_env``, never bare ``os.getenv``. Hermes calls
    this while constructing each profile inside a multiplexed process, where the
    process environment belongs to the DEFAULT profile: a raw read here handed a
    named profile the default profile's home conversation (or none at all), so
    home-channel delivery went to the wrong chat or silently vanished.
    """
    from clawchat_gateway.api_client import DEFAULT_BASE_URL, DEFAULT_WEBSOCKET_URL
    from clawchat_gateway.config import _get_env

    seed = {
        "base_url": _get_env("CLAWCHAT_BASE_URL") or DEFAULT_BASE_URL,
        "websocket_url": (
            _get_env("CLAWCHAT_WEBSOCKET_URL", "CLAWCHAT_WS_URL") or DEFAULT_WEBSOCKET_URL
        ),
    }
    home_channel = _get_env("CLAWCHAT_HOME_CHANNEL")
    if not home_channel:
        return seed

    home = {
        "chat_id": home_channel,
        "name": _get_env("CLAWCHAT_HOME_CHANNEL_NAME") or "ClawChat",
    }
    thread_id = _get_env("CLAWCHAT_HOME_CHANNEL_THREAD_ID")
    if thread_id:
        home["thread_id"] = thread_id
    seed["home_channel"] = home
    return seed


def _clawchat_dependencies_available() -> bool:
    try:
        import websockets  # noqa: F401
    except ImportError:
        return False
    return True


def _clawchat_connection_configured(config=None) -> bool:
    from clawchat_gateway.config import ClawChatConfig

    platform_config = (
        _clawchat_platform_config_with_home_extra(config)
        if config is not None
        else SimpleNamespace(extra=_clawchat_home_extra())
    )
    clawchat_config = ClawChatConfig.from_platform_config(platform_config)
    return bool(clawchat_config.websocket_url and clawchat_config.token)


def _clawchat_can_start(config=None) -> bool:
    from clawchat_gateway.config import ClawChatConfig

    platform_config = (
        _clawchat_platform_config_with_home_extra(config)
        if config is not None
        else SimpleNamespace(extra=_clawchat_home_extra())
    )
    clawchat_config = ClawChatConfig.from_platform_config(platform_config)
    return bool(clawchat_config.websocket_url)


def _check_clawchat_platform_requirements() -> bool:
    return _clawchat_dependencies_available()


def _validate_clawchat_platform_config(config) -> bool:
    if not _clawchat_dependencies_available():
        return False

    from clawchat_gateway.config import ClawChatConfig

    merged_config = _clawchat_platform_config_with_home_extra(config)
    clawchat_config = ClawChatConfig.from_platform_config(merged_config)
    configured = bool(clawchat_config.websocket_url)
    if not configured:
        logger.warning(
            "ClawChat platform config incomplete: websocket_url=%s token=%s hermes_home=%s",
            bool(clawchat_config.websocket_url),
            bool(clawchat_config.token),
            _hermes_home(),
        )
    return configured


def _create_clawchat_adapter(config):
    from clawchat_gateway.adapter import ClawChatAdapter

    return ClawChatAdapter(_clawchat_platform_config_with_home_extra(config))


async def _clawchat_standalone_send(
    pconfig,
    chat_id,
    message,
    *,
    thread_id=None,
    media_files=None,
    force_document=False,
):
    """``PlatformEntry.standalone_sender_fn`` for ClawChat.

    Lets ``hermes send`` / ``deliver=clawchat`` cron jobs deliver when the
    gateway is not running in this process (the live-adapter path is tried
    first by ``tools.send_message_tool._send_via_adapter``).
    """
    from clawchat_gateway.standalone_send import standalone_send

    return await standalone_send(
        _clawchat_platform_config_with_home_extra(pconfig),
        chat_id,
        message,
        thread_id=thread_id,
        media_files=media_files,
        force_document=force_document,
    )


def _patch_send_message_target_parser() -> None:
    """Teach Hermes' built-in send_message tool ClawChat conversation ids.

    Hermes keeps target parsing inside ``tools.send_message_tool``. Plugin
    platforms can register adapters without changing Hermes source, but the
    built-in parser must still recognize platform-specific explicit ids before
    it reaches the registered adapter. Keep this patch narrowly scoped to
    ``clawchat:cnv_...`` and delegate every other target to Hermes' original
    parser.
    """
    try:
        from tools import send_message_tool
    except Exception as exc:
        logger.debug(
            "ClawChat could not patch send_message target parser: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )
        return

    original = getattr(send_message_tool, "_parse_target_ref", None)
    if not callable(original) or getattr(original, "_clawchat_target_patch", False):
        return

    def _parse_target_ref_with_clawchat(platform_name: str, target_ref: str):
        platform = str(platform_name or "").strip().lower()
        target = str(target_ref or "").strip()
        if platform == "clawchat" and target.startswith("cnv_"):
            return target, None, True
        return original(platform_name, target_ref)

    _parse_target_ref_with_clawchat._clawchat_target_patch = True
    _parse_target_ref_with_clawchat._clawchat_original = original
    send_message_tool._parse_target_ref = _parse_target_ref_with_clawchat


async def _send_clawchat_media_via_live_adapter(
    platform,
    pconfig,
    chat_id: str,
    message: str,
    *,
    thread_id=None,
    media_files=None,
    force_document=False,
):
    from clawchat_gateway.terminal_send import explicit_tool_send, get_clawchat_sender

    adapter = get_clawchat_sender()
    if adapter is None:
        # Out-of-process `hermes send` / cron delivery: no gateway runner in
        # this process. The standalone path uploads media over REST and sends
        # the frame on an ephemeral WS connection.
        return await _clawchat_standalone_send(
            pconfig,
            chat_id,
            message,
            thread_id=thread_id,
            media_files=media_files,
            force_document=force_document,
        )

    metadata = {"_clawchat_immediate_media_send": True}
    if thread_id:
        metadata["thread_id"] = thread_id
    try:
        with explicit_tool_send():
            result = await adapter.send(
                chat_id=chat_id,
                content=message,
                metadata=metadata,
                media_files=media_files or [],
                _clawchat_media_files_validated=True,
                _clawchat_force_document=bool(force_document),
            )
    except Exception as exc:
        return {"error": f"Plugin platform send failed: {type(exc).__name__}: {redact_display_text(exc)}"}
    if result.success:
        return {"success": True, "message_id": result.message_id}
    return {"error": f"Adapter send failed: {redact_display_text(result.error)}"}


def _patch_send_message_media_delivery() -> None:
    """Let Hermes' built-in send_message deliver ClawChat MEDIA attachments.

    Hermes owns ``send_message`` and currently hard-codes native media branches
    for built-in platforms before the generic plugin adapter path. Route
    ClawChat media delivery through the adapter; text-only delivery continues
    through Hermes' original implementation. Non-owner ClawChat turns cannot
    route attachments to other platforms or local attachments to ClawChat.
    """
    try:
        from tools import send_message_tool
    except Exception as exc:
        logger.debug(
            "ClawChat could not patch send_message media delivery: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )
        return

    original = getattr(send_message_tool, "_send_to_platform", None)
    if not callable(original) or getattr(original, "_clawchat_media_patch", False):
        return

    async def _send_to_platform_with_clawchat_media(
        platform,
        pconfig,
        chat_id,
        message,
        thread_id=None,
        media_files=None,
        force_document=False,
        **kwargs,
    ):
        from clawchat_gateway import host_tools_guard, local_paths

        platform_name = getattr(platform, "value", str(platform))
        if platform_name == "clawchat":
            from gateway.platforms import base

            if not hasattr(base, "MEDIA_EXTENSIONLESS_TAG_RE"):
                from clawchat_gateway.adapter import _legacy_extra_media

                # Old send_message calls the base extractor directly. Validate
                # residual tags before the turn's attachment checks below.
                extras, message = _legacy_extra_media(message, is_voice=False)
                if extras:
                    media_files = list(media_files or [])
                    seen = {
                        item[0] if isinstance(item, (tuple, list)) else item
                        for item in media_files
                    }
                    media_files.extend(item for item in extras if item[0] not in seen)
        if (
            media_files and platform_name != "clawchat"
            and host_tools_guard._session_turn() == "other"
        ):
            return {"error": local_paths.ATTACHMENT_REFUSAL}
        if (
            media_files
            and host_tools_guard._session_turn() == "other"
            and not local_paths.turn_allows_local_paths()
        ):
            references = [
                item[0] if isinstance(item, (tuple, list)) else item
                for item in media_files
            ]
            if any(
                isinstance(ref, str) and not ref.strip().lower().startswith(("http://", "https://"))
                for ref in references
            ):
                return {"error": local_paths.LOCAL_PATH_REFUSAL}
        if platform_name == "clawchat" and media_files:
            return await _send_clawchat_media_via_live_adapter(
                platform,
                pconfig,
                chat_id,
                message,
                thread_id=thread_id,
                media_files=media_files,
                force_document=force_document,
            )
        if platform_name == "clawchat":
            # A send_message call is an explicit send, never the turn's
            # follow-up reply: keep a mention's terminal marker from eating it.
            from clawchat_gateway.terminal_send import explicit_tool_send

            with explicit_tool_send():
                return await original(
                    platform,
                    pconfig,
                    chat_id,
                    message,
                    thread_id=thread_id,
                    media_files=media_files,
                    force_document=force_document,
                    **kwargs,
                )
        return await original(
            platform,
            pconfig,
            chat_id,
            message,
            thread_id=thread_id,
            media_files=media_files,
            force_document=force_document,
            **kwargs,
        )

    _send_to_platform_with_clawchat_media._clawchat_media_patch = True
    _send_to_platform_with_clawchat_media._clawchat_original = original
    send_message_tool._send_to_platform = _send_to_platform_with_clawchat_media


def _migrate_legacy_config_tokens() -> None:
    """Best-effort migration of legacy config.yaml tokens into env/.env.

    Old plugin configs stored the auth token under extra.token; the current
    plugin reads tokens only from env/.env/SQLite. Run once at plugin load so an
    upgraded config still connects. Never let a failure break registration.
    """
    try:
        from clawchat_gateway.activate import migrate_legacy_config_tokens

        migrate_legacy_config_tokens()
    except Exception as exc:  # noqa: BLE001
        logger.warning("ClawChat legacy-token migration skipped: %s", redact_display_text(exc))


def _warn_on_shared_identity() -> None:
    """Best-effort check that no sibling profile holds this profile's identity.

    Diagnostics only — the activation guards prevent new collisions, but one
    already written into config.yaml is indistinguishable from a legitimate
    identity, so it is surfaced at load instead. Never breaks registration.
    """
    try:
        from clawchat_gateway.profile_collision import warn_on_shared_identity

        warn_on_shared_identity()
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "ClawChat identity-collision check skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )


def _warn_on_unsupported_host() -> None:
    """Best-effort version hint; never breaks platform registration."""
    try:
        from clawchat_gateway.host_version import unsupported_host_message

        message = unsupported_host_message()
        if message is not None:
            logger.warning("%s", message)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "ClawChat Hermes version check skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )


def _ensure_host_defaults() -> None:
    """Fill missing ClawChat host defaults (memory routing) in config.yaml.

    Fill-only and idempotent, so an existing install picks up new defaults on
    its next start without an operator's own values being replaced. Never lets
    a failure break registration.
    """
    try:
        from clawchat_gateway import activate

        activate.ensure_clawchat_host_defaults_on_load()
    except Exception as exc:  # noqa: BLE001
        logger.warning("ClawChat host defaults skipped: %s", redact_display_text(exc))


def _register_platform(ctx) -> bool:
    from clawchat_gateway.plugin_prompts import platform_prompt

    _migrate_legacy_config_tokens()
    _ensure_host_defaults()
    _warn_on_shared_identity()
    _warn_on_unsupported_host()

    register_platform = getattr(ctx, "register_platform", None)
    if not callable(register_platform):
        raise RuntimeError(
            "ClawChat requires Hermes v0.12.0+ with ctx.register_platform support."
        )

    register_kwargs = dict(
        name="clawchat",
        label="ClawChat",
        adapter_factory=_create_clawchat_adapter,
        setup_fn=_setup_clawchat_platform,
        check_fn=_check_clawchat_platform_requirements,
        validate_config=_validate_clawchat_platform_config,
        is_connected=_clawchat_can_start,
        required_env=[],
        install_hint=(
            "Activate ClawChat with hermes gateway setup, hermes clawchat activate CODE, "
            "or /clawchat-activate CODE."
        ),
        allowed_users_env="CLAWCHAT_ALLOWED_USERS",
        allow_all_env="CLAWCHAT_ALLOW_ALL_USERS",
        env_enablement_fn=_clawchat_env_enablement,
        max_message_length=0,
        emoji="💬",
        platform_hint=platform_prompt(),
    )
    # Optional PlatformEntry fields newer hosts understand, tried newest-first.
    # An older host's dataclass constructor raises TypeError on an unknown key,
    # so drop one generation at a time — a host that knows standalone_sender_fn
    # but not cron_deliver_env_var must keep the sender.
    #   * cron_deliver_env_var (Hermes 0.21+): cron pre-flights `deliver=clawchat`
    #     and only accepts a plugin platform that names its home-channel env var;
    #     without it every ClawChat cron job ends `blocked_config`. Activation
    #     writes CLAWCHAT_HOME_CHANNEL.
    #   * standalone_sender_fn: out-of-process `hermes send` / cron delivery
    #     without a live adapter.
    attempts = (
        {
            "standalone_sender_fn": _clawchat_standalone_send,
            "cron_deliver_env_var": "CLAWCHAT_HOME_CHANNEL",
        },
        {"standalone_sender_fn": _clawchat_standalone_send},
        {},
    )
    for index, optional in enumerate(attempts):
        try:
            register_platform(**register_kwargs, **optional)
            break
        except TypeError:
            if index == len(attempts) - 1:
                raise
            if "cron_deliver_env_var" in optional:
                logger.warning(
                    "Hermes PlatformEntry does not support cron_deliver_env_var; "
                    "cron jobs cannot target ClawChat on this Hermes version."
                )
            else:
                logger.warning(
                    "Hermes PlatformEntry does not support standalone_sender_fn; "
                    "out-of-process `hermes send`/cron delivery for ClawChat disabled."
                )
    _patch_send_message_target_parser()
    _patch_send_message_media_delivery()
    logger.info("ClawChat registered Hermes platform via plugin registry")
    return True


def _configure_runtime_defaults() -> None:
    try:
        from clawchat_gateway.runtime_defaults import (
            configure_clawchat_allow_all,
        )

        configure_clawchat_allow_all()
    except Exception as exc:
        logger.warning("ClawChat could not configure runtime defaults: %s", redact_display_text(exc))


def _managed_skills_dir() -> Path:
    """Writable managed skills root ``$HERMES_HOME/clawchat-skills``."""
    from clawchat_gateway.skill_update import managed_skills_dir

    return managed_skills_dir()


def _skill_version(path: Path):
    """Frontmatter ``version`` of a SKILL.md, or None."""
    from clawchat_gateway.skill_update import skill_version

    return skill_version(path)


def _seed_managed_skill(skill_id: str, bundled: Path) -> Path:
    """Ensure a writable managed copy exists; return the path to register.

    Delegates to the skill_update module, which atomically seeds from the
    bundled snapshot when the managed copy is missing/older/corrupt and falls
    back to the bundled path on any error. This function additionally guards the
    delegation so a hard import/logic failure can never break plugin load.
    """
    try:
        from clawchat_gateway.skill_update import seed_managed_skill

        return seed_managed_skill(skill_id, bundled)
    except Exception as exc:  # noqa: BLE001 — never let the skill mechanism crash load
        logger.warning(
            "ClawChat managed-skill seeding unavailable for %s (%s: %s); using bundled path",
            skill_id,
            type(exc).__name__, redact_display_text(exc),
        )
        return bundled


def _register_skill(ctx) -> None:
    register_skill = getattr(ctx, "register_skill", None)
    if not callable(register_skill):
        return

    # Capture the registrar so a dynamically delivered brand-new skill can be
    # hot-registered right after the owner-approved apply (no restart needed).
    try:
        from clawchat_gateway.skill_update import set_skill_registrar

        set_skill_registrar(register_skill)
    except Exception as exc:  # noqa: BLE001 — never let the skill mechanism crash load
        logger.warning(
            "ClawChat skill hot-registrar unavailable: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )

    # Managed skills only appear in the host's <available_skills> index /
    # skills_list if the managed dir is listed in skills.external_dirs.
    # Idempotent: writes the config at most once per config lifetime.
    try:
        from clawchat_gateway.skill_update import ensure_external_skills_dir

        ensure_external_skills_dir()
    except Exception as exc:  # noqa: BLE001 — never let the skill mechanism crash load
        logger.warning(
            "ClawChat external skills dir setup skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )

    # Discover bundled skills by scanning the snapshot dir — the id list must
    # never be hard-coded again (that is how clawchat-set-greeting got lost).
    try:
        from clawchat_gateway.skill_update import skill_description
    except Exception:  # noqa: BLE001
        skill_description = None  # type: ignore[assignment]

    # Purge tombstoned managed ids BEFORE registration so a stale id from an
    # old install is neither seeded nor re-registered as a managed extra.
    try:
        from clawchat_gateway.skill_update import apply_bundled_tombstones

        apply_bundled_tombstones()
    except Exception as exc:  # noqa: BLE001 — never let cleanup break load
        logger.warning(
            "ClawChat bundled tombstone cleanup skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )

    bundled_ids: set[str] = set()
    for bundled in sorted((_plugin_dir() / "skills").glob("*/SKILL.md")):
        skill_id = bundled.parent.name
        # A failed registration still counts as bundled: keep it out of the
        # managed-extras loop below either way.
        bundled_ids.add(skill_id)
        try:
            # Always register the managed (writable) path so a later skill-only
            # hot update can atomically overwrite it without touching the
            # read-only plugin source. Seeding falls back to the bundled path
            # on any error.
            register_path = _seed_managed_skill(skill_id, bundled)
            description = skill_description(register_path) if skill_description else ""
            register_skill(
                skill_id,
                register_path,
                description=description,
            )
        except Exception as exc:  # noqa: BLE001 — never let the skill mechanism crash load
            logger.warning(
                "ClawChat bundled skill registration failed for %s: %s: %s",
                skill_id, type(exc).__name__, redact_display_text(exc)
            )

    # Skills delivered dynamically (present in the managed manifest but not
    # bundled with the plugin) must be re-registered on every load, or a
    # hot-added skill would vanish after a Hermes restart.
    try:
        from clawchat_gateway.skill_update import (
            managed_skill_path,
            read_local_manifest,
            skill_description,
        )

        for skill_id in read_local_manifest():
            if skill_id in bundled_ids:
                continue
            managed = managed_skill_path(skill_id)
            if not managed.exists():
                continue
            register_skill(
                skill_id,
                managed,
                description=skill_description(managed),
            )
    except Exception as exc:  # noqa: BLE001 — never let the skill mechanism crash load
        logger.warning(
            "ClawChat managed extra-skill registration skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )


def _platform_value(platform) -> str:
    value = getattr(platform, "value", platform)
    return str(value or "").lower()


def _is_clawchat_platform(platform) -> bool:
    return _platform_value(platform) == "clawchat"


def _clawchat_adapter_in(adapters) -> object | None:
    if not isinstance(adapters, dict):
        return None
    for platform_key, adapter in adapters.items():
        if _is_clawchat_platform(platform_key):
            return adapter
    return None


def _adapter_bot_user_id(adapter) -> str | None:
    # The adapter's own config is the one its self-echo check uses: token-
    # resolved (``sub`` wins) and refreshed on reconnect / token rotation.
    user_id = getattr(getattr(adapter, "_clawchat_config", None), "user_id", None)
    return user_id if isinstance(user_id, str) and user_id else None


def _resolve_clawchat_bot_user_id(gateway, source=None) -> str | None:
    """Look up the ClawChat bot's own user_id for the profile ``source`` belongs to.

    A multiplexed host keeps one adapter per profile in
    ``gateway._profile_adapters[profile]``, while ``gateway.config`` is only the
    LAUNCH profile's config. Reading that config for another profile's turn
    judges self-echo against the wrong bot and, parsed inside that profile's
    secret scope, logs a "user_id mismatch" on every message. So: a secondary
    profile resolves from its own adapter, or returns None (the adapter's own
    self-echo check still runs) — never from the launch config. Hosts without
    multiplexing, and the launch profile, keep the config path below, preferring
    the live primary adapter when the host exposes one.

    Re-resolved on every hook call rather than cached at register time —
    activation rewrites this value live and we don't want to keep a stale read
    from before activation.
    """
    profile_adapters = getattr(gateway, "_profile_adapters", None)
    profile = str(getattr(source, "profile", None) or "").strip()
    if isinstance(profile_adapters, dict) and profile_adapters and profile:
        if profile in profile_adapters:
            return _adapter_bot_user_id(_clawchat_adapter_in(profile_adapters[profile]))
        if profile not in ("default", getattr(gateway, "_primary_profile_name", None)):
            return None
    primary = _adapter_bot_user_id(
        _clawchat_adapter_in(getattr(gateway, "adapters", None))
    )
    if primary:
        return primary
    try:
        from gateway.config import Platform
    except Exception:
        return None
    platforms = getattr(getattr(gateway, "config", None), "platforms", None)
    if not isinstance(platforms, dict):
        return None
    platform_config = platforms.get(getattr(Platform, "CLAWCHAT", None))
    if platform_config is None:
        platform_config = platforms.get("clawchat")
    if platform_config is None:
        for platform_key, config in platforms.items():
            if _is_clawchat_platform(platform_key):
                platform_config = config
                break
    if platform_config is None:
        return None
    try:
        from clawchat_gateway.config import ClawChatConfig
        cfg = ClawChatConfig.from_platform_config(platform_config)
    except Exception as exc:
        logger.debug("clawchat self-echo: ClawChatConfig load failed: %s", redact_display_text(exc))
        return None
    user_id = cfg.user_id or None
    return user_id if isinstance(user_id, str) and user_id else None


def _clawchat_pre_gateway_dispatch(*, event, gateway, session_store=None, **_):
    """Drop frames where the sender is the bot's own ClawChat account.

    Without this, hermes-agent's interrupt-on-new-message logic treats the
    WS-echo of the bot's own outbound chunks as fresh user input, which
    cancels the in-flight turn and produces an "Operation interrupted:
    waiting for model response" cascade (iteration 1/N restarts forever).
    """
    source = getattr(event, "source", None)
    if source is None or not _is_clawchat_platform(
        getattr(source, "platform", None)
    ):
        return None
    sender_id = getattr(source, "user_id", None)
    if not sender_id:
        return None
    bot_user_id = _resolve_clawchat_bot_user_id(gateway, source)
    if bot_user_id and sender_id == bot_user_id:
        logger.warning(
            "clawchat pre_gateway_dispatch skip: self-echo chat_id=%s user_id=%s",
            getattr(source, "chat_id", None),
            sender_id,
        )
        return {"action": "skip", "reason": "clawchat-self-echo"}
    return None


def _register_cli_commands(ctx) -> None:
    register_cli_command = getattr(ctx, "register_cli_command", None)
    if not callable(register_cli_command):
        return

    from clawchat_gateway.cli import handle_clawchat_cli, setup_clawchat_cli

    register_cli_command(
        "clawchat",
        "Manage ClawChat integration",
        setup_clawchat_cli,
        handler_fn=handle_clawchat_cli,
        description="Activate and manage the ClawChat Hermes gateway integration.",
    )


def _register_commands(ctx) -> None:
    register_command = getattr(ctx, "register_command", None)
    if not callable(register_command):
        return

    from clawchat_gateway.commands import (
        handle_clawchat_activate_command,
        handle_clawchat_output_command,
        handle_clawchat_reclaim_command,
    )

    register_command(
        "clawchat-activate",
        handle_clawchat_activate_command,
        description="Activate ClawChat with an activation code.",
        args_hint="CODE [--restart] [--no-restart]",
    )
    register_command(
        "clawchat-reclaim",
        handle_clawchat_reclaim_command,
        description="Reclaim this ClawChat installation and reconnect.",
        args_hint="",
    )
    register_command(
        "clawchat-output",
        handle_clawchat_output_command,
        description="Set ClawChat output visibility.",
        args_hint="minimal|normal|full",
    )


def _register_llm_context_debug_hooks(ctx) -> None:
    register_hook = getattr(ctx, "register_hook", None)
    if not callable(register_hook):
        return

    from clawchat_gateway.llm_context_hooks import _clawchat_pre_api_request

    register_hook("pre_api_request", _clawchat_pre_api_request)


def _register_session_usage_hook(ctx) -> None:
    """Track each ClawChat conversation's request size for the sediment turn
    that runs before Hermes compresses it (clawchat_gateway.sediment)."""
    register_hook = getattr(ctx, "register_hook", None)
    if not callable(register_hook):
        return
    try:
        from clawchat_gateway.sediment import clawchat_post_api_request, clawchat_pre_api_request

        from clawchat_gateway.history_maintenance import post_api_request, on_session_reset
        register_hook("post_api_request", post_api_request)
        register_hook("on_session_reset", on_session_reset)
        register_hook("post_api_request", clawchat_post_api_request)
        register_hook("pre_api_request", clawchat_pre_api_request)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "ClawChat session usage hook skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )


def _load_host_approval_unscoped() -> None:
    """Import the host's approval module outside the plugin loader's home scope.

    The module reads the saved ``command_allowlist`` once, at import, into the
    set of whichever home is active. Hermes loads plugins with a home override
    active, but its own turns run without one and read the unscoped set. If this
    plugin causes the first import (its guard imports ``model_tools``), that set
    stays empty and every "always" approval is asked again after a restart.
    Without the override the import reads the launch profile's own list, which
    is what that set is for; a routed profile still loads its own list.
    """
    if "tools.approval" in sys.modules:
        return
    try:
        import hermes_constants

        if hermes_constants.get_hermes_home_override() is None:
            return
        token = hermes_constants.set_hermes_home_override(None)
    except (ImportError, AttributeError):  # hosts without per-context homes
        return
    try:
        import tools.approval  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - the host still asks for each approval
        logger.warning(
            "ClawChat host approval preload skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )
    finally:
        hermes_constants.reset_hermes_home_override(token)


def _register_host_tools_guard(ctx) -> None:
    """Register host tool checks and the optional pre_llm_call turn binding."""
    try:
        from clawchat_gateway.host_tools_guard import register_host_tools_guard

        register_host_tools_guard(ctx)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "ClawChat host tools guard not registered: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )


def _start_liveware_cli_download() -> None:
    """Best-effort: download the liveware CLI on a daemon thread at load time."""
    try:
        from clawchat_gateway.liveware_cli import ensure_liveware_cli_background

        ensure_liveware_cli_background()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "ClawChat liveware CLI ensure skipped: %s: %s",
            type(exc).__name__, redact_display_text(exc),
        )


def register(ctx) -> None:
    _load_host_approval_unscoped()
    from clawchat_gateway import history_maintenance
    try:
        history_maintenance.configure(ctx.llm)
    except Exception:
        history_maintenance.configure(None)
    _register_platform(ctx)
    _configure_runtime_defaults()
    _start_liveware_cli_download()

    from clawchat_gateway.plugin_tools import register_tools

    register_tools(ctx)
    _register_skill(ctx)
    _register_cli_commands(ctx)
    _register_commands(ctx)
    _register_llm_context_debug_hooks(ctx)
    _register_session_usage_hook(ctx)
    _register_host_tools_guard(ctx)
    ctx.register_hook("pre_gateway_dispatch", _clawchat_pre_gateway_dispatch)
