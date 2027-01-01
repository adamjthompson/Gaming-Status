"""Gaming Status integration — setup and teardown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import timedelta

import voluptuous as vol
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_ENABLED_PLATFORMS,
    DEFAULT_RESET_HISTORY,
    DEFAULT_RESTRICT_HISTORY_EDITS,
    DOMAIN,
    LIBRARY_BACKFILL_INITIAL_DELAY_SECONDS,
    LIBRARY_BACKFILL_STAGGER_SECONDS,
    LIBRARY_BACKFILL_TICK_INTERVAL_SECONDS,
    OPT_AWAY_GRACE_PERIOD,
    OPT_ENABLED_PLATFORMS,
    OPT_ENDPOINTS,
    OPT_GLOBAL_EXCLUSIONS,
    OPT_GRACE_PERIOD,
    OPT_MIN_SESSION,
    OPT_PARENTAL,
    OPT_PLAY_TOGETHER_NOTIFICATIONS,
    OPT_PLAYERS,
    OPT_PUBLIC_PAGE_KEY,
    OPT_PUBLIC_PAGE_REQUIRE_KEY,
    OPT_RESET_HISTORY,
    OPT_RESTRICT_HISTORY_EDITS,
    OPT_TITLE_CLEANUPS,
    OPT_TITLE_OVERRIDES,
    OPT_TRANSITION_GRACE,
    OPT_WEEKLY_REPORT,
    PLAYER_IGNORE_XBOX_PC,
    PLAYER_PLATFORMS,
)
from .device import find_platform_sensor, safe_owner_slug
from .discord_bots import async_clear_issues, async_start_bots, async_stop_bots
from .game_details import async_register_game_details
from .history_api import async_register_history_api
from .library_scan import has_pending_library_backfill
from .nintendo_link import NintendoLink
from .notifier import GamingNotifier, webhook_messages_store
from .play_archive import PlayArchive
from .public_page import (
    async_invalidate_public_cache,
    async_register_public_views,
    key_required,
    new_page_key,
)
from .screen_time import (
    MAX_EXTRA_MINUTES,
    async_setup_extra,
    extra_screen_time_store,
    get_extra,
    limit_enabled,
)
from .settings import discord_tokens, players as configured_players
from .utils import (
    async_forget_art_sources,
    async_load_art_sources,
    async_source_entry_changed,
)

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [
    "sensor",
    "binary_sensor",
    "button",
    "event",
    "image",
    "number",
    "select",
    "switch",
    "time",
]


async def _async_migrate_custom_to_gsa(hass: HomeAssistant, config_entry: ConfigEntry):
    """The generic "custom" platform was replaced by Gaming Status Agent
    under the new "gsa" key. Moves each player's slot, the enabled-platforms
    list, the platform sensor's entity_id and its history Store over to the
    new key, so an existing player keeps their sensor and play history."""
    new_options = {**config_entry.options}

    raw_players = new_options.get(OPT_PLAYERS, "{}")
    try:
        players = (
            json.loads(raw_players) if isinstance(raw_players, str) else raw_players
        )
    except ValueError:
        players = {}
    if not isinstance(players, dict):
        players = {}

    migrated_players = {}
    for player_name, player_data in players.items():
        if isinstance(player_data, dict) and "custom" in player_data:
            migrated = dict(player_data)
            migrated["gsa"] = migrated.pop("custom")
            migrated_players[player_name] = migrated["gsa"]
            players[player_name] = migrated
    if isinstance(raw_players, str):
        new_options[OPT_PLAYERS] = json.dumps(players)
    else:
        new_options[OPT_PLAYERS] = players

    enabled = new_options.get(OPT_ENABLED_PLATFORMS)
    if isinstance(enabled, list) and "custom" in enabled:
        new_options[OPT_ENABLED_PLATFORMS] = [
            "gsa" if p == "custom" else p for p in enabled
        ]

    registry = er.async_get(hass)
    for player_name, source_entity_id in migrated_players.items():
        safe_owner = safe_owner_slug(player_name)
        # unique_id is keyed on the source entity, not the platform, so only
        # the entity_id carries the old platform name.
        old_eid = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"gaming_status_{safe_owner}_{source_entity_id}_tracker_v6",
        )
        new_eid = f"sensor.gaming_status_{safe_owner}_gsa"
        if old_eid and old_eid != new_eid and not registry.async_get(new_eid):
            try:
                registry.async_update_entity(old_eid, new_entity_id=new_eid)
            except Exception:
                _LOGGER.debug("Gaming Status: could not rename %s", old_eid)

        # Copy-forward only; the old file is left in place so a bad
        # migration can never lose history.
        old_store = Store(hass, 1, f"gaming_status.{safe_owner}_custom_history")
        old_data = await old_store.async_load()
        if old_data is not None:
            new_store = Store(hass, 1, f"gaming_status.{safe_owner}_gsa_history")
            if await new_store.async_load() is None:
                await new_store.async_save(old_data)

    hass.config_entries.async_update_entry(config_entry, options=new_options)


async def _async_migrate_misfiled_gsa_to_custom(
    hass: HomeAssistant, config_entry: ConfigEntry
):
    """The "custom" platform was brought back alongside Gaming Status Agent.
    The v3 migration had moved every Custom slot to "gsa", including generic
    sensors (HASS.Agent, templates) that aren't Agent sensors. Any "gsa" slot
    not pointing at a sensor.gsa_* entity is moved back to "custom", with its
    platform sensor's entity_id and history Store, mirroring
    _async_migrate_custom_to_gsa."""
    new_options = {**config_entry.options}

    raw_players = new_options.get(OPT_PLAYERS, "{}")
    try:
        players = (
            json.loads(raw_players) if isinstance(raw_players, str) else raw_players
        )
    except ValueError:
        players = {}
    if not isinstance(players, dict):
        players = {}

    migrated_players = {}
    for player_name, player_data in players.items():
        if not isinstance(player_data, dict) or player_data.get("custom"):
            continue
        if isinstance(player_data.get("gsa"), list):
            # Several Agent sensors: only saved by versions after this
            # migration, and always Agent sensors.
            continue
        source = str(player_data.get("gsa") or "").strip()
        if source and not source.startswith("sensor.gsa_"):
            migrated = dict(player_data)
            migrated["custom"] = migrated.pop("gsa")
            migrated_players[player_name] = migrated["custom"]
            players[player_name] = migrated

    if not migrated_players:
        return

    if isinstance(raw_players, str):
        new_options[OPT_PLAYERS] = json.dumps(players)
    else:
        new_options[OPT_PLAYERS] = players

    enabled = new_options.get(OPT_ENABLED_PLATFORMS)
    if isinstance(enabled, list) and "custom" not in enabled:
        new_options[OPT_ENABLED_PLATFORMS] = [*enabled, "custom"]

    registry = er.async_get(hass)
    for player_name, source_entity_id in migrated_players.items():
        safe_owner = safe_owner_slug(player_name)
        old_eid = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"gaming_status_{safe_owner}_{source_entity_id}_tracker_v6",
        )
        new_eid = f"sensor.gaming_status_{safe_owner}_custom"
        if old_eid and old_eid != new_eid and not registry.async_get(new_eid):
            try:
                registry.async_update_entity(old_eid, new_entity_id=new_eid)
            except Exception:
                _LOGGER.debug("Gaming Status: could not rename %s", old_eid)

        # The gsa Store holds the original custom history plus anything played
        # since, so it wins over the stale custom file. Neither is deleted.
        gsa_store = Store(hass, 1, f"gaming_status.{safe_owner}_gsa_history")
        gsa_data = await gsa_store.async_load()
        if gsa_data is not None:
            custom_store = Store(hass, 1, f"gaming_status.{safe_owner}_custom_history")
            await custom_store.async_save(gsa_data)

    hass.config_entries.async_update_entry(config_entry, options=new_options)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Silently migrate old JSON data to the new config options database."""
    _LOGGER.debug("Migrating Gaming Status from version %s", config_entry.version)

    if config_entry.version == 1:
        new_options = {**config_entry.options}
        file_path = hass.config.path("gaming_profiles.json")

        def read_legacy_file():
            if not os.path.exists(file_path):
                return None
            try:
                with open(file_path, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}

        old_data = await hass.async_add_executor_job(read_legacy_file)

        if old_data is not None:
            # 1. Map Global Settings (Handling both old uppercase and newer lowercase formats)
            global_settings = old_data.get(
                "global_settings", old_data.get("GLOBAL_SETTINGS", {})
            )

            def _map_setting(old_keys, new_opt):
                for k in old_keys:
                    if k in global_settings:
                        new_options[new_opt] = global_settings[k]
                        break

            _map_setting(
                ["grace_period_seconds", "GRACE_PERIOD_SECONDS"], OPT_GRACE_PERIOD
            )
            _map_setting(
                ["away_grace_period_seconds", "AWAY_GRACE_PERIOD_SECONDS"],
                OPT_AWAY_GRACE_PERIOD,
            )
            _map_setting(
                ["game_transition_grace_seconds", "GAME_TRANSITION_GRACE_SECONDS"],
                OPT_TRANSITION_GRACE,
            )
            _map_setting(
                ["min_session_duration", "MIN_SESSION_DURATION"], OPT_MIN_SESSION
            )
            _map_setting(["reset_history", "RESET_HISTORY"], OPT_RESET_HISTORY)

            # 2. Map Complex Arrays (Dumping them to JSON strings for the new architecture)
            def _migrate_complex(old_key, opt_key):
                if old_key in old_data:
                    new_options[opt_key] = json.dumps(
                        old_data[old_key], ensure_ascii=False
                    )

            _migrate_complex("players", OPT_PLAYERS)
            _migrate_complex("notification_endpoints", OPT_ENDPOINTS)
            _migrate_complex("weekly_report", OPT_WEEKLY_REPORT)
            _migrate_complex("parental_controls", OPT_PARENTAL)
            _migrate_complex("game_title_overrides", OPT_TITLE_OVERRIDES)
            _migrate_complex("title_cleanups", OPT_TITLE_CLEANUPS)
            _migrate_complex("global_exclusions", OPT_GLOBAL_EXCLUSIONS)

            # Optional: Delete the old file so it doesn't clutter the user's config folder
            try:
                await hass.async_add_executor_job(os.remove, file_path)
            except OSError:
                pass

        # Update the entry to Version 2
        hass.config_entries.async_update_entry(
            config_entry, options=new_options, version=2
        )

    if config_entry.version == 2:
        await _async_migrate_custom_to_gsa(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, version=3)

    if config_entry.version == 3:
        await _async_migrate_misfiled_gsa_to_custom(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, version=4)

    if config_entry.version == 4 and config_entry.minor_version < 2:
        # The public page's private link became required by default. Keep
        # existing installs as they were (open unless they opted in), so
        # links already shared keep working.
        new_options = {**config_entry.options}
        new_options.setdefault(OPT_PUBLIC_PAGE_REQUIRE_KEY, False)
        hass.config_entries.async_update_entry(
            config_entry, options=new_options, minor_version=2
        )

    if config_entry.version == 4 and config_entry.minor_version < 3:
        # Restricting history edits, parental settings and the public page
        # to admins became the default, and is switched on for existing
        # installs too: without it a child's account could lift its own
        # parental limits. An admin can turn it back off in Advanced Settings.
        new_options = {**config_entry.options, OPT_RESTRICT_HISTORY_EDITS: True}
        hass.config_entries.async_update_entry(
            config_entry, options=new_options, minor_version=3
        )

    if config_entry.version == 4 and config_entry.minor_version < 4:
        hass.config_entries.async_update_entry(
            config_entry,
            options=_replace_old_xbox_options(config_entry.options),
            minor_version=4,
        )

    if config_entry.version == 4 and config_entry.minor_version < 5:
        # Removed settings. The first two were saved logins, so they're
        # deleted rather than left behind unused.
        new_data = {**config_entry.data}
        new_data.pop("steam_achievements_api_key_override", None)
        new_data.pop("psn_npsso_override", None)
        new_options = {**config_entry.options}
        new_options.pop("enable_ps3_tracking", None)
        hass.config_entries.async_update_entry(
            config_entry, data=new_data, options=new_options, minor_version=5
        )

    if config_entry.version == 4 and config_entry.minor_version < 6:
        hass.config_entries.async_update_entry(
            config_entry,
            options=_move_play_together(config_entry.options),
            minor_version=6,
        )

    _LOGGER.info(
        "Gaming Status migration to version %s successful", config_entry.version
    )
    return True


def _replace_old_xbox_options(options) -> dict:
    """Options for 4.4, where a player's "ignore Xbox for PC games" replaced
    three settings that each tried to work around bad Xbox presence data."""
    new_options = {**options}
    new_options.pop("xbox_session_start_confirm_seconds", None)
    new_options.pop("xbox_ghost_session_check", None)
    try:
        players = json.loads(new_options.get(OPT_PLAYERS) or "{}")
    except (TypeError, ValueError):
        return new_options
    if not isinstance(players, dict):
        return new_options
    enabled = new_options.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS)
    for player in players.values():
        # The old option only did anything alongside a tracker on the PC.
        # Without one, ignoring Xbox would lose the player's PC games.
        if (
            isinstance(player, dict)
            and player.pop("pc_over_xbox", False)
            and any(p in enabled and player.get(p) for p in ("discord", "gsa"))
        ):
            player[PLAYER_IGNORE_XBOX_PC] = True
    new_options[OPT_PLAYERS] = json.dumps(players)
    return new_options


def _move_play_together(options) -> dict:
    """Options for 4.6, where the methods for Playing Together notifications
    moved to each player. Everyone gets the ones chosen before. A group always
    has a household player in it, so they're sent just as they were."""
    new_options = {**options}
    chosen = new_options.pop("play_together_destinations", None)
    if not chosen:
        return new_options
    try:
        players = json.loads(new_options.get(OPT_PLAYERS) or "{}")
    except (TypeError, ValueError):
        return new_options
    if not isinstance(players, dict):
        return new_options
    for player in players.values():
        if isinstance(player, dict):
            player["notify_together_destinations"] = list(chosen)
    new_options[OPT_PLAYERS] = json.dumps(players)
    new_options[OPT_PLAY_TOGETHER_NOTIFICATIONS] = True
    return new_options


def _in_home_time_zone(value: str) -> str:
    """A typed time, which is Home Assistant's own time zone's unless it says
    otherwise. Sessions are always saved with a time zone."""
    parsed = dt_util.parse_datetime(value)
    if parsed is None or parsed.tzinfo is not None:
        return value
    return parsed.replace(tzinfo=dt_util.get_default_time_zone()).isoformat()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Gaming Status from a UI config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Public no-login status page (only serves players opted in under
    # Player Details; 404s otherwise). Registered once per HA run.
    async_register_public_views(hass)
    async_register_history_api(hass)
    async_register_game_details(hass)
    async_invalidate_public_cache(hass)
    if key_required(entry) and not entry.options.get(OPT_PUBLIC_PAGE_KEY):
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_PUBLIC_PAGE_KEY: new_page_key()}
        )

    # Brand logos MDI lacks (Epic, Ubisoft, Discord, Playnite), as the
    # "gaming-status:" icon set. Never fatal: icons just fall back to blank.
    from .frontend_icons import async_register_icon_set

    try:
        await async_register_icon_set(hass)
    except Exception as err:
        _LOGGER.warning("Gaming Status couldn't register its icon set: %s", err)

    # An expired-NPSSO Repairs issue is keyed to the old cookie, which a
    # replaced NPSSO never touches again -- drop them here (a reload follows
    # any options save) and let the next PSN call re-raise one still dead.
    from homeassistant.helpers import issue_registry as ir

    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith("psn_npsso_expired_"):
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    # A new login entered in the PlayStation Network, Steam, or Xbox
    # integration doesn't reload this one, so it's picked up as that
    # integration's entry changes.
    @callback
    def _on_config_entry_changed(
        _change: ConfigEntryChange, changed: ConfigEntry
    ) -> None:
        async_source_entry_changed(hass, changed.domain)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_config_entry_changed
        )
    )

    # --- Stale Entity Registry Cleanup ---
    from homeassistant.helpers import entity_registry as er

    entity_reg = er.async_get(hass)

    stale_entities = [
        entry_id
        for entry_id, reg_entry in entity_reg.entities.items()
        if reg_entry.platform == DOMAIN and reg_entry.config_entry_id != entry.entry_id
    ]

    for entity_entry_id in stale_entities:
        _LOGGER.debug(
            "Gaming Status: Removing stale entity registry entry %s", entity_entry_id
        )
        entity_reg.async_remove(entity_entry_id)

    # Before the sensors, which add their recent sessions to it as they load.
    archive = PlayArchive(hass)
    hass.data[DOMAIN]["play_archive"] = archive
    if entry.options.get(OPT_RESET_HISTORY, DEFAULT_RESET_HISTORY):
        await archive.async_clear_sessions()

    # Before the notifier and the sensors, which both count it.
    await async_setup_extra(hass, entry)
    await async_load_art_sources(hass)

    notifier = GamingNotifier(hass, entry)
    await notifier.async_start()
    hass.data[DOMAIN]["notifier"] = notifier

    # --- DISCORD WEBSOCKET MANAGER ---
    enabled_platforms = entry.options.get(
        OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS
    )
    tokens = discord_tokens(entry.data)
    async_clear_issues(hass)
    if tokens and "discord" in enabled_platforms:
        bots = async_start_bots(hass, entry, tokens)
        hass.data[DOMAIN]["discord_bots"] = bots

        # Config entries aren't unloaded when Home Assistant stops, so
        # async_unload_entry never runs then; without this each bot's
        # connection is left open and aiohttp logs "Unclosed client session"
        # at every shutdown.
        async def _stop_discord_bots(_event):
            await async_stop_bots(bots)

        entry.async_on_unload(
            hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _stop_discord_bots)
        )

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Gaming Status Server (optional): the player names for its invite
    # form, its approval alerts, and the players its invites name. Waits
    # for MQTT in the background, so setup never does.
    from .server_link import ServerLink

    server_link = ServerLink(hass, entry)
    entry.async_on_unload(server_link.async_stop)
    entry.async_create_background_task(
        hass, server_link.async_start(), "gaming_status_server_link"
    )

    # Gaming Status Nintendo (optional), the same way.
    nintendo_link = NintendoLink(hass)
    entry.async_on_unload(nintendo_link.async_stop)
    entry.async_create_background_task(
        hass, nintendo_link.async_start(), "gaming_status_nintendo_link"
    )

    # Achievement backfill: an independent repeating timer, deliberately
    # decoupled from each player's own (user-configurable, 1-24h) library
    # scan interval -- see library_scan.py's module docstring. Placed here
    # (not inside LibraryScanCoordinator itself) because this is the one
    # place that already knows about every player's coordinator at once
    # (needed for the cross-player stagger below) and already runs after
    # async_forward_entry_setups, by which point hass.data[DOMAIN]
    # ["library_coordinators"] is guaranteed fully populated.
    #
    # A pass waits on the PSN/Xbox rate limiters and staggers players, so it
    # can outlast the tick interval; the next tick is skipped rather than
    # overlapping, which would spend each coordinator's per-cycle request
    # budget twice. Skipped work just runs on the following tick.
    backfill_lock = asyncio.Lock()

    async def _library_backfill_tick(_now=None):
        if backfill_lock.locked():
            _LOGGER.debug("Library backfill still running; skipping this tick")
            return
        async with backfill_lock:
            coordinators = list(
                hass.data.get(DOMAIN, {}).get("library_coordinators", {}).values()
            )
            for i, coordinator in enumerate(coordinators):
                if i:
                    await asyncio.sleep(LIBRARY_BACKFILL_STAGGER_SECONDS)
                if has_pending_library_backfill(coordinator):
                    await coordinator.async_run_backfill_pass()

    entry.async_on_unload(
        async_call_later(
            hass, LIBRARY_BACKFILL_INITIAL_DELAY_SECONDS, _library_backfill_tick
        )
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass,
            _library_backfill_tick,
            timedelta(seconds=LIBRARY_BACKFILL_TICK_INTERVAL_SECONDS),
        )
    )

    def _resolve_targets(player, platform):
        platforms = [platform] if platform else PLAYER_PLATFORMS
        found = (find_platform_sensor(hass, player, p) for p in platforms)
        return [sensor for sensor in found if sensor is not None]

    async def _refresh_master(player):
        # The master sensor normally only re-merges reactively off its
        # platform sensors' own state-change events -- a separate async
        # task, not synchronous with the rename/delete/add/reassign call
        # above. Force it to recompute immediately instead, so the service
        # call doesn't return to the frontend until master's data (what the
        # "All Platforms" card view actually reads) is already consistent,
        # rather than relying on the reactive listener's timing.
        safe_owner = safe_owner_slug(player)
        master = (
            hass.data[DOMAIN]
            .get("master_sensors", {})
            .get(f"sensor.gaming_status_{safe_owner}_master")
        )
        if master is not None:
            await master._update_master_state()

    def _admin_gate(handler):
        """Enforces the "Restrict history edits to admins" option.
        Read at call time (services outlive option reloads). Calls with no
        user (automations, scripts) are trusted as before."""

        async def _gated(call):
            entries = hass.config_entries.async_entries(DOMAIN)
            if (
                entries
                and entries[0].options.get(
                    OPT_RESTRICT_HISTORY_EDITS, DEFAULT_RESTRICT_HISTORY_EDITS
                )
                and call.context.user_id
            ):
                user = await hass.auth.async_get_user(call.context.user_id)
                if user is None or not user.is_admin:
                    raise Unauthorized(context=call.context)
            await handler(call)

        return _gated

    # Bounds free-text service fields; real game/player names are far shorter.
    _text = vol.All(str, vol.Length(max=256))
    _time = vol.All(_text, _in_home_time_zone)

    def _targets_or_error(player, platform):
        """_resolve_targets, telling whoever called when there's nothing to
        change, instead of appearing to work."""
        if targets := _resolve_targets(player, platform):
            return targets
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="platform_not_found" if platform else "player_not_found",
            translation_placeholders={"player": player, "platform": platform or ""},
        )

    def _require_found(found, key, **placeholders):
        if not found:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=key,
                translation_placeholders=placeholders,
            )

    async def _handle_rename(call):
        player, old_name = call.data["player"], call.data["old_name"]
        targets = _targets_or_error(player, call.data.get("platform"))
        found = [
            await target.async_rename_game(old_name, call.data["new_name"])
            for target in targets
        ]
        _require_found(any(found), "game_not_found", player=player, game=old_name)
        await _refresh_master(player)

    async def _handle_delete(call):
        player, game = call.data["player"], call.data["game"]
        targets = _targets_or_error(player, call.data.get("platform"))
        found = [await target.async_delete_game(game) for target in targets]
        _require_found(any(found), "game_not_found", player=player, game=game)
        await _refresh_master(player)

    async def _handle_delete_session(call):
        player, game = call.data["player"], call.data["game"]
        start_times = list(dict.fromkeys(call.data["start_time"]))
        targets = _targets_or_error(player, call.data.get("platform"))
        # Every platform is asked: only the one that recorded it has it.
        found = set()
        for target in targets:
            found.update(await target.async_delete_sessions(game, start_times))
        _require_found(
            found,
            "session_not_found",
            player=player,
            game=game,
            start_time=", ".join(start_times),
        )
        await _refresh_master(player)
        _require_found(
            len(found) == len(start_times),
            "some_sessions_not_found",
            player=player,
            game=game,
            missing=str(len(start_times) - len(found)),
            count=str(len(start_times)),
        )

    async def _handle_add_session(call):
        targets = _targets_or_error(call.data["player"], call.data["platform"])
        added = await targets[0].async_add_session(
            call.data["game"], call.data["start_time"], call.data["end_time"]
        )
        _require_found(added, "bad_session_times")
        await _refresh_master(call.data["player"])

    async def _handle_reassign_session(call):
        from_player, to_player = call.data["from_player"], call.data["to_player"]
        from_targets = _targets_or_error(from_player, call.data.get("from_platform"))
        to_targets = _targets_or_error(to_player, call.data["to_platform"])
        game, start_time = call.data["game"], call.data["start_time"]
        for source in from_targets:
            entry = await source.async_find_session(game, start_time)
            if entry is None:
                continue
            if source is to_targets[0]:
                return  # it's already there
            # Add to the destination FIRST -- if this fails, the source is
            # untouched. Deleting first would risk losing the session
            # entirely if the destination add then failed.
            added = await to_targets[0].async_add_session(
                entry["game"],
                entry["start_time"],
                entry["end_time"],
                hero_art_url=entry.get("hero_art_url"),
                game_dominant_color=entry.get("game_dominant_color"),
                cover_art_url=entry.get("cover_art_url"),
            )
            _require_found(added, "bad_session_times")
            await source.async_delete_session(entry["game"], entry["start_time"])
            await _refresh_master(from_player)
            if to_player != from_player:
                await _refresh_master(to_player)
            return
        _require_found(
            False,
            "session_not_found",
            player=from_player,
            game=game,
            start_time=start_time,
        )

    async def _handle_add_screen_time(call):
        wanted = call.data["player"]
        entries = hass.config_entries.async_entries(DOMAIN)
        names = configured_players(entries[0]) if entries else {}
        player = next(
            (n for n in names if safe_owner_slug(n) == safe_owner_slug(wanted)), None
        )
        _require_found(player, "player_not_found", player=wanted)
        extra = get_extra(hass)
        _require_found(
            extra and limit_enabled(hass, player), "screen_time_off", player=player
        )
        await extra.async_add(player, call.data["minutes"])

    if not hass.services.has_service(DOMAIN, "add_screen_time"):
        hass.services.async_register(
            DOMAIN,
            "add_screen_time",
            _admin_gate(_handle_add_screen_time),
            schema=vol.Schema(
                {
                    vol.Required("player"): _text,
                    vol.Required("minutes"): vol.All(
                        vol.Coerce(int),
                        vol.Range(-MAX_EXTRA_MINUTES, MAX_EXTRA_MINUTES),
                    ),
                }
            ),
        )
    if not hass.services.has_service(DOMAIN, "rename_game"):
        hass.services.async_register(
            DOMAIN,
            "rename_game",
            _admin_gate(_handle_rename),
            schema=vol.Schema(
                {
                    vol.Required("player"): _text,
                    vol.Optional("platform"): _text,
                    vol.Required("old_name"): _text,
                    vol.Required("new_name"): _text,
                }
            ),
        )
    if not hass.services.has_service(DOMAIN, "delete_game"):
        hass.services.async_register(
            DOMAIN,
            "delete_game",
            _admin_gate(_handle_delete),
            schema=vol.Schema(
                {
                    vol.Required("player"): _text,
                    vol.Optional("platform"): _text,
                    vol.Required("game"): _text,
                }
            ),
        )
    if not hass.services.has_service(DOMAIN, "delete_session"):
        hass.services.async_register(
            DOMAIN,
            "delete_session",
            _admin_gate(_handle_delete_session),
            schema=vol.Schema(
                {
                    vol.Required("player"): _text,
                    vol.Optional("platform"): _text,
                    vol.Required("game"): _text,
                    vol.Required("start_time"): vol.All(
                        cv.ensure_list, [_time], vol.Length(min=1, max=1000)
                    ),
                }
            ),
        )
    if not hass.services.has_service(DOMAIN, "add_session"):
        hass.services.async_register(
            DOMAIN,
            "add_session",
            _admin_gate(_handle_add_session),
            schema=vol.Schema(
                {
                    vol.Required("player"): _text,
                    vol.Required("platform"): _text,
                    vol.Required("game"): _text,
                    vol.Required("start_time"): _time,
                    vol.Required("end_time"): _time,
                }
            ),
        )
    if not hass.services.has_service(DOMAIN, "reassign_session"):
        hass.services.async_register(
            DOMAIN,
            "reassign_session",
            _admin_gate(_handle_reassign_session),
            schema=vol.Schema(
                {
                    vol.Required("from_player"): _text,
                    vol.Optional("from_platform"): _text,
                    vol.Required("game"): _text,
                    vol.Required("start_time"): _time,
                    vol.Required("to_player"): _text,
                    vol.Required("to_platform"): _text,
                }
            ),
        )

    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the integration when options change so entities rebuild --
    except for a live setting written by a setting entity (settings.py),
    which every reader already picks up without one."""
    from .settings import consume_skip_reload

    if consume_skip_reload(hass):
        _LOGGER.debug("Gaming Status: live setting saved, not reloading")
        return
    _LOGGER.debug("Gaming Status: options changed, reloading")
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if "notifier" in hass.data.get(DOMAIN, {}):
        try:
            await hass.data[DOMAIN]["notifier"].async_stop()
        except Exception as e:
            _LOGGER.error("Gaming Status failed to stop notifier cleanly: %s", e)

    await async_stop_bots(hass.data.get(DOMAIN, {}).pop("discord_bots", []))

    # While they're all still here: a player's sensors look at each other to
    # count a game only once.
    for sensor in hass.data.get(DOMAIN, {}).get("platform_sensors", {}).values():
        try:
            sensor.async_count_now()
        except Exception:
            _LOGGER.exception("Gaming Status: %s lost some time", sensor.entity_id)

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # This entry's own objects. Left in place, the history services
        # (registered once, so still callable) kept renaming and deleting
        # history on the removed sensors -- writing their storage files --
        # and everything they reference stayed in memory. Rate limiters,
        # caches and the Ubisoft feed registry are meant to outlive a reload
        # and are kept; a reload rebuilds all of these.
        domain_data = hass.data.get(DOMAIN, {})
        for key in (
            "platform_sensors",
            "master_sensors",
            "library_coordinators",
            "notifier",
            "extra_screen_time",
        ):
            domain_data.pop(key, None)
        archive = domain_data.pop("play_archive", None)
        if archive is not None:
            await archive.async_flush()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the notifier's saved Discord webhook message IDs when the
    integration itself is removed (they're meaningless without it)."""
    try:
        await webhook_messages_store(hass, entry.entry_id).async_remove()
    except Exception:
        _LOGGER.debug(
            "Gaming Status: could not remove webhook message store", exc_info=True
        )
    hass.data.get(DOMAIN, {}).pop("parental_alerts", None)
    try:
        await async_forget_art_sources(hass)
    except Exception:
        _LOGGER.debug("Gaming Status: could not remove artwork sources", exc_info=True)
    try:
        await extra_screen_time_store(hass).async_remove()
    except Exception:
        _LOGGER.debug(
            "Gaming Status: could not remove extra screen time", exc_info=True
        )
