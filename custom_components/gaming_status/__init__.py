"""Gaming Status integration — setup and teardown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_ENABLED_PLATFORMS,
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
    OPT_PLAYERS,
    OPT_PUBLIC_PAGE_KEY,
    OPT_PUBLIC_PAGE_REQUIRE_KEY,
    OPT_RESET_HISTORY,
    OPT_RESTRICT_HISTORY_EDITS,
    OPT_TITLE_CLEANUPS,
    OPT_TITLE_OVERRIDES,
    OPT_TRANSITION_GRACE,
    OPT_WEEKLY_REPORT,
    PLAYER_PLATFORMS,
)
from .device import find_platform_sensor, safe_owner_slug
from .library_scan import has_pending_library_backfill
from .notifier import GamingNotifier, webhook_messages_store
from .public_page import (
    async_invalidate_public_cache,
    async_register_public_views,
    key_required,
    new_page_key,
)
from .settings import discord_tokens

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

    _LOGGER.info(
        "Gaming Status migration to version %s successful", config_entry.version
    )
    return True


# Two bots that share a server each report the same presence change, and one
# bot can report a change twice (on_presence_update and on_member_update).
# Identical reports for a player this close together are sent on once.
_DISCORD_DUPLICATE_WINDOW_SECONDS = 2.0


def _start_discord_bots(
    hass: HomeAssistant, entry: ConfigEntry, tokens: list[str]
) -> None:
    """Start one Discord gateway client per bot token. Each reports the
    presence of tracked players in every server it's in, so a player only
    needs to share a server with one of the bots."""
    try:
        import nextcord
    except Exception as e:
        _LOGGER.error("Failed to setup Discord Bot: %s", e)
        return

    # Scopes every dispatched event (live presence updates and on_ready's
    # full-guild sweep) to players Gaming Status actually tracks -- a server
    # can have far more members than that, and firing an event for everyone
    # else is pure waste (no PersistentStatusSensor is ever listening for
    # their id anyway). Players only change via the options flow, which
    # reloads the entry and rebuilds this set.
    try:
        raw_players = json.loads(entry.options.get(OPT_PLAYERS) or "{}")
    except (TypeError, ValueError):
        raw_players = {}
    tracked_discord_ids = {
        str(p["discord"])
        for p in raw_players.values()
        if isinstance(p, dict) and p.get("discord")
    }
    # Shared by every bot: user id -> (monotonic time, last data sent).
    last_sent: dict[str, tuple[float, dict]] = {}

    def _dispatch(member):
        # Only tracked players have a sensor listening for their event;
        # firing one for every other member of every server the bots share
        # would just fill the recorder's events table with strangers'
        # usernames and avatars.
        user_id = str(member.id)
        if user_id not in tracked_discord_ids:
            return
        activity_name = None
        app_id = None
        for activity in member.activities:
            if activity.type == nextcord.ActivityType.playing:
                activity_name = activity.name
                app_id = (
                    str(activity.application_id)
                    if getattr(activity, "application_id", None)
                    else None
                )
                break

        # The account's own avatar, not .display_avatar, which prefers a
        # per-server one: a player in two servers the bots share would
        # otherwise flip between two pictures, depending on which server's
        # report came last.
        avatar = member.avatar or member.default_avatar
        data = {
            "user_id": user_id,
            "state": activity_name
            or ("Online" if str(member.status) != "offline" else "Offline"),
            "app_id": app_id,
            "avatar_url": str(avatar.with_size(1024).url) if avatar else None,
            # .name is the account's real, permanent username (e.g.
            # "player1account") -- unlike .display_name, which prefers a
            # per-server nickname the user set for themselves (e.g.
            # "Player1") and isn't a real account identity, the same
            # distinction Steam/Xbox/PSN's own gamertag fields are meant to
            # represent.
            "display_name": member.name,
        }
        now = time.monotonic()
        previous = last_sent.get(user_id)
        if (
            previous is not None
            and previous[1] == data
            and now - previous[0] < _DISCORD_DUPLICATE_WINDOW_SECONDS
        ):
            return
        last_sent[user_id] = (now, data)
        hass.bus.async_fire(f"gaming_status_discord_{member.id}", data)

    # Only what a bot reads: guilds (bot.guilds), members (the member list
    # and member updates) and presences (status and activities).
    # Intents.default() also subscribed it to every message, typing,
    # reaction and voice event in every server it shares, all ignored -- and
    # the message cache it kept for them (1,000 messages) is turned off too.
    intents = nextcord.Intents.none()
    intents.guilds = True
    intents.members = True
    intents.presences = True

    running: list[tuple] = []
    for number, token in enumerate(tokens, start=1):
        try:
            bot = nextcord.Client(intents=intents, max_messages=None)

            @bot.event
            async def on_presence_update(before, after):
                _dispatch(after)

            @bot.event
            async def on_member_update(before, after):
                _dispatch(after)

            # Default arguments bind this loop iteration's bot and number.
            @bot.event
            async def on_ready(bot=bot, number=number):
                # Re-fires on every gateway reconnect, not just the first
                # connection -- this full sweep is how presence state gets
                # resynced after any outage, so it has to run every time,
                # not just once per HA start.
                _LOGGER.info(
                    "Gaming Status Discord Bot %s of %s connected as %s",
                    number,
                    len(tokens),
                    bot.user,
                )
                for guild in bot.guilds:
                    for member in guild.members:
                        _dispatch(member)

            def _discord_start_done(task, number=number):
                if task.cancelled():
                    return
                exc = task.exception()
                if exc is not None:
                    _LOGGER.error(
                        "Gaming Status Discord Bot %s of %s stopped unexpectedly: %s",
                        number,
                        len(tokens),
                        exc,
                    )

            task = hass.loop.create_task(bot.start(token))
            task.add_done_callback(_discord_start_done)
            running.append((bot, task))
        except Exception as e:
            _LOGGER.error(
                "Failed to setup Discord Bot %s of %s: %s", number, len(tokens), e
            )

    if not running:
        return

    # Config entries aren't unloaded when Home Assistant stops, so
    # async_unload_entry's close() never runs then; without this each bot's
    # connection is left open and aiohttp logs "Unclosed client session" at
    # every shutdown.
    async def _close_discord_bots(_event):
        for bot, _task in running:
            try:
                await bot.close()
            except Exception as err:
                _LOGGER.debug("Discord bot close at shutdown failed: %s", err)

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _close_discord_bots)
    )
    hass.data[DOMAIN]["discord_bots"] = running


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Gaming Status from a UI config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Public no-login status page (only serves players opted in under
    # Player Details; 404s otherwise). Registered once per HA run.
    async_register_public_views(hass)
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

    notifier = GamingNotifier(hass, entry)
    await notifier.async_start()
    hass.data[DOMAIN]["notifier"] = notifier

    # --- DISCORD WEBSOCKET MANAGER ---
    enabled_platforms = entry.options.get(
        OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS
    )
    tokens = discord_tokens(entry.data)
    if tokens and "discord" in enabled_platforms:
        _start_discord_bots(hass, entry, tokens)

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

    async def _handle_rename(call):
        targets = _resolve_targets(call.data["player"], call.data.get("platform"))
        for target in targets:
            await target.async_rename_game(call.data["old_name"], call.data["new_name"])
        await _refresh_master(call.data["player"])

    async def _handle_delete(call):
        targets = _resolve_targets(call.data["player"], call.data.get("platform"))
        for target in targets:
            await target.async_delete_game(call.data["game"])
        await _refresh_master(call.data["player"])

    async def _handle_delete_session(call):
        platform = call.data.get("platform")
        targets = _resolve_targets(call.data["player"], platform)
        for target in targets:
            await target.async_delete_session(
                call.data["game"],
                call.data["start_time"],
                quiet_if_missing=platform is None,
            )
        await _refresh_master(call.data["player"])

    async def _handle_add_session(call):
        targets = _resolve_targets(call.data["player"], call.data["platform"])
        if not targets:
            _LOGGER.warning(
                "Gaming Status: add_session couldn't resolve a sensor for player=%r platform=%r",
                call.data["player"],
                call.data["platform"],
            )
            return
        await targets[0].async_add_session(
            call.data["game"], call.data["start_time"], call.data["end_time"]
        )
        await _refresh_master(call.data["player"])

    async def _handle_reassign_session(call):
        from_targets = _resolve_targets(
            call.data["from_player"], call.data.get("from_platform")
        )
        to_targets = _resolve_targets(call.data["to_player"], call.data["to_platform"])
        if not to_targets:
            _LOGGER.warning(
                "Gaming Status: reassign_session couldn't resolve destination sensor for player=%r platform=%r",
                call.data["to_player"],
                call.data["to_platform"],
            )
            return
        game, start_time = call.data["game"], call.data["start_time"]
        for source in from_targets:
            entry = source.get_session_entry(game, start_time)
            if entry is not None:
                # Add to the destination FIRST -- if this fails, the source is
                # untouched. Deleting first would risk losing the session
                # entirely if the destination add then failed.
                await to_targets[0].async_add_session(
                    entry["game"],
                    entry["start_time"],
                    entry["end_time"],
                    hero_art_url=entry.get("hero_art_url"),
                    game_dominant_color=entry.get("game_dominant_color"),
                    cover_art_url=entry.get("cover_art_url"),
                )
                await source.async_delete_session(game, start_time)
                await _refresh_master(call.data["from_player"])
                if call.data["to_player"] != call.data["from_player"]:
                    await _refresh_master(call.data["to_player"])
                return
        _LOGGER.warning(
            "Gaming Status: reassign_session found no match for %r at %r for player=%r",
            game,
            start_time,
            call.data["from_player"],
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
                    vol.Required("start_time"): _text,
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
                    vol.Required("start_time"): _text,
                    vol.Required("end_time"): _text,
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
                    vol.Required("start_time"): _text,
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

    for bot, task in hass.data.get(DOMAIN, {}).pop("discord_bots", []):
        try:
            await bot.close()
        except Exception as e:
            _LOGGER.error("Gaming Status failed to close Discord bot cleanly: %s", e)
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                _LOGGER.error(
                    "Gaming Status Discord Bot task failed during shutdown: %s", e
                )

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
        ):
            domain_data.pop(key, None)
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
