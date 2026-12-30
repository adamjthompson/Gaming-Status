"""
Gaming Status Sensor Platform
"""

import asyncio
import json
import logging
import os
import re
import time
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

from dateutil import parser
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import ATTR_RESTORED, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

from . import ubisoft_feed, utils, xbox_evidence

# Fixed precedence for picking a cached local art file when several
# extensions exist for the same asset.
from .const import (
    ACHIEVEMENT_EVENT_MAX_AGE_MINUTES,
    ACHIEVEMENT_STORE_LABELS,
    CONF_PSN_NPSSO_OVERRIDE,
    CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE,
    CONF_STEAMGRIDDB_API_KEY,
    DEFAULT_ACHIEVEMENT_RECHECK_SECONDS,
    DEFAULT_AWAY_GRACE_PERIOD_SECONDS,
    DEFAULT_CACHE_MAX_DAYS,
    DEFAULT_CACHE_MAX_FILES,
    DEFAULT_ENABLE_ACHIEVEMENT_TRACKING,
    DEFAULT_ENABLE_LIBRARY_SCAN,
    DEFAULT_ENABLE_NATIVE_RATINGS,
    DEFAULT_EXTRACT_COLOR,
    DEFAULT_GAME_TRANSITION_GRACE_SECONDS,
    DEFAULT_GRACE_PERIOD_SECONDS,
    DEFAULT_LIBRARY_SCAN_INTERVAL_HOURS,
    DEFAULT_MASTER_HANDOFF_GRACE_SECONDS,
    DEFAULT_MIN_SESSION_DURATION,
    DEFAULT_POST_SESSION_SUPPRESSION_SECONDS,
    DEFAULT_RESET_HISTORY,
    DEFAULT_SAME_GAME_PREFIX_WORDS,
    DEFAULT_SESSION_START_CONFIRM_SECONDS,
    DEFAULT_USE_CACHE,
    DEFAULT_XBOX_GHOST_SESSION_CHECK,
    DEFAULT_XBOX_SESSION_START_CONFIRM_SECONDS,
    DISCORD_XBOX_CONNECTION_APP_ID,
    DOMAIN,
    EVENT_ACHIEVEMENT_UNLOCKED,
    GSA_ATTR_CONSOLE,
    GSA_ATTR_EPIC_SANDBOX_ID,
    GSA_ATTR_GOG_GAME_ID,
    GSA_ATTR_UBISOFT_GAME_ID,
    GSA_ATTR_UBISOFT_TOPIC,
    GSA_LAUNCHER_EPIC,
    GSA_LAUNCHER_GOG,
    GSA_LAUNCHER_ICONS,
    GSA_LAUNCHER_UBISOFT,
    GSA_NATIVE_LAUNCHERS,
    HA_STEAM_HEADER_IMAGE_FILE,
    HA_STEAM_MAIN_IMAGE_FILE,
    HA_STEAM_ONLINE_DOMAIN,
    HA_STEAM_STORE_ASSET_URL,
    MASTER_RECENT_ACHIEVEMENTS_RESERVED_PER_PLATFORM,
    MAX_ALL_TIME_TOP_GAMES,
    MAX_RECENT_ACHIEVEMENT_UNLOCKS,
    MAX_RECENT_SESSIONS,
    MIN_ACHIEVEMENT_RECHECK_SECONDS,
    MIN_STEAM_SCAN_BUDGET_PER_PLAYER,
    OPT_ACHIEVEMENT_RECHECK_SECONDS,
    OPT_AWAY_GRACE_PERIOD,
    OPT_CACHE_MAX_DAYS,
    OPT_CACHE_MAX_FILES,
    OPT_CUSTOM_COLORS,
    OPT_CUSTOM_GRID,
    OPT_CUSTOM_HERO,
    OPT_CUSTOM_ICON,
    OPT_CUSTOM_LOGO,
    OPT_ENABLE_ACHIEVEMENT_TRACKING,
    OPT_ENABLE_LIBRARY_SCAN,
    OPT_ENABLE_NATIVE_RATINGS,
    OPT_EXTRACT_COLOR,
    OPT_GLOBAL_EXCLUSIONS,
    OPT_GRACE_PERIOD,
    OPT_LIBRARY_SCAN_INTERVAL_HOURS,
    OPT_MASTER_HANDOFF_GRACE,
    OPT_MIN_SESSION,
    OPT_PARENTAL,
    OPT_PLAYERS,
    OPT_POST_SESSION_SUPPRESSION,
    OPT_RATING_OVERRIDES,
    OPT_RESET_HISTORY,
    OPT_SAME_GAME_PREFIX_WORDS,
    OPT_SESSION_START_CONFIRM,
    OPT_TITLE_CLEANUPS,
    OPT_TITLE_OVERRIDES,
    OPT_TRANSITION_GRACE,
    OPT_USE_CACHE,
    OPT_XBOX_GHOST_SESSION_CHECK,
    OPT_XBOX_SESSION_START_CONFIRM,
    PLATFORM_CONFIG,
    PLATFORM_PRIORITY,
    PLAYER_EPIC_ACCOUNT_ID,
    PLAYER_GOG_USERNAME,
    PLAYER_PC_OVER_XBOX,
    PLAYER_PLATFORMS,
    TARGET_AGGREGATE_STEAM_SCAN_BUDGET,
    ZOMBIE_ATTRIBUTES,
)
from .device import (
    LIBRARY_GAMERTAG_PLATFORMS,
    _raw_owner_slug,
    async_fire_player_event,
    find_platform_sensor,
    gsa_sources,
    hub_device_info,
    library_gamertag,
    platform_source,
    player_device_info,
    resolve_registered_entity_id,
    safe_owner_slug,
)
from .library_scan import LibraryScanCoordinator
from .library_sensor import (
    TrophyLibraryLastSyncedSensor,
    TrophyLibraryPlatformSensor,
    TrophyLibrarySummarySensor,
)
from .play_archive import get_archive
from .screen_time import daily_limit
from .utils import (
    _calculate_time_ago_v2,
    _elapsed_seconds,
    _format_game_name_for_display,
    _format_time,
    _get_gamertag_from_entity,
    _is_same_base_game,
    _normalize_game_name,
    _parse_relative_time_from_status,
    _safe_parse_datetime,
    case_variant_spellings,
    get_base_game_name,
    merge_case_variants,
    safe_url,
    saved_art_files,
    top_n_games,
    url_host_matches,
)

XBOX_IDLE_STATES = frozenset(s.lower() for s in PLATFORM_CONFIG["xbox"]["idle_states"])
# How far before a session's start Xbox's "Last online" time may sit and
# still count as seen for it (polling lag; see _is_xbox_ghost_session).
XBOX_GHOST_SLACK_SECONDS = 60


def _parse_fraction_attr(value):
    """Parses the Xbox integration's "31 / 50"-style attribute strings into
    (earned, total) ints. Returns (None, None) for anything unparseable."""
    if not value or not isinstance(value, str) or "/" not in value:
        return (None, None)
    try:
        earned_str, total_str = value.split("/", 1)
        return (int(earned_str.strip()), int(total_str.strip()))
    except (ValueError, TypeError):
        return (None, None)


class _DerivedHistoryStats(NamedTuple):
    rolling_breakdown: dict
    calendar_breakdown: dict
    rolling_longest: dict
    calendar_longest: dict
    history_attr: dict
    all_time_total_hours: float
    all_time_top_games: list


# ------------------------------------------------------------------
# 1. PLATFORM SENSOR CLASS
# ------------------------------------------------------------------


def _parse_day(value):
    """Parses a play-history day key. They're always YYYY-MM-DD, so the
    fast fixed-format parse almost always applies; anything else still
    gets dateutil's lenient parse, exactly as before."""
    try:
        return date.fromisoformat(value)
    except ValueError:
        return parser.parse(value).date()


def _week_key(day):
    """Key for the Sunday-to-Saturday week containing `day`: the ISO date of
    its Sunday. This used to be strftime("%Y-%U"), which puts the days before
    a year's first Sunday in week "00" -- so the week containing Jan 1 had
    two keys and the weekly totals rolled over twice, once mid-week."""
    return (day - timedelta(days=(day.weekday() + 1) % 7)).isoformat()


_LEGACY_WEEK_KEY_RE = re.compile(r"^\d{4}-\d{2}$")


def _migrate_week_key(value):
    """A stored week key in _week_key's format. A legacy "%Y-%U" key becomes
    its week's Sunday ("2027-00" and "2026-52" are both 2026-12-27), so
    updating mid-week doesn't count as a new week."""
    if isinstance(value, str) and _LEGACY_WEEK_KEY_RE.match(value):
        try:
            return datetime.strptime(f"{value}-0", "%Y-%U-%w").date().isoformat()
        except ValueError:
            return value
    return value


def _day_week_key(date_str):
    """_week_key for a play_history day key, or None if it doesn't parse."""
    try:
        return _week_key(_parse_day(date_str))
    except (ValueError, OverflowError, TypeError):
        return None


def _agent_attr(attrs, name):
    """A Gaming Status Agent attribute, or None when absent -- the Agent fills
    empty fields with the text "None"."""
    value = str(attrs.get(name) or "").strip()
    return value if value.lower() not in ("", "none", "unknown") else None


def _gsa_source_in_game(state) -> bool:
    """Whether one Gaming Status Agent sensor's state reports a game: it
    exists, is available, and names a game on some launcher. The Agent's
    idle payload is state/Game Title "Offline" with Launcher "None"."""
    if state is None:
        return False
    if str(state.state).lower().strip() in (
        "unavailable",
        "unknown",
        "offline",
        "none",
        "",
    ):
        return False
    attrs = state.attributes
    title = str(attrs.get("Game Title") or state.state).lower().strip()
    if title in ("offline", "none", "unavailable", "unknown", ""):
        return False
    return _agent_attr(attrs, "Launcher") is not None


def select_gsa_source(states, ordered_ids, incumbent=None):
    """Which of a player's Gaming Status Agent sensors feeds the tracker.

    states maps entity ID -> State (or None); ordered_ids is the player's
    list, primary first. The machine already being followed keeps the
    tracker while it's in a game, so a second computer starting a game
    doesn't take over mid-session. Otherwise the in-game machine whose
    session started first (the Agent's "Start Time"; list order breaks
    ties) wins. With none in a game, the last-followed machine keeps
    feeding it, so its offline transition ends the session, else the
    primary. None only when ordered_ids is empty."""
    if not ordered_ids:
        return None
    if incumbent in ordered_ids and _gsa_source_in_game(states.get(incumbent)):
        return incumbent
    playing = [
        (str(states[eid].attributes.get("Start Time") or "~"), index, eid)
        for index, eid in enumerate(ordered_ids)
        if _gsa_source_in_game(states.get(eid))
    ]
    if playing:
        return min(playing)[2]
    return incumbent if incumbent in ordered_ids else ordered_ids[0]


def _gsa_native_platform(launcher):
    """The native platform key ("steam"/"xbox") a Gaming Status Agent
    launcher corresponds to, or None. The Agent's optional Steam and Xbox
    detection is a stand-in for the native integrations, so those games are
    reported as Steam/Xbox rather than as GSA."""
    key = str(launcher or "").strip().lower()
    return key if key in GSA_NATIVE_LAUNCHERS else None


def _effective_platform_key(platform_key, launcher=None):
    """Platform key a game should be attributed to: a Gaming Status Agent
    Steam/Xbox game counts as Steam/Xbox; everything else keeps its own."""
    if platform_key == "gsa":
        return _gsa_native_platform(launcher) or "gsa"
    return platform_key


def _platform_display_name(platform_key, launcher=None):
    """Human-readable platform name. A Gaming Status Agent sensor reports as
    whichever launcher it saw the game on, falling back to the Agent's own
    name when no launcher is known."""
    if platform_key == "gsa" and launcher and str(launcher).lower() != "none":
        return str(launcher)
    return PLATFORM_CONFIG.get(platform_key, {}).get(
        "name_suffix", str(platform_key).title()
    )


def _platform_icon(platform_key, launcher=None, default="mdi:monitor"):
    """Icon for a platform, using the launcher's own icon for a Gaming Status
    Agent sensor when there is a recognizable one."""
    if platform_key == "gsa" and launcher:
        icon = GSA_LAUNCHER_ICONS.get(str(launcher).lower())
        if icon:
            return icon
    return PLATFORM_CONFIG.get(platform_key, {}).get("icon", default)


class PersistentStatusSensor(RestoreEntity, SensorEntity):
    _attr_should_poll = False

    _unrecorded_attributes = frozenset(
        {
            "secondary",
            "game_cover_art",
            "game_hero_art",
            "game_logo_art",
            "game_icon_art",
            "entity_picture",
            "cached_game_cover",
            "last_online_valid_timestamp",
            "current_game",
            "timer_status",
            "weekly_game_breakdown",
            "longest_session_details",
            "rolling_weekly_breakdown",
            "rolling_longest_session_details",
            "calendar_weekly_breakdown",
            "calendar_weekly_breakdown_last_week",
            "calendar_longest_session_details",
            "last_played_game",
            "daily_play_time",
            "weekly_play_time",
            "weekly_play_time_last_week",
            "play_history",
            "game_content_rating",
            "recent_sessions",
            "recent_achievements",
            "all_time_total_hours",
            "all_time_session_count",
            "all_time_top_games",
            "current_game_achievements_earned",
            "current_game_achievements_total",
            "achievements_source",
            "current_game_gamerscore_earned",
            "current_game_gamerscore_total",
            "current_game_trophies_bronze",
            "current_game_trophies_bronze_total",
            "current_game_trophies_silver",
            "current_game_trophies_silver_total",
            "current_game_trophies_gold",
            "current_game_trophies_gold_total",
            "current_game_trophies_platinum",
            "current_game_trophies_platinum_total",
            "recent_unlocked_achievements",
            "recent_unlocked_trophies",
            "gamertag",
            "play_start_time",
            "xbox_suppressed",
            "game_dominant_color",
            "color_extraction_enabled",
        }
    )

    def __init__(
        self,
        hass,
        source_entity_id,
        gaming_type,
        owner_name,
        ghosted_by=None,
        exclude_games=None,
        active_settings=None,
        global_exclusions=None,
        available_avatars=None,
        ps3_entity_id=None,
        device_info=None,
        clear_achievements_requested=False,
        config_entry=None,
        achievement_tracking_enabled=True,
        multi_steam_account_household=False,
        epic_account_id=None,
        ubisoft_tracking_enabled=False,
        gog_username=None,
        pc_over_xbox=False,
    ):
        # A Gaming Status Agent tracker can be fed by several Agent sensors
        # (one per computer). The first is the primary: it keys the
        # unique_id, exactly as the single sensor always has.
        source_entity_ids = (
            gsa_sources(source_entity_id)
            if gaming_type == "gsa"
            else [source_entity_id]
        )
        if gaming_type == "gsa":
            source_entity_id = source_entity_ids[0] if source_entity_ids else ""

        # --- SILENT AUTO-CORRECTION FOR CONSOLES ---
        # Migrate legacy _online_status / _onlinestatus sources to _now_playing.
        # Use the device registry to find the translated "now_playing" entity so
        # non-English locales (e.g. _spielt_gerade) resolve correctly.
        if gaming_type == "playstation":
            for old_suffix in ["_online_status", "_onlinestatus"]:
                if source_entity_id.endswith(old_suffix):
                    try:
                        reg = er.async_get(hass)
                        old_entry = reg.async_get(source_entity_id)
                        found = False
                        if old_entry and old_entry.device_id:
                            for d in er.async_entries_for_device(
                                reg, old_entry.device_id
                            ):
                                if (
                                    d.domain == "sensor"
                                    and getattr(d, "translation_key", None)
                                    == "now_playing"
                                ):
                                    source_entity_id = d.entity_id
                                    found = True
                                    break
                        if not found:
                            source_entity_id = (
                                source_entity_id[: -len(old_suffix)] + "_now_playing"
                            )
                    except Exception:
                        source_entity_id = (
                            source_entity_id[: -len(old_suffix)] + "_now_playing"
                        )
                    break
        elif gaming_type == "xbox":
            for wrong_suffix in ["_now_playing", "_last_online"]:
                if wrong_suffix in source_entity_id:
                    try:
                        reg = er.async_get(hass)
                        wrong_entry = reg.async_get(source_entity_id)
                        found = False
                        if wrong_entry and wrong_entry.device_id:
                            for d in er.async_entries_for_device(
                                reg, wrong_entry.device_id
                            ):
                                if (
                                    d.domain == "sensor"
                                    and getattr(d, "translation_key", None) == "status"
                                ):
                                    source_entity_id = d.entity_id
                                    found = True
                                    break
                        if not found:
                            source_entity_id = source_entity_id.replace(
                                wrong_suffix, "_status"
                            )
                    except Exception:
                        source_entity_id = source_entity_id.replace(
                            wrong_suffix, "_status"
                        )
                    break

        self.hass = hass
        self._source_entity_id = source_entity_id
        self._source_entity_ids = (
            source_entity_ids if gaming_type == "gsa" else [source_entity_id]
        )
        # The Agent sensor currently feeding a multi-computer GSA tracker
        # (see select_gsa_source).
        self._active_source = None
        self._gaming_type = gaming_type
        self._owner_name = owner_name
        self._ghosted_by = ghosted_by or []
        self._ghost_missing_warned = set()
        self._init_time = dt_util.now()
        self._available_avatars = available_avatars or []

        self._avatar_entity_id = None
        self._xbox_now_playing_entity_id = None
        # HA Xbox's "Last online" sensor on the same device, for the opt-in
        # ghost-session check. Found in async_added_to_hass.
        self._xbox_last_online_entity_id = None
        # This player's Discord and Gaming Status Agent sensors come before
        # Xbox for a game played on a PC (opt-in, see _yields_to).
        self._pc_over_xbox = pc_over_xbox
        # Xbox only: (game, device) from the Now playing sensor. Kept after
        # Xbox stops naming the game, which it does every minute or so.
        self._xbox_device = None
        # Xbox only: why the current session is known to be real, once
        # something has shown it (see _note_xbox_play_proof).
        self._xbox_play_proof = None
        # steam_online's per-account Now playing / Last online sensors (same
        # device as the account sensor). Only read once the account sensor's
        # deprecated game/last_online attributes are gone -- see
        # _steam_source_attrs.
        self._steam_now_playing_entity_id = None
        self._steam_last_online_entity_id = None
        self._ps3_entity_id = ps3_entity_id

        self._exclude_games = {_normalize_game_name(g) for g in (exclude_games or [])}
        self._global_exclusions_lower = {
            _normalize_game_name(x) for x in (global_exclusions or [])
        }

        self._active_settings = active_settings or {
            "RESET_HISTORY": DEFAULT_RESET_HISTORY,
            "GRACE_PERIOD_SECONDS": DEFAULT_GRACE_PERIOD_SECONDS,
            "AWAY_GRACE_PERIOD_SECONDS": DEFAULT_AWAY_GRACE_PERIOD_SECONDS,
            "GAME_TRANSITION_GRACE_SECONDS": DEFAULT_GAME_TRANSITION_GRACE_SECONDS,
            "MIN_SESSION_DURATION": DEFAULT_MIN_SESSION_DURATION,
            "SAME_GAME_PREFIX_WORDS": DEFAULT_SAME_GAME_PREFIX_WORDS,
            "SESSION_START_CONFIRM_SECONDS": DEFAULT_SESSION_START_CONFIRM_SECONDS,
            "XBOX_SESSION_START_CONFIRM_SECONDS": (
                DEFAULT_XBOX_SESSION_START_CONFIRM_SECONDS
            ),
            "XBOX_GHOST_SESSION_CHECK": DEFAULT_XBOX_GHOST_SESSION_CHECK,
            "POST_SESSION_SUPPRESSION_SECONDS": (
                DEFAULT_POST_SESSION_SUPPRESSION_SECONDS
            ),
            # Not read by this class today (only Master/PC use it, and they
            # take it as a scalar), but kept in sync with the real dict in
            # async_setup_entry -- this fallback is `or`-based, not merged
            # per-key, so any key missing here is a KeyError waiting for the
            # first caller that omits active_settings.
            "MASTER_HANDOFF_GRACE_SECONDS": DEFAULT_MASTER_HANDOFF_GRACE_SECONDS,
        }

        self._attr_native_value = "Offline"
        self._attr_extra_state_attributes = {
            "secondary": "Offline",
            "daily_play_time": 0,
            "weekly_play_time": 0,
            "weekly_play_time_last_week": 0,
        }
        self._attr_entity_picture = None
        self._previous_state = None
        self._previous_state_online = None
        self._temp_game_lost_time = None
        self._ha_offline_timestamp = None
        self._last_online_valid_timestamp = None
        self._last_game_stopped_timestamp = None
        # Discord-only: event-freshness tracking used by the "discord"
        # branch of _get_platform_data to tell a genuinely NEW Discord
        # presence event apart from a stale one still describing a console
        # session that already ended (Discord's own gateway/account-
        # connection relay has its own independent latency, decoupled from
        # the real console state). _discord_last_event_at only advances on
        # an actual SUBSTANCE change in what Discord reports (see
        # _async_discord_update's _discord_last_reported_key comparison) --
        # not on every bus event received, since Discord's gateway can
        # re-fire presence-update events that merely re-announce the same
        # already-known activity, which would otherwise always look "just
        # now" and defeat this check entirely.
        self._discord_last_event_at = None
        self._discord_last_reported_key = None
        # The most recent (state, attrs) Discord delivered, so an expired
        # grace period can be re-evaluated without waiting for another
        # gateway event -- see _update_play_time's limbo self-heal.
        self._discord_last_event = None
        self._console_last_active_at = {}

        # Artwork Caches
        self._cached_game_cover = None
        self._cached_game_hero = None
        self._cached_game_logo = None
        self._cached_game_icon = None
        self._cached_game_color = None
        self._color_history_cache = {}

        # Content-rating cache
        self._cached_game_rating = None
        self._rating_fetch_attempted = False

        # Native achievement/trophy enrichment (steam/xbox/playstation only;
        # opt-in via OPT_ENABLE_ACHIEVEMENT_TRACKING -- see utils.py).
        self._cached_achievements_earned = None
        self._cached_achievements_total = None
        self._cached_achievements_source = None
        self._cached_gamertag = None
        # Gaming Status Agent only: the PC launcher the current (or last)
        # game came from, e.g. "Epic". Kept across offline so "last seen"
        # labels still name the right launcher.
        self._cached_launcher = None
        # Gaming Status Agent only: the console an emulator (RetroArch, PCSX2,
        # RPCS3) ran the current (or last) game for, e.g. "Super Nintendo".
        # Set alongside _cached_launcher, so a game that isn't emulated
        # clears it.
        self._cached_console = None
        # Launcher per game seen this run, so a session that ends after a
        # switch to a game on another launcher is still labelled correctly.
        self._launcher_by_game = {}
        # Gamertag per game seen this run, recorded on each session. Keyed
        # by game for the same reason: on a direct switch the new game's
        # payload has already replaced _cached_gamertag by the time the
        # previous session is closed.
        self._gamertag_by_game = {}
        self._cached_gamerscore_earned = None
        self._cached_gamerscore_total = None
        self._cached_trophies_earned = None
        self._cached_trophies_total = None
        self._cached_recent_unlocks = []
        self._achievements_fetch_attempted = False
        self._last_achievements_check_dt = None
        self._cached_steam_appid = None
        # Gaming Status Agent only: the player's public Epic profile (set
        # only when Epic achievement tracking is on for this player), and
        # the current Epic game's sandboxId when the Agent reports it plus
        # the raw title used to look it up, reused by the periodic recheck.
        self._epic_account_id = epic_account_id
        self._cached_epic_sandbox_id = None
        self._epic_query_title = None
        # Gaming Status Agent only: the same for GOG -- the player's public
        # GOG profile username (set only when GOG achievement tracking is on
        # for this player), the current GOG game's product ID when the Agent
        # reports it, and the raw title used to look it up.
        self._gog_username = gog_username
        self._cached_gog_game_id = None
        self._gog_query_title = None
        # Gaming Status Agent only: Ubisoft achievements pushed by the Agent
        # over MQTT (see ubisoft_feed.py) -- the topic base it advertises, and
        # the running Ubisoft game's ID.
        self._ubisoft_tracking_enabled = ubisoft_tracking_enabled
        self._ubisoft_topic = None
        self._ubisoft_game_id = None
        self._unsub_ubisoft = None

        # Resolved once in async_added_to_hass from the owning steam_online/
        # playstation_network config entry (or the manual override), reused
        # for every enrichment fetch for this sensor's lifetime.
        self._steam_api_key = None
        self._steam_id64 = None
        # Tri-state -- see utils.resolve_steam_credentials' is_confirmed_owner
        # docstring. Only ever meaningfully False when
        # self._multi_steam_account_household is also True (set below).
        self._steam_confirmed_owner = None
        self._psn_npsso = None
        self._psn_account_id = None
        self._xbox_config_entry = None
        self._xbox_oauth_session = None
        self._xbox_xuid = None

        # One-shot: consumed and cleared by async_added_to_hass on the very
        # next load, which also flips the "Clear achievement/trophy
        # history" checkbox itself back off (self._config_entry below), so
        # this only ever fires once per checkbox toggle, not on every
        # future restart.
        self._clear_achievements_requested = clear_achievements_requested
        self._config_entry = config_entry
        # Per-player override of the global achievement/trophy tracking
        # toggle -- already ANDed with the global flag by the caller
        # (async_setup_entry), so this single attribute is the correct,
        # final gate for every behavioral check in this class.
        self._achievement_tracking_enabled = achievement_tracking_enabled
        # Only matters for Steam -- see utils.resolve_steam_credentials'
        # is_confirmed_owner docstring for the full rationale (only a real
        # cross-contamination risk once 2+ distinct Steam accounts are
        # configured across the whole household).
        self._multi_steam_account_household = multi_steam_account_household

        self._current_game = None
        self._play_start_time = None
        self._last_played_game = None

        # New Rich Tracking Data
        self._weekly_game_breakdown = {}
        self._longest_session_details = {"game": None, "duration": 0}

        # Cached derived history stats; see _compute_derived_history_stats.
        self._history_version = 0
        self._derived_history = None
        self._derived_history_key = None
        # Archived-days half of those stats. Not invalidated by the per-tick
        # _bump_playtime (which only touches today), so a running session
        # doesn't re-parse and re-scan every past day every 30s.
        self._past_history_version = 0
        self._past_history = None
        self._past_history_key = None

        # All-time (lifetime) tracking data. Never pruned, unlike
        # _weekly_game_breakdown/_play_history -- lives only in the JSON
        # store and a small bounded attribute summary, never the recorder.
        self._all_time_game_seconds = {}
        self._all_time_session_count = 0
        self._all_time_seeded = False

        self._daily_play_time = 0
        self._weekly_play_time = 0
        self._weekly_play_time_last_week = 0
        # Per-game analog of _weekly_play_time_last_week -- a snapshot of
        # the just-ended calendar week's full per-game breakdown, captured
        # at the exact moment _check_daily_reset detects the week boundary
        # crossing (not reconstructed later from play_history on demand,
        # which isn't retained long enough to do that reliably past the
        # first day or two of a new week).
        self._calendar_weekly_breakdown_last_week = {}
        self._play_history = {}
        self._recent_sessions = []
        # Cross-game, cross-session achievement/trophy unlock history --
        # unlike _cached_recent_unlocks (the current game's own snapshot,
        # wiped on every game switch), this accumulates and persists the
        # same way _recent_sessions does. See _ingest_recent_unlocks.
        self._recent_achievements = []
        # State write pending after unlocks arrived from outside this sensor's
        # own update flow; see _schedule_unlock_publish.
        self._unlock_publish_unsub = None
        self._cached_history_seconds = 0
        self._local_avatar_path = None
        self._default_avatar_path = None
        self._cover_fetch_attempted = False
        self._art_verify_pending = False

        self._away_start_timestamp = None
        self._away_timeout_deducted = False

        self._last_state_change_ts = None
        self._last_update_dt = None

        self._backup_last_session_time = 0
        self._backup_last_online_timestamp = None
        self._backup_last_played_game = None
        self._backup_last_game_stopped_timestamp = None
        # Game whose newest session was deleted and fallen back from. Xbox's
        # offline presence keeps reporting it as last seen, so that report
        # is ignored until the next session starts.
        self._deleted_last_seen_game = None
        self._temp_offline_start = None
        # Session-start confirmation (SESSION_START_CONFIRM_SECONDS, 0 = off).
        # A newly seen game is held here instead of starting a session, until
        # the source is re-read and still reports it. Deliberately NOT stored
        # in _current_game: _unified_update clears that whenever the published
        # state is "Offline", which is exactly what this holds it at.
        # Deliberately not persisted either -- a pending game that didn't
        # confirm before a restart is simply re-detected from live source
        # state by async_added_to_hass's own forced update.
        self._pending_game = None
        self._pending_first_seen = None
        self._pending_unsub = None
        self._daily_play_time_yesterday = 0
        self._last_reset_date = None
        self._last_weekly_reset = None
        self._last_session_play_time = 0
        self._session_ticks_persistent = {}
        self._active_elsewhere_blocked_seconds = {}
        # The same two counters, broken down by the local calendar day the
        # seconds were accrued on -- {game: {"YYYY-MM-DD": seconds}}. The
        # flat versions above span midnight, which is what made a session's
        # close-time reconciliation file all of its catch-up seconds onto
        # the closing day. These let that reconciliation be exact per day.
        self._session_ticks_by_day = {}
        self._active_elsewhere_blocked_by_day = {}

        config = PLATFORM_CONFIG[gaming_type]
        self._attr_icon = config["icon"]
        safe_owner = safe_owner_slug(self._owner_name)

        self._store = Store(
            hass, 1, f"gaming_status.{safe_owner}_{gaming_type}_history"
        )

        self._desired_entity_id = f"sensor.gaming_status_{safe_owner}_{gaming_type}"
        self.entity_id = self._desired_entity_id
        self._attr_unique_id = (
            f"gaming_status_{safe_owner}_{source_entity_id}_tracker_v6"
        )
        self._attr_name = f"{self._owner_name} {config['name_suffix']}"
        self._attr_device_info = device_info

    @property
    def native_value(self):
        return self._attr_native_value

    @property
    def available(self):
        return True

    def _mark_history_changed(self):
        """Invalidate the cached derived-history stats."""
        self._history_version += 1
        self._past_history_version += 1

    def _bump_playtime(self, game, delta):
        """Credit `delta` seconds to `game` in both the weekly (pruned) and
        all-time (never pruned) breakdowns together, so they can't drift."""
        if not game or delta <= 0:
            return
        self._weekly_game_breakdown[game] = self._weekly_game_breakdown.get(
            game, 0
        ) + int(delta)
        self._all_time_game_seconds[game] = self._all_time_game_seconds.get(
            game, 0
        ) + int(delta)
        # Today's totals only -- archived days are untouched.
        self._history_version += 1

    def _unbump_playtime(self, game, delta):
        """Roll back `delta` seconds from both breakdowns together -- used
        when a session turns out to be too short and gets discarded, so a
        junk launch doesn't permanently inflate the lifetime total either."""
        if not game or delta <= 0:
            return
        if game in self._weekly_game_breakdown:
            self._weekly_game_breakdown[game] = max(
                0, self._weekly_game_breakdown[game] - delta
            )
            if self._weekly_game_breakdown[game] == 0:
                del self._weekly_game_breakdown[game]
        if game in self._all_time_game_seconds:
            self._all_time_game_seconds[game] = max(
                0, self._all_time_game_seconds[game] - delta
            )
            if self._all_time_game_seconds[game] == 0:
                del self._all_time_game_seconds[game]
        self._mark_history_changed()

    @staticmethod
    def _bump_day_map(mapping, game, seconds, when=None):
        """Add `seconds` to mapping[game][local date of `when`]."""
        if not game or not seconds:
            return
        day = dt_util.as_local(when or dt_util.now()).strftime("%Y-%m-%d")
        per_game = mapping.setdefault(game, {})
        per_game[day] = int(per_game.get(day, 0)) + int(seconds)

    @staticmethod
    def _wall_clock_by_local_day(start_dt, end_dt):
        """Wall-clock seconds per local calendar day across [start, end)."""
        per_day = {}
        cursor = dt_util.as_local(start_dt)
        local_end = dt_util.as_local(end_dt)
        while cursor < local_end:
            day = cursor.date()
            next_midnight = dt_util.start_of_local_day(day + timedelta(days=1))
            segment_end = min(next_midnight, local_end)
            per_day[day] = per_day.get(day, 0) + _elapsed_seconds(cursor, segment_end)
            cursor = segment_end
        return per_day

    def _credit_seconds_across_days(self, game, start_dt, end_dt, seconds):
        """Apportion `seconds` proportionally across the local calendar days
        spanned by [start_dt, end_dt) and credit each day its own share.

        Used where the seconds really are spread evenly over the span -- the
        grace-period repayment, which is a contiguous block of time nobody
        ticked. The session-close reconciliation instead builds exact
        per-day shares from recorded per-day ticks and calls
        _credit_seconds_by_day directly, because there the loss is usually
        concentrated on one side of midnight (an HA restart, a long stall)
        and a proportional split would leave most of it misfiled."""
        if not game or not seconds:
            return {}
        seconds = int(seconds)
        total = _elapsed_seconds(start_dt, end_dt)
        per_day = self._wall_clock_by_local_day(start_dt, end_dt) if total > 0 else {}
        if not per_day:
            # Degenerate span -- fall back to today's buckets, i.e. exactly
            # what every caller did before this helper existed.
            per_day = {dt_util.as_local(dt_util.now()).date(): 1}
            total = 1

        # The final day absorbs the rounding remainder so the parts always
        # sum to exactly `seconds`.
        days = sorted(per_day)
        assigned = 0
        shares = {}
        for day in days[:-1]:
            share = int(seconds * (per_day[day] / total))
            shares[day] = share
            assigned += share
        shares[days[-1]] = seconds - assigned
        self._credit_seconds_by_day(game, shares)
        return shares

    def _session_close_gap_shares(
        self, start_dt, end_dt, gap, ticks_by_day, blocked_by_day
    ):
        """Split a session's close-time reconciliation gap across the local
        days it spanned, using each day's own recorded ticks rather than a
        proportional guess.

        Per day, the shortfall is (wall clock - blocked - ticked). Those
        shortfalls are what `gap` is made of, so distributing `gap` in
        proportion to them puts the seconds back on the days that actually
        lost them. When no day shows a shortfall (or the records are missing
        entirely, e.g. a session restored from a Store written before this
        existed), fall back to splitting by wall clock -- the best guess
        available, and still better than crediting one day for all of it.

        The last day absorbs the rounding remainder, so the shares always
        sum to exactly `gap`."""
        wall = self._wall_clock_by_local_day(start_dt, end_dt)
        if not wall:
            return {dt_util.as_local(dt_util.now()).date(): int(gap)}

        shortfalls = {}
        for day, secs in wall.items():
            key = day.strftime("%Y-%m-%d")
            missing = (
                secs
                - int(blocked_by_day.get(key, 0) or 0)
                - int(ticks_by_day.get(key, 0) or 0)
            )
            shortfalls[day] = max(0.0, missing)

        weights = shortfalls if sum(shortfalls.values()) > 0 else wall
        total = sum(weights.values())
        if total <= 0:
            return {max(wall): int(gap)}

        days = sorted(weights)
        assigned = 0
        shares = {}
        for day in days[:-1]:
            share = int(gap * (weights[day] / total))
            shares[day] = share
            assigned += share
        shares[days[-1]] = int(gap) - assigned
        return shares

    def _credit_seconds_by_day(self, game, shares):
        """Credit `shares` ({local date: seconds}) to the days they were
        actually played on, instead of dumping the whole amount into
        whichever bucket happens to be live right now.

        Every other credit path here is day-agnostic -- _bump_playtime and
        _daily_play_time both write into "today", which is correct for the
        live 30s tick (it runs after _check_daily_reset) but wrong for the
        catch-up amounts reconciled at session close and after a grace
        period, which can cover time earned before local midnight. Without
        this, a session running 21:45 -> 02:46 files its entire tick gap
        onto the closing day, making yesterday read low and today high by
        the same amount.

        A share may be negative (a tick over-count correction). Today's
        share goes through the normal _bump_playtime/_daily_play_time path;
        prior days are written straight into their archived _play_history
        entry. A day already pruned out of retention is skipped -- its
        seconds are simply not re-credited anywhere, which is preferable to
        misfiling them onto a day they don't belong to."""
        if not game or not shares:
            return
        today = dt_util.as_local(dt_util.now()).date()
        history_changed = False
        for day, share in shares.items():
            if not share:
                continue
            if day >= today:
                if share > 0:
                    self._bump_playtime(game, share)
                else:
                    self._unbump_playtime(game, -share)
                self._daily_play_time = max(
                    0, int((self._daily_play_time or 0) + share)
                )
                self._weekly_play_time = max(
                    0, int((self._weekly_play_time or 0) + share)
                )
                continue

            day_data = self._play_history.get(day.strftime("%Y-%m-%d"))
            if not isinstance(day_data, dict):
                # Already pruned, or never archived -- nothing to correct.
                continue
            day_data["total_seconds"] = max(
                0, int(day_data.get("total_seconds", 0) or 0) + share
            )
            breakdown = day_data.setdefault("game_breakdown", {})
            breakdown[game] = max(0, int(breakdown.get(game, 0) or 0) + share)
            if not breakdown[game]:
                del breakdown[game]
            history_changed = True
            # The all-time total is day-agnostic, so it still needs the
            # seconds regardless of which day they land on.
            if share > 0:
                self._all_time_game_seconds[game] = (
                    self._all_time_game_seconds.get(game, 0) + share
                )
            elif game in self._all_time_game_seconds:
                self._all_time_game_seconds[game] = max(
                    0, self._all_time_game_seconds[game] + share
                )
                if not self._all_time_game_seconds[game]:
                    del self._all_time_game_seconds[game]
            self._weekly_play_time = max(0, int((self._weekly_play_time or 0) + share))

        if history_changed:
            self._mark_history_changed()

    @property
    def game_colors(self) -> dict[str, str]:
        """{game: its artwork's main color}, for recently played games."""
        return {
            game: entry["color"]
            for game, entry in self._color_history_cache.items()
            if isinstance(entry, dict) and entry.get("color")
        }

    @callback
    def _get_store_data(self):
        return {
            "history": self._play_history,
            "recent_sessions": getattr(self, "_recent_sessions", []),
            "recent_achievements": getattr(self, "_recent_achievements", []),
            "backups": {
                "backup_last_session_time": self._backup_last_session_time,
                "backup_last_online_timestamp": self._backup_last_online_timestamp,
                "backup_last_played_game": self._backup_last_played_game,
                "backup_last_game_stopped_timestamp": getattr(
                    self, "_backup_last_game_stopped_timestamp", None
                ),
            },
            "internal_state": {
                "temp_offline_start": self._temp_offline_start.isoformat()
                if self._temp_offline_start
                else None,
                "daily_play_time_yesterday": self._daily_play_time_yesterday,
                "last_reset_date": self._last_reset_date,
                "last_weekly_reset": self._last_weekly_reset,
                "last_session_play_time": self._last_session_play_time,
                "deleted_last_seen_game": self._deleted_last_seen_game,
                "xbox_play_proof": self._xbox_play_proof,
                "xbox_device": self._xbox_device,
                "weekly_game_breakdown": self._weekly_game_breakdown,
                "calendar_weekly_breakdown_last_week": (
                    self._calendar_weekly_breakdown_last_week
                ),
                "longest_session_details": self._longest_session_details,
                "session_ticks": self._session_ticks_persistent,
                "blocked_seconds": self._active_elsewhere_blocked_seconds,
                "session_ticks_by_day": self._session_ticks_by_day,
                "blocked_seconds_by_day": self._active_elsewhere_blocked_by_day,
                "daily_play_time": getattr(self, "_daily_play_time", 0),
                "weekly_play_time": getattr(self, "_weekly_play_time", 0),
                "weekly_play_time_last_week": getattr(
                    self, "_weekly_play_time_last_week", 0
                ),
            },
            "cached_game_cover": getattr(self, "_cached_game_cover", None),
            "game_hero_art": getattr(self, "_cached_game_hero", None),
            "game_logo_art": getattr(self, "_cached_game_logo", None),
            "game_icon_art": getattr(self, "_cached_game_icon", None),
            "game_dominant_color": getattr(self, "_cached_game_color", None),
            "color_history_cache": getattr(self, "_color_history_cache", {}),
            "cached_game_rating": getattr(self, "_cached_game_rating", None),
            "cached_achievements_earned": getattr(
                self, "_cached_achievements_earned", None
            ),
            "cached_achievements_total": getattr(
                self, "_cached_achievements_total", None
            ),
            "cached_achievements_source": getattr(
                self, "_cached_achievements_source", None
            ),
            "cached_gamerscore_earned": getattr(
                self, "_cached_gamerscore_earned", None
            ),
            "cached_gamerscore_total": getattr(self, "_cached_gamerscore_total", None),
            "cached_trophies_earned": getattr(self, "_cached_trophies_earned", None),
            "cached_trophies_total": getattr(self, "_cached_trophies_total", None),
            "cached_recent_unlocks": getattr(self, "_cached_recent_unlocks", []),
            "all_time": {
                "game_seconds": getattr(self, "_all_time_game_seconds", {}),
                "session_count": getattr(self, "_all_time_session_count", 0),
                "seeded": getattr(self, "_all_time_seeded", False),
            },
        }

    def _breakdown_for_date_range(self, start_inclusive, end_exclusive):
        """Sum per-game seconds from self._play_history for archived
        calendar days in [start_inclusive, end_exclusive) -- shared by the
        weekly-rollover snapshot and the one-time backfill for a sensor
        whose Store predates calendar_weekly_breakdown_last_week existing.
        Only ever sees archived (already-ended) days, never today's still-
        live _weekly_game_breakdown -- correct for both callers, since by
        the time the rollover snapshot runs the outgoing week's final day
        has already been archived into play_history (see
        _check_daily_reset), and the backfill only ever targets a fully-
        completed prior week."""
        breakdown = {}
        for date_str, day_data in self._play_history.items():
            if not isinstance(day_data, dict):
                continue
            try:
                d = _parse_day(date_str)
            except (ValueError, OverflowError, TypeError):
                d = None
            if d is not None and start_inclusive <= d < end_exclusive:
                for game, secs in day_data.get("game_breakdown", {}).items():
                    breakdown[game] = breakdown.get(game, 0) + secs
        return breakdown

    def _check_daily_reset(self):
        now = dt_util.now()
        local_now = dt_util.as_local(now)
        current_date_str = local_now.strftime("%Y-%m-%d")
        current_week_str = _week_key(local_now.date())

        history_changed = False

        if self._last_reset_date != current_date_str:
            if self._last_reset_date and self._daily_play_time > 0:
                # _last_reset_date is restored from persisted data, so it
                # isn't fully trusted -- same reasoning as the cutoff-date
                # parse a few lines down. A malformed value falls back to
                # today's week rather than raising, which would otherwise
                # abort this whole daily reset instead of just mistagging
                # one archived day.
                try:
                    archived_week_str = _week_key(_parse_day(self._last_reset_date))
                except (ValueError, OverflowError, TypeError):
                    archived_week_str = current_week_str
                self._play_history[self._last_reset_date] = {
                    "total_seconds": self._daily_play_time,
                    "game_breakdown": dict(self._weekly_game_breakdown),
                    "longest_session": dict(self._longest_session_details),
                    "week_str": archived_week_str,
                }
                history_changed = True

            cutoff_date = (local_now - timedelta(days=8)).date()
            keys_to_remove = []
            for date_str in self._play_history:
                try:
                    d = _parse_day(date_str)
                    if d < cutoff_date:
                        keys_to_remove.append(date_str)
                except (ValueError, OverflowError, TypeError):
                    # Not a parseable date -- doesn't belong in a date-keyed
                    # history dict either way, so prune it rather than let it
                    # sit forever and inflate the rolling stats.
                    keys_to_remove.append(date_str)
            for k in keys_to_remove:
                del self._play_history[k]
                history_changed = True

            self._daily_play_time_yesterday = self._daily_play_time
            self._daily_play_time = 0

            self._weekly_game_breakdown = {}
            self._longest_session_details = {"game": None, "duration": 0}

            self._last_reset_date = current_date_str
            # Unconditional: breakdown/longest_session were reset above regardless of history_changed.
            self._mark_history_changed()

        self._last_weekly_reset = _migrate_week_key(self._last_weekly_reset)
        if self._last_weekly_reset != current_week_str:
            _LOGGER.debug(
                "Gaming Status: %s -- weekly rollover firing: "
                "last_weekly_reset=%r -> current_week_str=%r",
                self.entity_id,
                self._last_weekly_reset,
                current_week_str,
            )
            # Snapshot the just-ended calendar week's full per-game
            # breakdown before resetting -- computed from play_history
            # (already up to date: the daily-reset block above, which runs
            # first on the exact same boundary crossing, has already
            # archived the outgoing week's final day into it). Sunday-
            # anchored via the same formula as _compute_derived_history_
            # stats's week_start, computed fresh here (not reused from
            # there) so it's correct even if _check_daily_reset first
            # notices the new week a few days late (e.g. after a brief HA
            # outage spanning the boundary).
            this_week_start = local_now.date() - timedelta(
                days=(local_now.date().weekday() + 1) % 7
            )
            outgoing_week_start = this_week_start - timedelta(days=7)
            self._calendar_weekly_breakdown_last_week = self._breakdown_for_date_range(
                outgoing_week_start, this_week_start
            )

            self._weekly_play_time_last_week = self._weekly_play_time
            self._weekly_play_time = 0
            self._last_weekly_reset = current_week_str

        if history_changed:
            self._cached_history_seconds = sum(
                day.get("total_seconds", day) if isinstance(day, dict) else day
                for day in self._play_history.values()
            )
            self._store.async_delay_save(self._get_store_data, 5.0)

    def _is_ghost_session(self, game_name):
        if self._gaming_type != "xbox":
            return False
        if not game_name:
            return False
        if not self._ghosted_by:
            return False

        clean_target = _format_game_name_for_display(get_base_game_name(game_name))

        for ghost_entity_id in self._ghosted_by:
            state = self.hass.states.get(ghost_entity_id)
            if state is None:
                # Give referenced entities a brief window to finish being added
                # to hass after a restart/reload -- asyncio scheduling order
                # across many simultaneously-initializing entities isn't
                # guaranteed, so a miss in the first moments is expected, not
                # a misconfiguration. Don't mark it as warned during this
                # window, so a genuine miss still gets flagged once it ends.
                if dt_util.now() - self._init_time < timedelta(seconds=30):
                    continue
                if ghost_entity_id not in self._ghost_missing_warned:
                    self._ghost_missing_warned.add(ghost_entity_id)
                    _LOGGER.warning(
                        "Gaming Status: %s references %s (via suppresses_xbox_sensors) which no longer "
                        "exists -- this suppression rule will never trigger until it's corrected.",
                        self.entity_id,
                        ghost_entity_id,
                    )
                continue
            # The entity exists again -- clear any earlier "missing" warning so a
            # genuine future disappearance (not just a one-time startup race,
            # e.g. this sensor updating before the referenced one finished being
            # added to hass) is still reported instead of staying silenced forever.
            self._ghost_missing_warned.discard(ghost_entity_id)
            other_game = state.attributes.get("current_game") or state.state
            clean_other = _format_game_name_for_display(get_base_game_name(other_game))
            # Exact match always counts, independent of the same-game-prefix
            # setting below, so disabling that heuristic never accidentally
            # disables ghosting for identically-named games.
            is_match = _normalize_game_name(clean_target) == _normalize_game_name(
                clean_other
            ) or _is_same_base_game(
                clean_target,
                clean_other,
                self._active_settings["SAME_GAME_PREFIX_WORDS"],
            )
            _LOGGER.debug(
                "Gaming Status: %s ghost-check target=%r vs %s (state=%r, current_game=%r, normalized_other=%r) -> match=%s",
                self.entity_id,
                clean_target,
                ghost_entity_id,
                state.state,
                state.attributes.get("current_game"),
                clean_other,
                is_match,
            )
            if (
                state.state
                not in [STATE_UNKNOWN, STATE_UNAVAILABLE, "Offline", "offline"]
                and is_match
            ):
                return True
        return False

    def _yields_to(self, other_platform, game, defer_to=None):
        """Whether this sensor steps aside while `other_platform` tracks
        `game`: the platform priority order, with two exceptions.

        defer_to names a platform this sensor yields to regardless of the
        order (a Gaming Status Agent Steam/Xbox game yields to the native
        Steam/Xbox sensor).

        With the player's PC-over-Xbox option on, Discord and the Agent come
        before Xbox for a game on a PC. They see it running there, while Xbox
        only has its presence data. Both sides of each pair decide this from
        the same facts, or both would step aside (or neither).
        """
        if self._pc_over_xbox:
            pair = {self._gaming_type, other_platform}
            if pair == {"gsa", "xbox"}:
                return self._gaming_type == "xbox"
            if pair == {"discord", "xbox"} and self._xbox_plays_on_pc(game):
                return self._gaming_type == "xbox"
        if other_platform == defer_to:
            return True
        if self._gaming_type not in PLATFORM_PRIORITY:
            return True
        return PLATFORM_PRIORITY.index(other_platform) < PLATFORM_PRIORITY.index(
            self._gaming_type
        )

    def _sibling_sensor(self, platform):
        """This player's live sensor object for another platform, or None."""
        if getattr(self, "hass", None) is None:
            return None
        return find_platform_sensor(self.hass, self._owner_name, platform)

    def _xbox_plays_on_pc(self, game):
        """Whether Xbox last named `game` as being played on a Windows PC."""
        xbox = self if self._gaming_type == "xbox" else self._sibling_sensor("xbox")
        if xbox is None or not xbox._xbox_device:
            return False
        named, device = xbox._xbox_device
        return xbox_evidence.is_pc_device(device) and self._is_same_game(named, game)

    def _is_same_game(self, first, second):
        """Same game by displayed name, allowing for the same-game prefix
        setting, as the priority check compares them."""
        if not first or not second:
            return False
        first, second = (
            _format_game_name_for_display(get_base_game_name(name))
            for name in (first, second)
        )
        return _normalize_game_name(first) == _normalize_game_name(
            second
        ) or _is_same_base_game(
            first, second, self._active_settings["SAME_GAME_PREFIX_WORDS"]
        )

    def _reported_pc_game(self):
        """The game Discord or the Agent reports for this player right now,
        even while this sensor is stepping aside for another platform. Leaves
        out what Discord only relays from the player's Xbox account."""
        if self._gaming_type == "discord":
            if self._discord_last_event is None:
                return None
            game, attrs = self._discord_last_event
            app_id = str(attrs.get("application_id") or "")
            if not app_id or app_id == DISCORD_XBOX_CONNECTION_APP_ID:
                return None
        elif self._gaming_type == "gsa":
            source = self._current_source_state()
            if source is None:
                return None
            game = source.attributes.get("Game Title") or source.state
        else:
            return None
        if str(game).lower().strip() in (
            "offline",
            "online",
            "idle",
            "none",
            "unavailable",
            "unknown",
            "",
        ):
            return None
        return game

    def _is_game_active_elsewhere(
        self, current_game, prefetched_states=None, defer_to=None
    ):
        """prefetched_states: optional {entity_id: State|None} a caller has
        already fetched this update cycle (e.g. discord's console-active
        check) -- consulted instead of a fresh hass.states.get() for any
        entity_id it covers, to avoid re-fetching the same sibling state
        twice in one pass. Falls back to a live fetch for anything not in
        it, so this is a pure optimization -- identical results either way.
        """
        if not current_game:
            return False

        try:
            # Clean the same way regardless of caller, so platforms that pass
            # raw/uncleaned presence text (Steam, PlayStation, Playnite, Discord)
            # compare on equal footing with Xbox, which already cleans its own
            # game name before calling this. Without this, e.g. Discord reporting
            # "DOOM Eternal In the menu" while Xbox reports "DOOM Eternal" would
            # never match, and both platforms would tick playtime independently
            # for the same real session (double-counting).
            clean_current = _format_game_name_for_display(
                get_base_game_name(current_game)
            )
            post_session_window = (
                self._active_settings.get("POST_SESSION_SUPPRESSION_SECONDS", 0) or 0
            )

            for other_platform in PLATFORM_PRIORITY:
                if other_platform == self._gaming_type:
                    continue

                if not self._yields_to(other_platform, current_game, defer_to):
                    continue

                other_sensor_id = self._sibling_entity_id(other_platform)
                other_state = (
                    prefetched_states[other_sensor_id]
                    if prefetched_states and other_sensor_id in prefetched_states
                    else self.hass.states.get(other_sensor_id)
                )

                # The mirror of defer_to: a native Steam/Xbox sensor never
                # yields to a Gaming Status Agent sensor reporting a game on
                # that same launcher, or the two would each wait on the other.
                # Unless this player's PC trackers come before Xbox: then the
                # Agent doesn't yield (see _yields_to), so Xbox has to.
                if (
                    other_platform == "gsa"
                    and not (self._pc_over_xbox and self._gaming_type == "xbox")
                    and other_state
                    and _gsa_native_platform(other_state.attributes.get("launcher"))
                    == self._gaming_type
                ):
                    continue

                if other_state and str(other_state.state).lower() not in [
                    "offline",
                    "unavailable",
                    "unknown",
                    "source missing",
                ]:
                    other_game = (
                        other_state.attributes.get("current_game") or other_state.state
                    )
                    clean_other = _format_game_name_for_display(
                        get_base_game_name(other_game)
                    )
                    # Exact match always counts (see comment in _is_ghost_session);
                    # the same-game-prefix heuristic is an additional, configurable
                    # layer for phase-text variants that survive the cleanup above.
                    if _normalize_game_name(clean_current) == _normalize_game_name(
                        clean_other
                    ):
                        return True
                    if _is_same_base_game(
                        clean_current,
                        clean_other,
                        self._active_settings["SAME_GAME_PREFIX_WORDS"],
                    ):
                        return True
                elif post_session_window > 0 and self._recently_ended_elsewhere(
                    other_state, clean_current, post_session_window
                ):
                    return True
        except (AttributeError, KeyError) as err:
            _LOGGER.debug(
                "Gaming Status: %s cross-platform double-count guard skipped due to %s: %s",
                self.entity_id,
                type(err).__name__,
                err,
            )

        return False

    def _recently_ended_elsewhere(self, other_state, clean_current, window):
        """True if `other_state` (a higher-priority sibling that is now
        Offline) finished a session of `clean_current` within the last
        `window` seconds -- POST_SESSION_SUPPRESSION_SECONDS, opt-in.

        Some platforms keep reporting a game for minutes after it really
        closed (Xbox presence still showing a PC game after the Agent has
        already reported it gone). The live check in
        _is_game_active_elsewhere stops suppressing the instant the sibling
        goes Offline, so that leftover report would start a short duplicate
        session -- and, inside the notifier's same-game handoff window,
        swallow the real session's "finished playing" notification.

        The window counts from when the sibling went Offline (its state's
        last_changed), i.e. AFTER its own grace period, so any value adds
        time beyond the grace period instead of being used up by it.
        last_changed also resets when Home Assistant restarts, so the
        sibling's session must have genuinely ended recently too
        (last_online_valid_timestamp), or a restart would briefly suppress a
        game whose session on that sibling ended days ago.
        """
        if other_state is None or str(other_state.state).lower() != "offline":
            return False
        now = dt_util.now()
        went_offline = other_state.last_changed
        if went_offline is None or _elapsed_seconds(went_offline, now) > window:
            return False
        ended = _safe_parse_datetime(
            other_state.attributes.get("last_online_valid_timestamp")
        )
        # The session's end is backdated to when the game stopped, so it
        # precedes going Offline by up to the longest grace period, plus a
        # tick or two before the close is processed.
        longest_grace = max(
            self._active_settings["GRACE_PERIOD_SECONDS"],
            self._active_settings["AWAY_GRACE_PERIOD_SECONDS"],
        )
        if ended is None or _elapsed_seconds(ended, now) > window + longest_grace + 120:
            return False
        other_game = other_state.attributes.get("last_played_game")
        if not other_game:
            return False
        clean_other = _format_game_name_for_display(get_base_game_name(other_game))
        return _normalize_game_name(clean_current) == _normalize_game_name(
            clean_other
        ) or _is_same_base_game(
            clean_current,
            clean_other,
            self._active_settings["SAME_GAME_PREFIX_WORDS"],
        )

    def _platform_label(self, game=None, fallback_to_last=True):
        """Platform name recorded on sessions/achievements. For Gaming Status
        Agent this is the launcher it reported for that game (e.g. "Epic", or
        "Custom" for the Agent's own custom-game rules)."""
        launcher = None
        if self._gaming_type == "gsa":
            if game:
                launcher = self._launcher_by_game.get(_normalize_game_name(game))
            if not launcher and fallback_to_last:
                launcher = self._cached_launcher
        return _platform_display_name(self._gaming_type, launcher)

    def _gamertag_for(self, game=None):
        """Gamertag recorded on a session: the one in use while that game
        was played, else the sensor's current one."""
        if game:
            gamertag = self._gamertag_by_game.get(_normalize_game_name(game))
            if gamertag:
                return gamertag
        return self._cached_gamertag

    def _is_epic_session(self):
        """Whether this Agent sensor is tracking a game from the Epic launcher
        for a player with Epic achievement tracking set up."""
        if self._gaming_type != "gsa" or not self._epic_account_id:
            return False
        game = self._current_game
        launcher = (
            self._launcher_by_game.get(_normalize_game_name(game)) if game else None
        ) or self._cached_launcher
        return str(launcher or "").strip().lower() == GSA_LAUNCHER_EPIC

    def _is_gog_session(self):
        """Whether this Agent sensor is tracking a game from GOG for a player
        with GOG achievement tracking set up."""
        if self._gaming_type != "gsa" or not self._gog_username:
            return False
        game = self._current_game
        launcher = (
            self._launcher_by_game.get(_normalize_game_name(game)) if game else None
        ) or self._cached_launcher
        return str(launcher or "").strip().lower() == GSA_LAUNCHER_GOG

    def _is_ubisoft_session(self):
        """Whether this Agent sensor is tracking a game from Ubisoft Connect
        for a player with Ubisoft achievement tracking on."""
        if self._gaming_type != "gsa" or not self._ubisoft_tracking_enabled:
            return False
        game = self._current_game
        launcher = (
            self._launcher_by_game.get(_normalize_game_name(game)) if game else None
        ) or self._cached_launcher
        return str(launcher or "").strip().lower() == GSA_LAUNCHER_UBISOFT

    @callback
    def _async_set_ubisoft_topic(self, base):
        """Attach to (or switch) the Agent's Ubisoft feed when it advertises a
        topic. Subscribing is async, so it's scheduled, not awaited."""
        if not self._ubisoft_tracking_enabled or base == self._ubisoft_topic:
            return
        self._ubisoft_topic = base
        self._detach_ubisoft()
        if ubisoft_feed.valid_base(base):
            self.hass.async_create_task(self._async_attach_ubisoft(base))

    async def _async_attach_ubisoft(self, base):
        feed = await ubisoft_feed.async_ensure(self.hass, base)
        if feed is None or base != self._ubisoft_topic:
            return
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        self._detach_ubisoft()
        self._unsub_ubisoft = async_dispatcher_connect(
            self.hass, ubisoft_feed.signal_for(base), self._on_ubisoft_update
        )
        if feed.library is not None:
            self._on_ubisoft_update()

    @callback
    def _detach_ubisoft(self):
        if self._unsub_ubisoft is not None:
            self._unsub_ubisoft()
            self._unsub_ubisoft = None

    @callback
    def _async_ubisoft_removed(self):
        """Entity removal. Clearing the topic also stops an attach still
        awaiting async_ensure from connecting afterwards (its
        base != self._ubisoft_topic check), which would otherwise leave a
        dispatcher listener on a removed entity."""
        self._ubisoft_topic = None
        self._detach_ubisoft()

    def _apply_ubisoft_current(self, library):
        """Current-game counts and recent unlocks for the running Ubisoft
        game, matched by any of its store copies' IDs. Returns True if set."""
        if not self._is_ubisoft_session():
            return False
        game = ubisoft_feed.find_game(library, self._ubisoft_game_id)
        if game is None:
            return False
        self._cached_achievements_earned = game["achievements_earned"]
        self._cached_achievements_total = game["achievements_total"]
        self._cached_achievements_source = "ubisoft"
        self._cached_recent_unlocks = ubisoft_feed.recent_unlocks_for(game)
        return True

    @callback
    def _on_ubisoft_update(self):
        """New Ubisoft data from the Agent: feed every game's recent unlocks
        into the achievement history (which fires the unlock event for new
        ones -- older unlocks are recorded silently), and refresh the
        current game's counts."""
        feed = ubisoft_feed.get_feed(self.hass, self._ubisoft_topic)
        library = feed.library if feed else None
        if not library or self.hass is None:
            return
        for game in library["games"]:
            unlocks = ubisoft_feed.recent_unlocks_for(game)
            if unlocks:
                self._ingest_recent_unlocks(
                    unlocks,
                    game_name=_format_game_name_for_display(game["title"]),
                    platform_label="Ubisoft",
                )
        self._apply_ubisoft_current(library)
        self._write_common_attributes()
        self.async_write_ha_state()

    def _platform_key_for(self, game=None, fallback_to_last=True):
        """Platform key recorded on a session (see _effective_platform_key)."""
        if self._gaming_type != "gsa":
            return self._gaming_type
        launcher = (
            self._launcher_by_game.get(_normalize_game_name(game)) if game else None
        )
        if not launcher and fallback_to_last:
            launcher = self._cached_launcher
        return _effective_platform_key("gsa", launcher)

    def _apply_title_override(self, game_name):
        if not game_name:
            return game_name
        return utils.GAME_TITLE_OVERRIDES.get(
            _normalize_game_name(game_name), game_name
        )

    def _sanitize_game_title(self, title: str) -> str:
        """
        Strips trademark symbols and extra spaces from game titles.
        """
        if not title:
            return title
        # 1. Replace registered/trademark symbols with a space (reusing the
        # same precompiled pattern utils._format_game_name_for_display uses,
        # instead of a second, duplicate, non-precompiled one here)
        clean_title = utils._TRADEMARK_SYMBOLS_RE.sub(" ", str(title))
        # 2. Replace multiple spaces with a single space and strip trailing whitespace
        clean_title = re.sub(r"\s+", " ", clean_title).strip()
        return clean_title

    def _steam_source_attrs(self, attrs):
        """The Steam account sensor's attributes, with the deprecated game
        attributes rebuilt from steam_online's Now playing sensor once Home
        Assistant stops publishing them (removal allowed from 2027.2,
        home-assistant/core#183307).

        While the account sensor still carries a "game" attribute -- present
        on every version that has it, None when not playing -- it is returned
        untouched, so nothing changes until the attributes are actually gone.
        The rebuilt keys hold the same values steam_online itself used: the
        game name, the app ID, and its header/main image URLs.
        """
        if "game" in attrs or not self._steam_now_playing_entity_id:
            return attrs
        now_playing = self.hass.states.get(self._steam_now_playing_entity_id)
        if now_playing is None or str(now_playing.state).lower() in (
            "unknown",
            "unavailable",
            "none",
            "",
        ):
            return attrs
        app_id = now_playing.attributes.get("app_id")
        rebuilt = dict(attrs)
        rebuilt["game"] = now_playing.state
        rebuilt["game_id"] = app_id
        if app_id is not None:
            base = f"{HA_STEAM_STORE_ASSET_URL}{app_id}/"
            rebuilt["game_image_header"] = f"{base}{HA_STEAM_HEADER_IMAGE_FILE}"
            rebuilt["game_image_main"] = f"{base}{HA_STEAM_MAIN_IMAGE_FILE}"
        return rebuilt

    @callback
    def _async_steam_now_playing_changed(self, event):
        """Re-evaluate when steam_online's Now playing sensor changes -- but
        only once the account sensor no longer carries the deprecated "game"
        attribute. Until then the account sensor changes alongside it and
        already triggers the update, so this stays silent rather than
        doubling it. Afterwards a game starting or stopping may not change
        the account sensor at all, so this is what notices it."""
        source = self._current_source_state()
        if source is None or str(source.state).lower() in ("unavailable", "unknown"):
            return
        if "game" in source.attributes:
            return
        self.hass.async_create_task(self._trigger_source_update())

    def _get_platform_data(self, state, attrs):
        data = {
            "is_online": False,
            "current_game": None,
            "game_cover_url": None,
            "gamertag": None,
            "avatar_url": None,
            "offline_reason": "standard",
            "xbox_suppressed": False,
        }
        state_clean = str(state).lower().strip()
        if state_clean in ["none", ""]:
            return None
        normalized_state = state_clean.lower()

        if self._gaming_type == "custom":
            if normalized_state in [
                "0",
                "off",
                "offline",
                "false",
                "unavailable",
                "unknown",
                "0.0",
                "none",
                "",
            ]:
                data["is_online"] = False
            else:
                data["is_online"] = True
                if normalized_state in ["1", "on", "playing", "true", "1.0"]:
                    data["current_game"] = "Unknown Custom Game"
                else:
                    data["current_game"] = state

        data["avatar_url"] = attrs.get("entity_picture")
        if self._gaming_type in ("gsa", "custom"):
            data["avatar_url"] = None

        is_globally_excluded = False
        norm_state = _normalize_game_name(state)
        if norm_state in self._global_exclusions_lower:
            is_globally_excluded = True
        is_user_excluded = norm_state in self._exclude_games
        is_basic_offline = state_clean in [
            "offline",
            "off",
            "disconnected",
            "0",
            "unavailable",
            "unknown",
            "0.0",
        ]

        if self._gaming_type == "steam":
            # The persona name is already the tracked entity's own
            # friendly_name -- steam_online sets it from the same account
            # data it uses to compute presence, so no extra lookup is
            # needed here.
            data["gamertag"] = attrs.get("friendly_name")
            _LOGGER.debug(
                "Gaming Status: %s -- Steam gamertag from %s.friendly_name: %r",
                self.entity_id,
                self._source_entity_id,
                data["gamertag"],
            )
            if is_basic_offline:
                data["is_online"] = False
            elif normalized_state == "snooze":
                data["is_online"] = False
                data["offline_reason"] = "snooze"
            else:
                # Identical to attrs on HA versions that still publish the
                # deprecated game attributes; afterwards, the same keys
                # rebuilt from the Now playing sensor.
                steam_attrs = self._steam_source_attrs(attrs)
                steam_game = steam_attrs.get("game")
                if steam_game:
                    if self._is_game_active_elsewhere(steam_game):
                        data["is_online"] = False
                    else:
                        data["current_game"] = steam_game
                        data["is_online"] = True
                elif normalized_state == "away":
                    data["is_online"] = False
                    data["offline_reason"] = "away"
                elif is_globally_excluded or is_user_excluded:
                    data["is_online"] = False
                elif state.lower() == "playing":
                    data["is_online"] = True
                else:
                    data["is_online"] = False

                app_id = str(
                    steam_attrs.get("app_id") or steam_attrs.get("game_id") or ""
                )
                if app_id.isdigit():
                    data["steam_appid"] = int(app_id)

                cover = (
                    steam_attrs.get("game_image_main")
                    or steam_attrs.get("game_image_header")
                    or steam_attrs.get("header_image")
                )
                if cover:
                    data["game_cover_url"] = cover
                elif app_id.isdigit():
                    data["game_cover_url"] = (
                        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/library_hero.jpg"
                    )

        elif self._gaming_type == "xbox":
            if is_globally_excluded or is_user_excluded:
                data["is_online"] = False
            elif state_clean.startswith("last seen"):
                data["is_online"] = False
                if ": " in state:
                    parts = state.split(": ", 1)
                    if len(parts) > 1:
                        g_name = parts[1]
                        if "(" in g_name and g_name.endswith(")"):
                            g_name = g_name.rsplit(" (", 1)[0]
                        data["xbox_last_seen_game"] = self._apply_title_override(g_name)
            else:
                found_sibling = False
                sibling_id = self._xbox_now_playing_entity_id or (
                    self._source_entity_id.replace("_status", "_now_playing")
                    if "_status" in self._source_entity_id
                    else None
                )

                potential_game = state

                # Check the sibling FIRST. A valid game overrides an offline base state.
                if sibling_id:
                    sibling_state = self.hass.states.get(sibling_id)
                    if sibling_state and sibling_state.state.lower() not in [
                        "unknown",
                        "unavailable",
                        "none",
                        "",
                        "offline",
                    ]:
                        potential_game = sibling_state.state
                        if device := sibling_state.attributes.get("platform"):
                            self._xbox_device = [potential_game, device]
                        if sibling_state.attributes.get("entity_picture"):
                            data["game_cover_url"] = sibling_state.attributes.get(
                                "entity_picture"
                            )
                        found_sibling = True

                        # Native rating + gamerscore stay a zero-cost read off
                        # the official Xbox integration's own now_playing
                        # sensor attributes -- no API call needed, and
                        # gamerscore is already an accurate aggregate there.
                        # Achievement detail (individual unlocks) comes from
                        # the real Xbox Live API instead (see the OAuth-reuse
                        # fetch in _unified_update), since this sensor's
                        # "achievements" attribute is only ever an aggregate
                        # "31 / 50" string with no per-achievement detail.
                        # Gated separately: min_age feeds ratings, gamerscore
                        # feeds achievement tracking -- independent toggles.
                        if utils.ENABLE_NATIVE_RATINGS:
                            data["xbox_min_age_attr"] = sibling_state.attributes.get(
                                "min_age"
                            )
                        if self._achievement_tracking_enabled:
                            data["xbox_gamerscore_attr"] = sibling_state.attributes.get(
                                "gamerscore"
                            )

                if attrs.get("game_queue_games") and not found_sibling:
                    potential_game = attrs.get("game_queue_games")[0]

                potential_game = get_base_game_name(potential_game)

                # If they are just online/home, AND we found no game in the sibling/queue, they are offline
                if not found_sibling and (
                    is_basic_offline or state_clean in ["online", "home"]
                ):
                    data["is_online"] = False
                elif self._is_ghost_session(potential_game):
                    data["is_online"] = False
                    data["xbox_suppressed"] = True
                elif self._is_game_active_elsewhere(potential_game):
                    data["is_online"] = False
                else:
                    data["is_online"] = True
                    data["current_game"] = potential_game

            xbox_slug = _get_gamertag_from_entity(self._source_entity_id, "xbox")
            # The real display name lives on a sibling entity sharing the
            # same slug (e.g. the tracked "..._status" sensor's slug
            # "player1" pairs with binary_sensor.player1's own "display_name"
            # attribute) -- not something this integration fetches itself.
            # Falls back to the bare slug if that sibling or attribute is
            # ever missing/renamed, so this degrades instead of going blank.
            xbox_sibling = self.hass.states.get(f"binary_sensor.{xbox_slug}")
            data["gamertag"] = (
                xbox_sibling.attributes.get("display_name") if xbox_sibling else None
            ) or xbox_slug

            # 1. Use Dynamic Registry Avatar
            if self._avatar_entity_id:
                xbox_img = self.hass.states.get(self._avatar_entity_id)
                if xbox_img and xbox_img.attributes.get("entity_picture"):
                    data["avatar_url"] = xbox_img.attributes.get("entity_picture")
            # 2. Fallback to String Guessing
            elif xbox_slug:
                xbox_img = self.hass.states.get(f"image.{xbox_slug}_gamerpic")
                if xbox_img and xbox_img.attributes.get("entity_picture"):
                    data["avatar_url"] = xbox_img.attributes.get("entity_picture")

        elif self._gaming_type == "playstation":
            # Locale-aware slug derivation (translation_key, not a
            # hardcoded suffix) -- shared by the avatar-fallback lookup
            # below and the online-ID sibling lookup, since both need the
            # same slug and previously duplicated this derivation.
            psn_slug = None
            try:
                reg_entry = er.async_get(self.hass).async_get(self._source_entity_id)
                tk = getattr(reg_entry, "translation_key", None) if reg_entry else None
                object_id = self._source_entity_id.split(".")[1]
                suffix = f"_{tk}" if tk else "_now_playing"
                if object_id.endswith(suffix):
                    psn_slug = object_id[: -len(suffix)]
                elif object_id.endswith("_now_playing"):
                    psn_slug = object_id[: -len("_now_playing")]
            except Exception:
                pass

            # The real online ID lives on a sibling "..._online_id" sensor
            # sharing the same slug -- its state (not an attribute) IS the
            # online ID.
            if psn_slug:
                online_id_state = self.hass.states.get(f"sensor.{psn_slug}_online_id")
                if online_id_state and online_id_state.state not in (
                    "unknown",
                    "unavailable",
                ):
                    data["gamertag"] = online_id_state.state

            # 1. Use Dynamic Registry Avatar
            if self._avatar_entity_id:
                image_state = self.hass.states.get(self._avatar_entity_id)
                if image_state and image_state.attributes.get("entity_picture"):
                    data["avatar_url"] = image_state.attributes.get("entity_picture")
            # 2. Fallback to String Guessing
            elif psn_slug:
                image_state = self.hass.states.get(f"image.{psn_slug}_avatar")
                if image_state and image_state.attributes.get("entity_picture"):
                    data["avatar_url"] = image_state.attributes.get("entity_picture")

            # State IS the game title by default; unknown/unavailable means not
            # gaming -- unless a PS3 media_player sibling is configured and is
            # itself reporting "playing", in which case IT takes priority (PS3
            # predates the modern PSN status API, so it has no now_playing
            # sensor of its own -- it feeds into this same sensor instead).
            potential_game = state
            found_ps3 = False
            ps3_state = None
            if self._ps3_entity_id:
                ps3_state = self.hass.states.get(self._ps3_entity_id)
                if ps3_state and ps3_state.state.lower() == "playing":
                    ps3_title = ps3_state.attributes.get("media_title")
                    if ps3_title:
                        potential_game = ps3_title
                        found_ps3 = True

            # Recompute exclusion against whichever source actually applies --
            # is_globally_excluded/is_user_excluded above were derived from the
            # primary source's raw state, which is irrelevant once the PS3
            # sibling is the one actually supplying the game title.
            if _normalize_game_name(potential_game) in (
                self._global_exclusions_lower | self._exclude_games
            ):
                data["is_online"] = False
            elif found_ps3 or state_clean not in [
                "unknown",
                "unavailable",
                "unknown game",
                "none",
                "",
                "offline",
            ]:
                if self._is_game_active_elsewhere(potential_game):
                    data["is_online"] = False
                else:
                    data["is_online"] = True
                    data["current_game"] = potential_game
                    if found_ps3:
                        if ps3_state.attributes.get("entity_picture"):
                            data["game_cover_url"] = ps3_state.attributes.get(
                                "entity_picture"
                            )
                    elif attrs.get("entity_picture"):
                        data["game_cover_url"] = attrs.get("entity_picture")

        elif self._gaming_type == "nintendo":
            # The Gaming Status Nintendo app publishes one sensor per tracked
            # friend: the state is the game title while in a game, "Online"
            # while a console is on but no game is open, and "Offline"
            # otherwise. "presence_state" carries Nintendo's own value:
            # ONLINE and PLAYING (online play) both mean in a game, INACTIVE
            # means a linked console is on with no game open.
            data["gamertag"] = attrs.get("nickname") or None
            data["avatar_url"] = attrs.get("avatar_url") or attrs.get("entity_picture")
            presence = str(attrs.get("presence_state") or "").strip().upper()
            nintendo_game = attrs.get("game_name") or state
            if presence:
                in_game = presence in ("ONLINE", "PLAYING")
            else:
                # A hand-made source (e.g. a template sensor) without the
                # attribute: the state alone decides.
                in_game = state_clean not in ("online", "home", "inactive")
            if (
                not in_game
                or is_basic_offline
                or is_globally_excluded
                or is_user_excluded
                or str(nintendo_game).lower().strip()
                in ("offline", "online", "none", "unavailable", "unknown", "")
                or self._is_game_active_elsewhere(nintendo_game)
            ):
                data["is_online"] = False
            else:
                data["is_online"] = True
                data["current_game"] = nintendo_game
                # Nintendo's square game icon: used as the cover only when
                # SteamGridDB has no artwork for the title.
                data["game_cover_url"] = attrs.get("image_url") or None
                # "Nintendo Switch" or "Nintendo Switch 2"; Nintendo only
                # reports it in newer responses, so it may be missing.
                data["console"] = attrs.get("platform") or None

        elif self._gaming_type == "playnite":
            # Apply the persistent Playnite logo as a base default if no custom image exists
            if not data.get("avatar_url"):
                data["avatar_url"] = "https://playnite.link/applogo.png"

            if is_globally_excluded or is_user_excluded or is_basic_offline:
                data["is_online"] = False
            else:
                # Adapter handles both direct MQTT JSON and custom HA Template states
                if state_clean == "on":
                    playnite_game = (
                        attrs.get("Name")
                        or attrs.get("name")
                        or "Unknown Playnite Game"
                    )
                else:
                    playnite_game = state
                if self._is_game_active_elsewhere(playnite_game):
                    data["is_online"] = False
                else:
                    data["is_online"] = True
                    data["current_game"] = playnite_game

        elif self._gaming_type == "gsa":
            # Gaming Status Agent publishes the game title as the state and
            # repeats it in "Game Title", alongside "Profile Name" (the
            # launcher account name, or the Windows user) and "Launcher".
            launcher = str(attrs.get("Launcher") or "").strip()
            # The idle/offline payload (Launcher "None") always carries the
            # Agent's device name as its Profile Name, not a gamertag, so
            # it's ignored once a real one is known -- otherwise the
            # gamertag of the game just played flips to the PC's name the
            # moment it closes. A sensor that has never seen a game still
            # takes it, so the gamertag is never blank.
            if (launcher and launcher.lower() != "none") or not self._cached_gamertag:
                # For Epic/GOG/Ubisoft the library scan's account name wins:
                # the Agent's Profile Name is the PC's device name whenever
                # its Gamertags field for that launcher is blank.
                data["gamertag"] = (
                    library_gamertag(self.hass, self._owner_name, launcher.lower())
                    or attrs.get("Profile Name")
                    or None
                )
            # Sent in every payload, offline too, so the Ubisoft library
            # stays reachable while the PC is off.
            data["ubisoft_topic"] = _agent_attr(attrs, GSA_ATTR_UBISOFT_TOPIC)
            gsa_game = attrs.get("Game Title") or state
            norm_gsa_game = _normalize_game_name(gsa_game)
            if (
                is_globally_excluded
                or is_user_excluded
                or is_basic_offline
                or norm_gsa_game in self._global_exclusions_lower
                or norm_gsa_game in self._exclude_games
                or str(gsa_game).lower().strip()
                in ("offline", "none", "unavailable", "unknown", "")
                or self._is_game_active_elsewhere(
                    gsa_game, defer_to=_gsa_native_platform(launcher)
                )
            ):
                data["is_online"] = False
            else:
                data["is_online"] = True
                data["current_game"] = gsa_game
                if launcher and launcher.lower() != "none":
                    data["launcher"] = launcher
                    data["console"] = _agent_attr(attrs, GSA_ATTR_CONSOLE)
                data["epic_sandbox_id"] = _agent_attr(attrs, GSA_ATTR_EPIC_SANDBOX_ID)
                data["gog_game_id"] = _agent_attr(attrs, GSA_ATTR_GOG_GAME_ID)
                data["ubisoft_game_id"] = _agent_attr(attrs, GSA_ATTR_UBISOFT_GAME_ID)

        elif self._gaming_type == "discord":
            # Allow Discord to track games if an application_id is present
            app_id = str(attrs.get("application_id", ""))

            # If we have an app_id, we treat the state as the game name
            if app_id and state_clean not in ["offline", "online", "idle"]:
                # Suppress Discord if a console is currently active — Discord surfaces stale
                # console-game data (e.g. the last PS5 game) via its platform integrations,
                # and that data is unreliable when a console session is live.
                # Fetched once here (not broken out of early) and reused
                # below for has_native_xbox_sibling and passed into
                # _is_game_active_elsewhere -- avoids re-fetching these same
                # two sibling states two more times later in this method.
                #
                # An Xbox sensor whose game is on this player's PC isn't a
                # console, and Discord sees that game running itself: with
                # the PC-over-Xbox option on, it's left out of the check.
                is_xbox_connection_relay = app_id == DISCORD_XBOX_CONNECTION_APP_ID
                consoles = ["playstation", "xbox"]
                if not is_xbox_connection_relay and not self._yields_to("xbox", state):
                    consoles.remove("xbox")
                active_consoles = set()
                console_states = {}
                for _cp in ["playstation", "xbox"]:
                    _cid = self._sibling_entity_id(_cp)
                    _cs = self.hass.states.get(_cid)
                    console_states[_cid] = _cs
                    if (
                        _cp in consoles
                        and _cs
                        and str(_cs.state).lower()
                        not in [
                            "offline",
                            "unavailable",
                            "unknown",
                            "source missing",
                            "none",
                            "",
                        ]
                    ):
                        active_consoles.add(_cp)

                # Layer 1 (definitive, no timing involved): Discord's Xbox
                # account-connection integration always reports this exact,
                # fixed application_id -- confirmed via Discord's own API
                # docs -- regardless of which game is actually being played.
                # If this player also has a real Xbox sensor configured,
                # that sensor is strictly more authoritative and timely, so
                # this Discord data is pure redundant (and laggy) noise --
                # suppress it outright. If no Xbox sensor is configured for
                # this player at all, Discord's relay is the only signal
                # available, so still let it through.
                has_native_xbox_sibling = (
                    console_states.get(self._sibling_entity_id("xbox")) is not None
                )

                if is_xbox_connection_relay and has_native_xbox_sibling:
                    suppress_for_console = True
                else:
                    # Layer 2 (general safety net -- covers anything Layer 1
                    # doesn't, e.g. PlayStation's own connection relay, which
                    # has no equivalent documented fixed application_id).
                    # Discord's gateway has its own independent latency,
                    # decoupled from the console's real state -- a bare "is
                    # the console active RIGHT NOW" check isn't enough,
                    # since a stale "still playing X" event can arrive from
                    # Discord just after the console sensor itself flips to
                    # offline, registering as a brand-new session for a game
                    # that already ended. Instead of guessing a fixed
                    # cooldown duration, only trust Discord's reported game
                    # once it has delivered a genuinely NEW event (tracked
                    # in _async_discord_update, not here) AFTER the console
                    # was last confirmed active -- correct regardless of how
                    # long Discord's real-world relay lag turns out to be.
                    now_dt = dt_util.now()
                    for _cp in active_consoles:
                        self._console_last_active_at[_cp] = now_dt
                    suppress_for_console = (
                        bool(active_consoles)
                        or self._discord_last_event_at is None
                        or any(
                            self._discord_last_event_at
                            <= self._console_last_active_at[_cp]
                            for _cp in consoles
                            if _cp in self._console_last_active_at
                        )
                    )

                if (
                    self._is_game_active_elsewhere(
                        state, prefetched_states=console_states
                    )
                    or suppress_for_console
                ):
                    data["is_online"] = False
                else:
                    data["is_online"] = True
                    data["current_game"] = state
            elif is_globally_excluded or is_user_excluded:
                data["is_online"] = False
            else:
                data["is_online"] = False

            discord_data = attrs.get("discord_data", {})
            discord_user = discord_data.get("discord_user", {})
            avatar_hash = discord_user.get("avatar")
            user_id = discord_user.get("id")
            if avatar_hash and user_id:
                data["avatar_url"] = (
                    f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.png"
                )
            data["gamertag"] = discord_data.get("display_name")

        if data.get("is_online") and data.get("current_game"):
            # STEP 1 & 2: Get base name, apply manual overrides. Also compute
            # the fully-cleaned name (overrides + title cleanups) separately
            # -- _unified_update tracks/displays that fully-cleaned form, so
            # a cleanup rule that PRODUCES an excluded name from something
            # longer (e.g. cleaning down to "Minecraft") needs the cleaned
            # form checked against exclusions.
            base_name = get_base_game_name(data["current_game"])
            overridden_only = self._apply_title_override(base_name)
            fully_cleaned = _format_game_name_for_display(base_name)

            # STEP 3: Check exclusions against BOTH forms, not just one --
            # some exclusion entries name the pre-cleanup form directly (e.g.
            # excluding "Minecraft Launcher" verbatim, where a separate
            # cleanup rule strips "Launcher" from titles generally and would
            # otherwise erase the very substring that entry is matching on).
            # Checking only the cleaned form would silently un-exclude it;
            # checking only the raw form would miss the opposite case above.
            excluded = _normalize_game_name(overridden_only) in (
                self._global_exclusions_lower | self._exclude_games
            ) or _normalize_game_name(fully_cleaned) in (
                self._global_exclusions_lower | self._exclude_games
            )
            if excluded:
                data["is_online"], data["current_game"] = False, None
            else:
                # STEP 4: Sanitize the final string to unify punctuation across platforms
                data["current_game"] = self._sanitize_game_title(fully_cleaned)

        return data

    def _cancel_pending_recheck(self):
        if self._pending_unsub is not None:
            self._pending_unsub()
            self._pending_unsub = None

    def _clear_pending_session_start(self):
        self._pending_game = None
        self._pending_first_seen = None
        self._cancel_pending_recheck()

    @callback
    def _async_pending_recheck(self, _now):
        # Re-READ the source rather than waiting for it to tell us again:
        # plenty of sources (MQTT, a webhook-driven custom sensor) report a
        # game exactly once and then go quiet, so requiring a second inbound
        # event would mean their sessions never start at all.
        self._pending_unsub = None
        self.hass.async_create_task(self._trigger_source_update())

    def _session_start_window(self):
        """Seconds a new game must hold before its session starts (0 = off).
        Xbox sensors use the Xbox-only setting when it is set, so Xbox's
        phantom presence blips can be filtered without delaying every other
        platform; otherwise they follow the global one."""
        if self._gaming_type == "xbox":
            xbox_window = (
                self._active_settings.get("XBOX_SESSION_START_CONFIRM_SECONDS", 0) or 0
            )
            if xbox_window > 0:
                return xbox_window
        return self._active_settings.get("SESSION_START_CONFIRM_SECONDS", 0) or 0

    def _session_start_pending(self, game_name_display, now_dt):
        """True while a newly detected game still has to hold long enough to
        be believed. Filters brief flickers from unreliable sources, which
        would otherwise each create a phantom session, a notification, and
        (once the offline grace period holds them) recorded play time.

        Discord is exempt by necessity, not preference: it's driven by bus
        events rather than a state entity, and _trigger_source_update
        deliberately early-returns for it -- so a pending Discord game would
        have nothing to re-read and would never confirm.
        """
        window = self._session_start_window()
        if window <= 0 or self._gaming_type == "discord":
            return False

        normalized = _normalize_game_name(game_name_display)
        if self._pending_game is None or (
            _normalize_game_name(self._pending_game) != normalized
        ):
            # First sighting, or the source changed its mind mid-window --
            # either way the clock starts now.
            self._pending_game = game_name_display
            self._pending_first_seen = now_dt
            self._cancel_pending_recheck()
            # +1s so the re-read lands just AFTER the window has elapsed,
            # rather than racing the >= comparison below.
            self._pending_unsub = async_call_later(
                self.hass, window + 1, self._async_pending_recheck
            )
            return True

        # Still pending until it has held for the full window.
        return _elapsed_seconds(self._pending_first_seen, now_dt) < window

    def _sibling_entity_id(self, platform):
        """This player's sensor id for another platform. Swaps only the
        trailing platform suffix -- a whole-string replace also rewrote a
        player name containing the platform's word (player "Steam Sam"'s
        Xbox sibling came out as sensor.gaming_status_xbox_sam_xbox)."""
        base = self._desired_entity_id.removesuffix(f"_{self._gaming_type}")
        return f"{base}_{platform}"

    def _archive_sessions(self, entries):
        """Copies finished sessions to the long-term play history."""
        archive = get_archive(getattr(self, "hass", None))
        if archive is not None:
            archive.record_sessions(
                safe_owner_slug(self._owner_name), self._gaming_type, entries
            )

    def _archive_achievements(self, entries):
        archive = get_archive(getattr(self, "hass", None))
        if archive is not None:
            archive.record_achievements(
                safe_owner_slug(self._owner_name), self._gaming_type, entries
            )

    def _archive_unlocks(self, unlocks, game_name, console=None, platform_label=None):
        """Copies every unlock a platform lists for a game to the long-term
        play history."""
        archive = get_archive(getattr(self, "hass", None))
        if archive is None or not unlocks or not game_name:
            return
        # See _ingest_recent_unlocks.
        override = utils.achievement_store_override(self._owner_name, game_name)
        archive.record_unlocks(
            safe_owner_slug(self._owner_name),
            self._gaming_type,
            unlocks,
            game=game_name,
            console=console,
            label=ACHIEVEMENT_STORE_LABELS[override]
            if override
            else platform_label or self._platform_label(game_name),
            relabel=bool(override),
        )

    def _archive_drop_session(self, entry):
        archive = get_archive(getattr(self, "hass", None))
        if archive is not None:
            archive.drop_session(
                safe_owner_slug(self._owner_name), self._gaming_type, entry
            )

    def _drop_resumed_segment_row(self, game, stopped_at):
        """When a session resumes (same game back within 5 minutes), the
        merged session's row will cover the first segment's time again --
        so drop the row (and the session count) that segment got when it
        ended, rather than list the same minutes twice. Only an exact match
        is dropped: same game, same end time, same duration."""
        stop_dt = _safe_parse_datetime(stopped_at)
        if stop_dt is None:
            return
        norm = _normalize_game_name(game)
        for i, row in enumerate(self._recent_sessions):
            if not isinstance(row, dict):
                continue
            end_dt = _safe_parse_datetime(row.get("end_time"))
            if (
                end_dt is not None
                and abs((end_dt - stop_dt).total_seconds()) < 1
                and row.get("duration_seconds") == self._last_session_play_time
                and _normalize_game_name(row.get("game")) == norm
            ):
                del self._recent_sessions[i]
                self._archive_drop_session(row)
                if getattr(self, "_all_time_session_count", 0) > 0:
                    self._all_time_session_count -= 1
                self._store.async_delay_save(self._get_store_data, 5.0)
                return

    @callback
    def _note_xbox_play_proof(self, status=None):
        """Remember the first sign that the current Xbox session is real.

        Has to be caught as it goes by. Xbox can say "Last seen 1m ago" for
        half a minute and then go back to "Last seen 4h ago" for good, and
        HA's Last online sensor starts over whenever Xbox sends no time. What
        either one says by the end of a session proves nothing about it.
        """
        if (
            self._gaming_type != "xbox"
            or self._xbox_play_proof
            or not self._current_game
            or not self._play_start_time
        ):
            return
        start_dt = _safe_parse_datetime(self._play_start_time)
        if start_dt is None or start_dt.tzinfo is None:
            return
        proof = self._find_xbox_play_proof(start_dt, status)
        if proof:
            self._xbox_play_proof = proof
            self._store.async_delay_save(self._get_store_data, 5.0)

    def _find_xbox_play_proof(self, start_dt, status=None):
        if status is None:
            source = self.hass.states.get(self._source_entity_id)
            status = source.state if source else None
        if xbox_evidence.seen_since(status, start_dt, dt_util.now()):
            return f"Xbox status was {status!r}"
        last_dt = self._xbox_last_online()
        if (
            last_dt is not None
            and last_dt.timestamp() >= start_dt.timestamp() - XBOX_GHOST_SLACK_SECONDS
        ):
            return f"Xbox's Last online time was {last_dt.isoformat()}"
        for platform, name in (("discord", "Discord"), ("gsa", "Gaming Status Agent")):
            sibling = self._sibling_sensor(platform)
            if sibling is not None and self._is_same_game(
                sibling._reported_pc_game(), self._current_game
            ):
                return f"{name} reported the same game"
        return None

    def _xbox_last_online(self):
        """HA Xbox's Last online time, or None if there's no usable one."""
        if not self._xbox_last_online_entity_id:
            return None
        last_online = self.hass.states.get(self._xbox_last_online_entity_id)
        if last_online is None:
            return None
        last_dt = _safe_parse_datetime(last_online.state)
        return last_dt if last_dt is not None and last_dt.tzinfo is not None else None

    def _is_xbox_ghost_session(self, start_dt):
        """True when an ending Xbox session never really happened (opt-in,
        XBOX_GHOST_SESSION_CHECK). Xbox Live sometimes sends a game in short
        blips while the player is offline; the offline grace period joins
        them into a session.

        Discarding takes both: nothing during the session showed that it was
        real (_note_xbox_play_proof), and Xbox's "Last online" time is from
        before it started. Only judged while Xbox shows "Last seen ...":
        while it shows Online, "Last online" is stale. Any missing or
        unreadable value means no judgement (keep the session).
        """
        if self._gaming_type != "xbox" or not self._active_settings.get(
            "XBOX_GHOST_SESSION_CHECK"
        ):
            return False
        if getattr(self, "hass", None) is None or start_dt.tzinfo is None:
            return False
        self._note_xbox_play_proof()
        if self._xbox_play_proof:
            return False
        status = self.hass.states.get(self._source_entity_id)
        if status is None or not (
            str(status.state).lower().strip().startswith("last seen")
        ):
            return False
        last_dt = self._xbox_last_online()
        if last_dt is None:
            return False
        return last_dt.timestamp() < start_dt.timestamp() - XBOX_GHOST_SLACK_SECONDS

    def _log_xbox_evidence(self, moment, game, details):
        """Test log for Xbox's own play records; see xbox_evidence."""
        if self._gaming_type != "xbox" or not xbox_evidence.log_enabled():
            return
        if getattr(self, "hass", None) is None:
            return

        @callback
        def _sample(label, _now=None):
            self.hass.async_create_background_task(
                xbox_evidence.async_log_sample(
                    self.hass,
                    self._source_entity_id,
                    self.entity_id,
                    game,
                    label,
                    details,
                ),
                f"{DOMAIN}_xbox_evidence_{self.entity_id}",
            )

        _sample(moment)
        if moment != "end":
            return
        for minutes in xbox_evidence.FOLLOW_UP_MINUTES:
            self.async_on_remove(
                async_call_later(
                    self.hass,
                    minutes * 60,
                    partial(_sample, f"{minutes} min after the end"),
                )
            )

    def _handle_game_transition(self, new_game_name, explicit_end_time=None):
        now = dt_util.now()
        actual_end_time = explicit_end_time or now
        discarded_session = False
        if self._play_start_time:
            start_dt = _safe_parse_datetime(self._play_start_time)
            if start_dt:
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=actual_end_time.tzinfo)
                else:
                    start_dt = start_dt.astimezone(actual_end_time.tzinfo)
                session_seconds = _elapsed_seconds(start_dt, actual_end_time)
                session_ticks = self._session_ticks_persistent.get(
                    self._current_game, 0
                )
                # Wall-clock time this segment spent blocked by "Active Elsewhere"
                # doesn't belong to this sensor's own totals at all -- exclude it
                # up front so it's neither discarded-vs-kept based on raw wall-clock
                # nor topped back up by the tick-reconciliation gap below (which
                # would otherwise silently re-credit exactly the time blocking was
                # meant to exclude).
                blocked_seconds = self._active_elsewhere_blocked_seconds.pop(
                    self._current_game, 0
                )
                ticks_by_day = self._session_ticks_by_day.pop(self._current_game, {})
                blocked_by_day = self._active_elsewhere_blocked_by_day.pop(
                    self._current_game, {}
                )
                effective_seconds = max(0, session_seconds - blocked_seconds)
                is_ghost_session = not new_game_name and (
                    self._is_xbox_ghost_session(start_dt)
                )
                if (
                    effective_seconds <= self._active_settings["MIN_SESSION_DURATION"]
                    or is_ghost_session
                ):
                    if is_ghost_session:
                        # A warning, so it's in the log without turning
                        # anything on: this throws away play time.
                        _LOGGER.warning(
                            "Gaming Status: %s discarded an Xbox session of %r "
                            "(%s to %s, %d min) as a phantom: Xbox's Last online "
                            "time (%s) is from before it started, and neither "
                            "Xbox, Discord, nor Gaming Status Agent showed the "
                            "player in it. If it was real, add it back with the "
                            "gaming_status.add_session action",
                            self.entity_id,
                            self._current_game,
                            start_dt.isoformat(timespec="seconds"),
                            actual_end_time.isoformat(timespec="seconds"),
                            session_seconds // 60,
                            self._xbox_last_online(),
                        )
                    discarded_session = True
                    # Remove only what was actually accumulated via ticks for this segment.
                    self._daily_play_time = max(
                        0, int((self._daily_play_time or 0) - session_ticks)
                    )
                    self._weekly_play_time = max(
                        0, int((self._weekly_play_time or 0) - session_ticks)
                    )
                    self._unbump_playtime(self._current_game, session_ticks)
                    if (
                        getattr(self, "_backup_last_session_time", None) is not None
                        and self._backup_last_session_time > 0
                    ):
                        self._last_session_play_time = self._backup_last_session_time
                    if getattr(self, "_backup_last_online_timestamp", None) is not None:
                        self._last_online_valid_timestamp = (
                            self._backup_last_online_timestamp
                        )
                    if getattr(self, "_backup_last_played_game", None) is not None:
                        self._last_played_game = self._backup_last_played_game
                elif effective_seconds > 0:
                    self._last_session_play_time = int(effective_seconds)
                    # Reconcile wall-clock vs accumulated ticks. Any gap (HA restarts,
                    # event loop delays) is added to the breakdown so the chart matches
                    # the session time shown on the card.
                    gap = int(effective_seconds) - session_ticks
                    if gap != 0:
                        _LOGGER.debug(
                            "Gaming Status: %s session-close reconciliation for %r -- session_ticks=%s, blocked_seconds=%s, effective_seconds=%s, gap=%s",
                            self.entity_id,
                            self._current_game,
                            session_ticks,
                            blocked_seconds,
                            effective_seconds,
                            gap,
                        )
                    if gap != 0:
                        # Resolve the gap per local calendar day rather than
                        # dumping it all into whichever day the session
                        # happened to end on. Each day's own shortfall is its
                        # wall clock minus what it was blocked for minus what
                        # it actually ticked -- so a session running
                        # 21:45 -> 02:46 whose ticks were lost before midnight
                        # (an HA restart, a long stall) repays yesterday, not
                        # today. A negative gap (ticks over-counted) corrects
                        # back down the same way.
                        shares = self._session_close_gap_shares(
                            start_dt, actual_end_time, gap, ticks_by_day, blocked_by_day
                        )
                        self._credit_seconds_by_day(self._current_game, shares)

                    # Log this completed session for the "recent_sessions" history.
                    # Gated only on effective_seconds > 0 (guaranteed by the
                    # enclosing branch, and already above MIN_SESSION_DURATION) --
                    # NOT on session_ticks, which can legitimately stay at 0 even
                    # for a genuinely-credited segment whenever ticks fall behind
                    # wall-clock time (blocking, connectivity blips, timing delays)
                    # and get reconciled via the gap top-up above. Gating on ticks
                    # used to assume "ticks==0 always means a fully-blocked
                    # duplicate," but that's not true once a partial/near-total gap
                    # gets topped up -- it just silently dropped the session row
                    # while still crediting the aggregate totals.
                    # Note: a brief network blip after 5+ minutes of play can end a
                    # session here and have it "resurrect" below; this row (and
                    # count) is then dropped in favor of the merged session's
                    # (see _drop_resumed_segment_row).
                    if self._current_game:
                        self._all_time_session_count = (
                            getattr(self, "_all_time_session_count", 0) + 1
                        )
                        local_start = dt_util.as_local(start_dt)
                        local_end = dt_util.as_local(actual_end_time)
                        self._recent_sessions.insert(
                            0,
                            {
                                "game": self._current_game,
                                "platform": self._platform_label(self._current_game),
                                # Raw platform key, since "platform" is a
                                # display label (a Gaming Status Agent
                                # session is labelled with its launcher).
                                "platform_key": self._platform_key_for(
                                    self._current_game
                                ),
                                "gamertag": self._gamertag_for(self._current_game),
                                "duration_seconds": self._last_session_play_time,
                                "date": local_start.strftime("%Y-%m-%d"),
                                "start_time": local_start.isoformat(),
                                "end_time": local_end.isoformat(),
                                "hero_art_url": self._cached_game_hero,
                                # Kept so deleting a newer session can fall
                                # back to this one's art (see
                                # _fall_back_to_session).
                                "cover_art_url": self._cached_game_cover,
                                "game_dominant_color": self._cached_game_color,
                            },
                        )
                        self._archive_sessions(self._recent_sessions[:1])
                        if len(self._recent_sessions) > MAX_RECENT_SESSIONS:
                            del self._recent_sessions[MAX_RECENT_SESSIONS:]
                        self._store.async_delay_save(self._get_store_data, 5.0)
                self._log_xbox_evidence(
                    "end",
                    self._current_game,
                    f"{start_dt.isoformat(timespec='seconds')} to "
                    f"{actual_end_time.isoformat(timespec='seconds')}, "
                    f"{'discarded' if discarded_session else 'kept'}, "
                    f"device: {(self._xbox_device or [None, None])[1]}, "
                    f"proof: {self._xbox_play_proof or 'none'}",
                )
        self._xbox_play_proof = None
        if not new_game_name:
            if not discarded_session:
                self._last_game_stopped_timestamp = actual_end_time.isoformat()
            elif getattr(self, "_backup_last_game_stopped_timestamp", None) is not None:
                self._last_game_stopped_timestamp = (
                    self._backup_last_game_stopped_timestamp
                )
            self._current_game = None
            self._play_start_time = None
            self._session_ticks_persistent = {}
            self._active_elsewhere_blocked_seconds = {}
            self._session_ticks_by_day = {}
            self._active_elsewhere_blocked_by_day = {}
        else:
            # Snapshot what a discarded (too-short) session must restore,
            # BEFORE anything below overwrites it. Taken after the seed just
            # below, the timestamp backup was this new session's own start,
            # so discarding the session "restored" a fresh stamp -- which
            # made the platform look most recently played on the Master
            # sensor (e.g. a lingering Xbox presence outranking the Epic
            # session that had really just ended).
            self._backup_last_session_time = self._last_session_play_time
            self._backup_last_online_timestamp = self._last_online_valid_timestamp
            self._backup_last_played_game = self._last_played_game
            self._backup_last_game_stopped_timestamp = getattr(
                self, "_last_game_stopped_timestamp", None
            )
            self._current_game = new_game_name
            self._play_start_time = now.isoformat()
            self._deleted_last_seen_game = None
            # Seed the "last seen genuinely online" stamp at session start.
            # It is otherwise only ever advanced by the 30s tick, so a session
            # that ends before its first tick was compared against the
            # PREVIOUS session's stamp -- typically hours old -- which fails
            # can_start_grace and closes it instantly with no grace period at
            # all. That is what steered the flicker-burst incident into the
            # branch that cleared _temp_offline_start.
            self._last_online_valid_timestamp = now.isoformat()
            self._session_ticks_persistent = {}
            self._active_elsewhere_blocked_seconds = {}
            self._session_ticks_by_day = {}
            self._active_elsewhere_blocked_by_day = {}
            prev_game = self._last_played_game
            prev_stop = self._last_game_stopped_timestamp
            can_resurrect = False
            if prev_game and prev_stop:
                norm_new = _normalize_game_name(new_game_name)
                norm_prev = _normalize_game_name(prev_game)
                if norm_new == norm_prev:
                    stop_dt = _safe_parse_datetime(prev_stop)
                    if stop_dt:
                        diff = now.timestamp() - stop_dt.timestamp()
                        if diff < 300:
                            can_resurrect = True
            if can_resurrect:
                if self._last_session_play_time > 0:
                    self._drop_resumed_segment_row(new_game_name, prev_stop)
                    # That segment was already kept: discarding the merged
                    # session would throw it away after all.
                    self._xbox_play_proof = "continues a session that was kept"
                    resumed_start = now - timedelta(
                        seconds=self._last_session_play_time
                    )
                    self._play_start_time = resumed_start.isoformat()
                    # Seed session ticks with the previous segment's time so the
                    # reconciliation at merged session end doesn't re-add already-stored time.
                    self._session_ticks_persistent[new_game_name] = (
                        self._last_session_play_time
                    )
                    # Mirror per-day, spread over the days the resumed segment
                    # actually covered, so the merged session's close-time
                    # reconciliation sees no phantom shortfall on either side
                    # of a midnight the resume happened to straddle.
                    resumed_wall = self._wall_clock_by_local_day(resumed_start, now)
                    resumed_total = sum(resumed_wall.values())
                    if resumed_total > 0:
                        per_game = self._session_ticks_by_day.setdefault(
                            new_game_name, {}
                        )
                        for day, secs in resumed_wall.items():
                            per_game[day.strftime("%Y-%m-%d")] = int(
                                self._last_session_play_time * (secs / resumed_total)
                            )
            self._last_session_play_time = 0
            self._cover_fetch_attempted = False

            self._cached_game_cover = None
            self._cached_game_hero = None
            self._cached_game_logo = None
            self._cached_game_icon = None
            self._cached_game_color = None
            self._rating_fetch_attempted = False
            self._cached_game_rating = None
            self._achievements_fetch_attempted = False
            self._last_achievements_check_dt = None
            self._cached_steam_appid = None
            self._cached_epic_sandbox_id = None
            self._epic_query_title = None
            self._cached_gog_game_id = None
            self._gog_query_title = None
            self._cached_achievements_earned = None
            self._cached_achievements_total = None
            self._cached_achievements_source = None
            self._cached_gamerscore_earned = None
            self._cached_gamerscore_total = None
            self._cached_trophies_earned = None
            self._cached_trophies_total = None
            self._cached_recent_unlocks = []
            self._store.async_delay_save(self._get_store_data, 5.0)
            self._log_xbox_evidence("start", new_game_name, "session started")

    def _relabel_overridden_unlocks(self):
        """Set the platform of every recorded unlock of a game with an
        Achievement Store Override to that store. Returns True if any
        changed."""
        changed = False
        for entry in self._recent_achievements or []:
            if not isinstance(entry, dict):
                continue
            store = utils.achievement_store_override(
                self._owner_name, entry.get("game")
            )
            if not store:
                continue
            label = ACHIEVEMENT_STORE_LABELS[store]
            if entry.get("platform") != label:
                entry["platform"] = label
                changed = True
        return changed

    def _ingest_recent_unlocks(
        self,
        recent_unlocks,
        *,
        history=None,
        game_name=None,
        console=None,
        platform_label=None,
        hero_art_url=None,
        game_dominant_color=None,
    ):
        """Folds a platform's just-fetched recent_unlocks snapshot (see
        utils.fetch_steam_achievements/fetch_xbox_achievements/
        fetch_psn_trophies -- always {"name", "description", "unlocked_at",
        "icon_url"} dicts, newest-first, capped at RECENT_UNLOCKS_LIMIT) into
        self._recent_achievements, a cross-game history that -- unlike
        _cached_recent_unlocks -- persists across game switches, the same
        way _recent_sessions does.

        De-duped by (game, achievement name), not by unlocked_at -- an
        achievement can't be re-earned, so name is already a stable
        identity within one game, whereas Steam's own unlocktime can be
        falsy/missing for some entries (Xbox/PSN always populate it),
        which would make a timestamp-inclusive key wrongly treat the same
        achievement as "new" again on a later recheck. Since Steam/Xbox/PSN
        all report real historical unlock times (not "now"), no special
        first-run backfill is needed: the very first fetch after
        Achievement/Trophy Tracking is turned on simply seeds true
        chronological history for free.

        Known accepted limitation (same tenor as _handle_game_transition's
        session-resurrection tradeoff above): RECENT_UNLOCKS_LIMIT caps
        each fetch at 10, so unlocking more than that between two rechecks
        silently drops the oldest ones in that burst.

        game_name/platform_label/hero_art_url/game_dominant_color default to
        this sensor's own current-game context (unchanged behavior for the
        two real-time call sites in _unified_update/_recheck_achievements),
        but can be overridden explicitly -- used by library_scan.py's
        delta-detection/backfill passes, which discover unlocks for games
        that usually AREN'T whatever this sensor is currently tracking as
        playing, and which resolve their own per-game art independently
        (see LibraryScanCoordinator._async_art_for) rather than reusing
        this sensor's current-game art cache.

        console (PSN trophyTitlePlatform / Xbox devices, e.g. "PS4" or
        "XB1") is folded into the de-dup key alongside game+achievement
        name -- a PS3 disc version and a PS4 remaster of the same game can
        plausibly share identical trophy names, which would otherwise
        wrongly collapse two distinct trophy histories into one entry.
        Always None for the two real-time call sites and for Steam (no
        console-generation concept there), so an unlock without one also
        matches an entry a scan has labeled (see _entry_on_any_console).

        An unlock matching an already-recorded entry isn't just skipped --
        any field that entry is still missing (e.g. icon_url, added to the
        platform fetchers after some entries were already recorded) gets
        opportunistically filled in from this fresher copy. This only
        reaches entries the platform still reports as "recent" (each
        fetcher caps its own list at RECENT_UNLOCKS_LIMIT), but that's
        enough for a manual refresh to backfill icons onto whatever's
        still within that window without needing a special one-time
        migration path. This now also covers unlocked_at (see below) --
        PSN's per-trophy earned_at can lag behind the tier-count summary
        that earned/total come from, so a trophy is sometimes first
        recorded with no timestamp yet, then dated correctly once a later
        fetch catches up. hero_art_url/game_dominant_color are still
        deliberately left alone -- those reflect the entry's original
        discovery context, not something a later fetch should overwrite.

        history is every unlock the same fetch returned. It goes only to the
        play history, with no event and no change to this sensor.
        """
        game_name = game_name or self._current_game
        self._archive_unlocks(history, game_name, console, platform_label)
        if not recent_unlocks or not game_name:
            return
        existing_by_key = {
            (_normalize_game_name(e.get("game")), e.get("console"), e.get("name")): e
            for e in self._recent_achievements
        }
        game_key = _normalize_game_name(game_name)
        platform_label = platform_label or self._platform_label(game_name)
        # Achievement Store Override: this game's unlocks belong to one store
        # no matter which store reported them first (a GOG game using Epic
        # Online Services is reported by the Epic scan too). Only set when
        # the user added a line for the game, so first-report-wins labeling
        # is otherwise unchanged.
        store_override = utils.achievement_store_override(self._owner_name, game_name)
        if store_override:
            platform_label = ACHIEVEMENT_STORE_LABELS[store_override]
        hero_art_url = (
            hero_art_url if hero_art_url is not None else self._cached_game_hero
        )
        game_dominant_color = (
            game_dominant_color
            if game_dominant_color is not None
            else self._cached_game_color
        )
        inserted = False
        patched = False
        touched = []
        for unlock in recent_unlocks:
            if not unlock.get("name"):
                continue
            key = (game_key, console, unlock.get("name"))
            existing = existing_by_key.get(key)
            if existing is None and console is not None:
                # A legacy entry recorded before `console` tracking existed
                # has no "console" field at all (reads as None here) --
                # adopt this fresher console value onto it instead of
                # inserting a duplicate. Only ever falls back for a
                # None-console legacy entry; two entries that already have
                # DIFFERENT known console values must stay separate, since
                # that's the entire reason console is part of this key.
                existing = existing_by_key.get((game_key, None, unlock.get("name")))
            elif existing is None:
                existing = self._entry_on_any_console(game_key, unlock)
            if existing is not None:
                touched.append(existing)
                newly_dated = not existing.get("unlocked_at") and unlock.get(
                    "unlocked_at"
                )
                # Before the event below, so it carries the overridden store.
                if store_override and existing.get("platform") != platform_label:
                    existing["platform"] = platform_label
                    patched = True
                for field in ("icon_url", "description", "tier", "unlocked_at"):
                    if not existing.get(field) and unlock.get(field):
                        existing[field] = unlock.get(field)
                        patched = True
                if newly_dated:
                    # PSN sometimes records a trophy before its timestamp is
                    # known; the event waits until it can be dated.
                    self._fire_achievement_event(existing)
                if console is not None and existing.get("console") != console:
                    existing["console"] = console
                    patched = True
                # Unlike the fields above (filled only if missing), "game"
                # is refreshed unconditionally to the freshly-formatted
                # name -- title-cleanup rules (trademark-symbol stripping,
                # Title Overrides/Cleanups) can be added or changed after
                # an entry was first recorded, and the dedup key this
                # matched on is already normalized-name-based, so there's
                # no risk of this clobbering a different game's entry.
                if existing.get("game") != game_name:
                    existing["game"] = game_name
                    patched = True
                continue
            new_entry = {
                "game": game_name,
                "console": console,  # PSN/Xbox console generation (e.g. "PS4"); None elsewhere
                "platform": platform_label,
                "name": unlock.get("name"),
                "description": unlock.get("description"),
                "unlocked_at": unlock.get("unlocked_at"),
                "tier": unlock.get(
                    "tier"
                ),  # PSN trophy tier (bronze/silver/gold/platinum); None elsewhere
                "icon_url": unlock.get("icon_url"),
                "hero_art_url": hero_art_url,
                "game_dominant_color": game_dominant_color,
            }
            self._recent_achievements.insert(0, new_entry)
            existing_by_key[key] = new_entry
            touched.append(new_entry)
            inserted = True
            self._fire_achievement_event(new_entry)
        if inserted or patched:
            self._archive_achievements(touched)
            # Also re-sort on a patch-only pass (not just insert): a
            # retroactively-filled unlocked_at (see the field list above)
            # can change where this entry belongs in newest-first order --
            # leaving it unsorted risks it being trimmed from the bottom
            # below even though it should now rank near the top.
            self._recent_achievements.sort(
                key=lambda a: a.get("unlocked_at") or "", reverse=True
            )
            if len(self._recent_achievements) > MAX_RECENT_ACHIEVEMENT_UNLOCKS:
                del self._recent_achievements[MAX_RECENT_ACHIEVEMENT_UNLOCKS:]
            self._store.async_delay_save(self._get_store_data, 5.0)
            self._schedule_unlock_publish()

    def _entry_on_any_console(self, game_key, unlock):
        """The recorded entry for an unlock reported without its console,
        when a library scan has since added the console to that entry. The
        same trophy earned on another console has another unlock time."""
        unlocked_at = _safe_parse_datetime(unlock.get("unlocked_at"))
        undated = None
        for entry in self._recent_achievements:
            if (
                entry.get("name") != unlock.get("name")
                or _normalize_game_name(entry.get("game")) != game_key
            ):
                continue
            recorded_at = _safe_parse_datetime(entry.get("unlocked_at"))
            if recorded_at == unlocked_at:
                return entry
            if recorded_at is None or unlocked_at is None:
                undated = undated or entry
        return undated

    @callback
    def _schedule_unlock_publish(self):
        """Library scans and achievement backfills feed unlocks in from
        outside this sensor's own update flow, which never wrote its state
        afterwards -- so they only showed up once something else did (up to
        a day later for an idle player). One write a few seconds after the
        last change covers a whole pass; when the sensor's own flow already
        wrote the change, this one just finds nothing new."""
        if self.hass is None or self._unlock_publish_unsub is not None:
            return

        @callback
        def _publish(_now):
            self._unlock_publish_unsub = None
            self._write_common_attributes()
            self.async_write_ha_state()

        self._unlock_publish_unsub = async_call_later(self.hass, 5, _publish)

    @callback
    def _cancel_unlock_publish(self):
        if self._unlock_publish_unsub is not None:
            self._unlock_publish_unsub()
            self._unlock_publish_unsub = None

    def _fire_achievement_event(self, entry):
        """Fires gaming_status_achievement_unlocked for a just-recorded
        unlock -- only if it was earned within ACHIEVEMENT_EVENT_MAX_AGE_MINUTES,
        so turning tracking on or a library backfill (which record older
        history through this same path) doesn't fire a flood of events.
        Undated entries wait (see the PSN note in _ingest_recent_unlocks)."""
        unlocked_dt = _safe_parse_datetime(entry.get("unlocked_at"))
        if unlocked_dt is None:
            return
        if unlocked_dt.tzinfo is None:
            unlocked_dt = unlocked_dt.replace(tzinfo=UTC)
        age_minutes = _elapsed_seconds(unlocked_dt, dt_util.utcnow()) / 60
        if age_minutes > ACHIEVEMENT_EVENT_MAX_AGE_MINUTES:
            return
        async_fire_player_event(
            self.hass,
            EVENT_ACHIEVEMENT_UNLOCKED,
            self._owner_name,
            {
                "game": entry.get("game"),
                "platform": entry.get("platform"),
                "console": entry.get("console"),
                "achievement": entry.get("name"),
                "description": entry.get("description"),
                "tier": entry.get("tier"),
                "icon_url": entry.get("icon_url"),
                "unlocked_at": entry.get("unlocked_at"),
                "game_color": entry.get("game_dominant_color"),
            },
        )

    def _get_session_info(self):
        if not self._play_start_time:
            return 0, None
        start_dt = _safe_parse_datetime(self._play_start_time)
        if not start_dt:
            return 0, None
        now = dt_util.now()
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=now.tzinfo)
        else:
            start_dt = start_dt.astimezone(now.tzinfo)
        seconds = _elapsed_seconds(start_dt, now)
        if seconds < 60:
            return seconds, "just now"
        minutes = int(seconds // 60)
        hours = int(minutes // 60)
        if hours > 0:
            display = f"{hours}h {minutes % 60}m"
        else:
            display = f"{minutes}m"
        return seconds, display

    def _clean_restored_game_name(self, game_name):
        if not game_name:
            return None
        clean = str(game_name).strip()
        if "last seen" in clean.lower():
            if ": " in clean:
                parts = clean.split(": ")
                clean = parts[-1].strip()
                if "(" in clean and clean.endswith(")"):
                    clean = clean.rsplit(" (", 1)[0].strip()

        # Apply overrides first, then sanitize the result
        return self._sanitize_game_title(self._apply_title_override(clean))

    def _compute_past_history_stats(self, local_today):
        """Archived-days half of _compute_derived_history_stats: everything
        that depends only on _play_history and the date, so it's cached
        across play-time ticks. Longest-session entries start from an empty
        baseline and are merged with today's in _compute_derived_history_stats."""
        # Sunday-anchored, matching total_weekly_hours's own week boundary
        # (_week_key in _check_daily_reset) and this integration's own
        # documented "Calendar (Since Sunday)" behavior -- date.weekday()
        # is Monday=0, so the naive `- timedelta(days=weekday())` this
        # replaced was actually Monday-anchored, silently disagreeing with
        # both of those for any Sunday or Monday.
        week_start = local_today - timedelta(days=(local_today.weekday() + 1) % 7)
        # Rolling = a true 7 days, today plus the 6 prior days -- matching the
        # cards' own gamingStatusWindowStart(), which is the de facto spec.
        # This used to have no cutoff at all, silently making "rolling" mean
        # "however many days play_history retention happens to keep" (9).
        rolling_start = local_today - timedelta(days=6)
        rolling_breakdown = self._breakdown_for_date_range(rolling_start, local_today)
        calendar_breakdown = {}
        rolling_longest = {}
        calendar_longest = {}

        for date_str, day_data in self._play_history.items():
            if not isinstance(day_data, dict):
                continue
            try:
                day_date = _parse_day(date_str)
            except (ValueError, OverflowError, TypeError):
                day_date = None
            in_cal_week = day_date is not None and day_date >= week_start
            in_rolling = (
                day_date is not None and rolling_start <= day_date < local_today
            )
            if in_cal_week:
                for game, secs in day_data.get("game_breakdown", {}).items():
                    calendar_breakdown[game] = calendar_breakdown.get(game, 0) + secs
            hist_longest = day_data.get("longest_session", {})
            if isinstance(hist_longest, dict):
                if in_rolling and hist_longest.get("duration", 0) > rolling_longest.get(
                    "duration", 0
                ):
                    rolling_longest = dict(hist_longest)
                if in_cal_week and hist_longest.get(
                    "duration", 0
                ) > calendar_longest.get("duration", 0):
                    calendar_longest = dict(hist_longest)

        # Per-day game breakdown for history cards (today is added on top).
        history_attr = {
            date_str: dict(day_data.get("game_breakdown", {}))
            for date_str, day_data in self._play_history.items()
            if isinstance(day_data, dict)
        }
        return (
            rolling_breakdown,
            calendar_breakdown,
            rolling_longest,
            calendar_longest,
            history_attr,
        )

    def _compute_derived_history_stats(self, local_today, today_longest):
        """Today's live totals merged over the cached archived-days stats;
        cached as a whole by _write_common_attributes."""
        past_key = (
            self._past_history_version,
            local_today,
            id(self._play_history),
            len(self._play_history),
        )
        if past_key != self._past_history_key:
            self._past_history = self._compute_past_history_stats(local_today)
            self._past_history_key = past_key
        (
            past_rolling,
            past_calendar,
            past_rolling_longest,
            past_calendar_longest,
            past_history_attr,
        ) = self._past_history

        rolling_breakdown = dict(self._weekly_game_breakdown)
        for game, secs in past_rolling.items():
            rolling_breakdown[game] = rolling_breakdown.get(game, 0) + secs
        calendar_breakdown = dict(self._weekly_game_breakdown)
        for game, secs in past_calendar.items():
            calendar_breakdown[game] = calendar_breakdown.get(game, 0) + secs

        today_duration = today_longest.get("duration", 0)
        rolling_longest = (
            dict(past_rolling_longest)
            if past_rolling_longest.get("duration", 0) > today_duration
            else dict(today_longest)
        )
        calendar_longest = (
            dict(past_calendar_longest)
            if past_calendar_longest.get("duration", 0) > today_duration
            else dict(today_longest)
        )

        today_str = local_today.strftime("%Y-%m-%d")
        history_attr = {k: dict(v) for k, v in past_history_attr.items()}
        history_attr[today_str] = dict(self._weekly_game_breakdown)
        history_attr = dict(sorted(history_attr.items()))

        # All-time (lifetime) summary. Only a small, bounded summary is ever
        # exposed here -- the full per-game breakdown lives only in the JSON
        # store, never as a live attribute.
        all_time_seconds = self._all_time_game_seconds
        all_time_total_hours = round(sum(all_time_seconds.values()) / 3600, 1)
        all_time_top_games = top_n_games(all_time_seconds, MAX_ALL_TIME_TOP_GAMES)

        return _DerivedHistoryStats(
            rolling_breakdown,
            calendar_breakdown,
            rolling_longest,
            calendar_longest,
            history_attr,
            all_time_total_hours,
            all_time_top_games,
        )

    def _write_common_attributes(
        self, secondary="", timer_status=None, game_cover=None, xbox_suppressed=None
    ):

        # --- IMPROVED SELF HEALING: Recover true start time across HA reboots ---
        if self._current_game:
            if not getattr(self, "_play_start_time", None):
                recovered_str = self._attr_extra_state_attributes.get("play_start_time")

                # If not in the current attributes, ask the HA state machine for the last known state
                if not recovered_str and getattr(self, "entity_id", None):
                    old_state = self.hass.states.get(self.entity_id)
                    if old_state:
                        recovered_str = old_state.attributes.get("play_start_time")

                if recovered_str:
                    try:
                        # We successfully recovered the text string from the database
                        self._play_start_time = recovered_str
                    except Exception:
                        pass

                # Absolute fallback if the game was genuinely started during the HA downtime.
                # Only apply if the last valid online timestamp is recent (within the grace period), so stale offline players don't get a fresh start time on restart.
                if not getattr(self, "_play_start_time", None) and timer_status in (
                    "Running",
                    "Paused (Grace Period)",
                ):
                    is_recent = False
                    if getattr(self, "_last_online_valid_timestamp", None):
                        last_ts = _safe_parse_datetime(
                            self._last_online_valid_timestamp
                        )
                        if last_ts:
                            age = _elapsed_seconds(last_ts, dt_util.now())
                            if age < self._active_settings.get(
                                "GRACE_PERIOD_SECONDS", 180
                            ):
                                is_recent = True
                    # If there is no previous timestamp at all, assume it is a brand new session
                    elif not getattr(self, "_last_online_valid_timestamp", None):
                        is_recent = True

                    if is_recent:
                        self._play_start_time = dt_util.now()

            # PREVENT CRASHES: Ensure we only format datetime objects, not strings!
            if getattr(self, "_play_start_time", None):
                if isinstance(self._play_start_time, datetime):
                    self._attr_extra_state_attributes["play_start_time"] = (
                        self._play_start_time.isoformat()
                    )
                else:
                    self._attr_extra_state_attributes["play_start_time"] = str(
                        self._play_start_time
                    )

        if timer_status:
            self._attr_extra_state_attributes["timer_status"] = timer_status
        if xbox_suppressed is not None:
            self._attr_extra_state_attributes["xbox_suppressed"] = xbox_suppressed
        self._attr_extra_state_attributes["current_game"] = self._current_game
        self._attr_extra_state_attributes["gamertag"] = self._cached_gamertag
        if self._gaming_type == "nintendo":
            self._attr_extra_state_attributes["console"] = self._cached_console
        if self._gaming_type == "gsa":
            self._attr_extra_state_attributes["launcher"] = self._cached_launcher
            self._attr_extra_state_attributes["console"] = self._cached_console
            self._attr_icon = _platform_icon("gsa", self._cached_launcher)
            if len(self._source_entity_ids) > 1:
                # Which computer the tracker is following, by Agent sensor
                # and by the Agent's own "Machine" name.
                active = self._active_source
                active_state = self.hass.states.get(active) if active else None
                self._attr_extra_state_attributes["active_source"] = active
                self._attr_extra_state_attributes["active_machine"] = (
                    _agent_attr(active_state.attributes, "Machine")
                    if active_state is not None
                    else None
                )

        if secondary:
            self._attr_extra_state_attributes["secondary"] = secondary

        # Write artwork and color directly from RAM to the state machine.
        self._attr_extra_state_attributes["game_cover_art"] = (
            game_cover or self._cached_game_cover
        )
        self._attr_extra_state_attributes["game_hero_art"] = self._cached_game_hero
        self._attr_extra_state_attributes["game_logo_art"] = self._cached_game_logo
        self._attr_extra_state_attributes["game_icon_art"] = self._cached_game_icon
        self._attr_extra_state_attributes["game_dominant_color"] = (
            self._cached_game_color
        )
        self._attr_extra_state_attributes["cached_game_cover"] = self._cached_game_cover
        self._attr_extra_state_attributes["game_content_rating"] = (
            self._cached_game_rating
        )

        # Native achievement/trophy enrichment (steam/xbox/playstation only,
        # opt-in -- see utils.ENABLE_ACHIEVEMENT_TRACKING / _unified_update).
        self._attr_extra_state_attributes["current_game_achievements_earned"] = (
            self._cached_achievements_earned
        )
        self._attr_extra_state_attributes["current_game_achievements_total"] = (
            self._cached_achievements_total
        )
        self._attr_extra_state_attributes["achievements_source"] = (
            self._cached_achievements_source
        )
        if self._gaming_type == "xbox":
            self._attr_extra_state_attributes["current_game_gamerscore_earned"] = (
                self._cached_gamerscore_earned
            )
            self._attr_extra_state_attributes["current_game_gamerscore_total"] = (
                self._cached_gamerscore_total
            )
            self._attr_extra_state_attributes["recent_unlocked_achievements"] = (
                self._cached_recent_unlocks
            )
        elif self._gaming_type == "steam" or (
            self._gaming_type == "gsa"
            and (
                self._epic_account_id
                or self._gog_username
                or self._ubisoft_tracking_enabled
            )
        ):
            self._attr_extra_state_attributes["recent_unlocked_achievements"] = (
                self._cached_recent_unlocks
            )
        elif self._gaming_type == "playstation":
            _trophies_earned = self._cached_trophies_earned or {}
            _trophies_total = self._cached_trophies_total or {}
            for _tier in ("bronze", "silver", "gold", "platinum"):
                self._attr_extra_state_attributes[f"current_game_trophies_{_tier}"] = (
                    _trophies_earned.get(_tier)
                )
                self._attr_extra_state_attributes[
                    f"current_game_trophies_{_tier}_total"
                ] = _trophies_total.get(_tier)
            self._attr_extra_state_attributes["recent_unlocked_trophies"] = (
                self._cached_recent_unlocks
            )

        # Global integration setting, exposed so cards can hide dynamic-color
        # options entirely when color extraction is disabled instead of
        # showing a mode that can never produce a color.
        self._attr_extra_state_attributes["color_extraction_enabled"] = (
            utils.ENABLE_VIBRANT_COLOR
        )

        # --- CRITICAL FIX: Flush internal RAM variables to HA attributes ---
        self._attr_extra_state_attributes["last_online_valid_timestamp"] = getattr(
            self, "_last_online_valid_timestamp", None
        )
        self._attr_extra_state_attributes["last_played_game"] = getattr(
            self, "_last_played_game", None
        )
        self._attr_extra_state_attributes["daily_play_time"] = getattr(
            self, "_daily_play_time", 0
        )
        self._attr_extra_state_attributes["weekly_play_time"] = getattr(
            self, "_weekly_play_time", 0
        )
        self._attr_extra_state_attributes["weekly_play_time_last_week"] = getattr(
            self, "_weekly_play_time_last_week", 0
        )

        # Recompute only when marked dirty or the date rolled over.
        today_longest = self._longest_session_details
        local_today = dt_util.as_local(dt_util.now()).date()
        derived_key = (
            self._history_version,
            local_today,
            today_longest.get("game"),
            today_longest.get("duration"),
        )
        if derived_key != self._derived_history_key:
            self._derived_history = self._compute_derived_history_stats(
                local_today, today_longest
            )
            self._derived_history_key = derived_key
        derived = self._derived_history

        self._attr_extra_state_attributes["weekly_game_breakdown"] = (
            derived.rolling_breakdown
        )
        self._attr_extra_state_attributes["rolling_weekly_breakdown"] = (
            derived.rolling_breakdown
        )
        self._attr_extra_state_attributes["calendar_weekly_breakdown"] = (
            derived.calendar_breakdown
        )
        self._attr_extra_state_attributes["calendar_weekly_breakdown_last_week"] = (
            self._calendar_weekly_breakdown_last_week
        )
        # Copies here and for the two lists below, not the live objects: those
        # get edited in place later (rename_game, an achievement's icon or date
        # filled in after the fact), and Home Assistant compares new attributes
        # against the state it already holds. Shared dicts would compare equal,
        # so the edit would never reach open dashboards (or the master sensor).
        self._attr_extra_state_attributes["longest_session_details"] = dict(
            today_longest
        )
        self._attr_extra_state_attributes["rolling_longest_session_details"] = (
            derived.rolling_longest
        )
        self._attr_extra_state_attributes["calendar_longest_session_details"] = (
            derived.calendar_longest
        )

        self._attr_extra_state_attributes["play_history"] = derived.history_attr
        self._attr_extra_state_attributes["recent_sessions"] = [
            dict(e) if isinstance(e, dict) else e
            for e in getattr(self, "_recent_sessions", [])
        ]
        self._attr_extra_state_attributes["recent_achievements"] = [
            dict(e) if isinstance(e, dict) else e
            for e in getattr(self, "_recent_achievements", [])
        ]

        self._attr_extra_state_attributes["all_time_total_hours"] = (
            derived.all_time_total_hours
        )
        self._attr_extra_state_attributes["all_time_session_count"] = getattr(
            self, "_all_time_session_count", 0
        )
        self._attr_extra_state_attributes["all_time_top_games"] = (
            derived.all_time_top_games
        )

    def _game_name_matches(self, stored_name, clean_target):
        """True if stored_name refers to the same game as clean_target (an
        already get_base_game_name/_format_game_name_for_display-cleaned
        name). Mirrors _is_game_active_elsewhere's exact-plus-prefix-heuristic
        matching, since two platforms can record genuinely different raw
        spellings for the identical game (e.g. a colon variant, trademark
        symbol, or dash suffix) even after each platform's own cleanup -- a
        name picked from one platform's spelling must still match another
        platform's differently-formatted entry for the same game."""
        clean_stored = _format_game_name_for_display(get_base_game_name(stored_name))
        if _normalize_game_name(clean_stored) == _normalize_game_name(clean_target):
            return True
        return _is_same_base_game(
            clean_stored, clean_target, self._active_settings["SAME_GAME_PREFIX_WORDS"]
        )

    async def async_rename_game(self, old_name, new_name):
        """Rename a game across stored history (merging into new_name if it already exists). Does not touch the live/in-progress session. Returns whether anything had the old name."""
        clean_target = _format_game_name_for_display(get_base_game_name(old_name))
        clean_new = _format_game_name_for_display(get_base_game_name(new_name))
        renamed = False
        archived_starts = []
        archived_unlocks = []

        for entry in self._recent_sessions:
            if self._game_name_matches(entry.get("game"), clean_target):
                archived_starts.append(entry.get("start_time"))
                entry["game"] = new_name
                renamed = True

        # Achievement/trophy unlock history. Unlike recent_sessions above,
        # this list's de-dup invariant (one entry per (game, achievement
        # name) pair -- see _ingest_recent_unlocks) can be broken by a
        # rename that merges two spellings together, so re-enforce it here
        # too rather than leaving two rows for what's now the same game.
        seen_achievement_keys = set()
        deduped_achievements = []
        for entry in self._recent_achievements:
            if self._game_name_matches(entry.get("game"), clean_target):
                archived_unlocks.append((entry.get("game"), entry.get("name")))
                entry["game"] = new_name
                renamed = True
            key = (_normalize_game_name(entry.get("game")), entry.get("name"))
            if key in seen_achievement_keys:
                continue
            seen_achievement_keys.add(key)
            deduped_achievements.append(entry)
        self._recent_achievements = deduped_achievements

        target_norm = _normalize_game_name(clean_target)

        def _key_norm(k):
            return _normalize_game_name(
                _format_game_name_for_display(get_base_game_name(k))
            )

        def _merge_rename(d):
            nonlocal renamed
            # Every spelling of old_name that differs only by case or
            # punctuation (e.g. "Roblox" and "ROBLOX" both stored on one
            # platform) is folded in, not just the first one found. The
            # broader prefix-word heuristic is only a fallback for a single
            # key, as before, so it can't sweep up other games that merely
            # share their first words. A key already spelled exactly like
            # new_name is the destination, never a source.
            source_keys = [
                k for k in d if k != new_name and _key_norm(k) == target_norm
            ]
            if not source_keys:
                fallback = next(
                    (
                        k
                        for k in d
                        if k != new_name and self._game_name_matches(k, clean_target)
                    ),
                    None,
                )
                if fallback is None:
                    return
                source_keys = [fallback]
            seconds = sum(d.pop(k) for k in source_keys)
            # Merge in every other spelling of new_name (differing only by case
            # or punctuation), so a rename onto an existing entry actually
            # merges instead of leaving a differently-spelled duplicate of the
            # same game. Not the prefix-word heuristic: renaming onto "Call of
            # Duty: Black Ops 7" must not swallow "Call of Duty: WWII". The
            # merged total is stored under new_name exactly as given, matching
            # the recent_sessions entries renamed above, rather than keeping
            # whichever spelling happened to be stored already.
            new_norm = _normalize_game_name(clean_new)
            for k in [k for k in d if k != new_name and _key_norm(k) == new_norm]:
                seconds += d.pop(k)
            d[new_name] = d.get(new_name, 0) + seconds
            renamed = True

        _merge_rename(self._weekly_game_breakdown)
        _merge_rename(self._all_time_game_seconds)
        for day_data in self._play_history.values():
            if isinstance(day_data, dict) and isinstance(
                day_data.get("game_breakdown"), dict
            ):
                _merge_rename(day_data["game_breakdown"])
                hist_longest = day_data.get("longest_session")
                if isinstance(hist_longest, dict) and self._game_name_matches(
                    hist_longest.get("game"), clean_target
                ):
                    hist_longest["game"] = new_name
                    renamed = True

        if self._game_name_matches(
            self._longest_session_details.get("game"), clean_target
        ):
            self._longest_session_details["game"] = new_name
            renamed = True
        if self._game_name_matches(self._last_played_game, clean_target):
            self._last_played_game = new_name
            renamed = True

        # The long-term history goes back further than this sensor's own, so it
        # can hold this game when nothing above did.
        archive = get_archive(self.hass)
        archived = 0
        if archive is not None:
            archived = await archive.async_rename_game(
                safe_owner_slug(self._owner_name),
                self._gaming_type,
                clean_target,
                new_name,
                archived_starts,
                archived_unlocks,
            )

        if not renamed:
            return bool(archived)

        self._mark_history_changed()
        self._write_common_attributes()
        await self._store.async_save(self._get_store_data())
        self.async_write_ha_state()
        return True

    async def async_delete_game(self, game):
        """Permanently purge every trace of a named game from stored history.
        Returns whether there was any."""
        clean_target = _format_game_name_for_display(get_base_game_name(game))
        purged = False

        # 1. Visible session log. recent_sessions is capped at MAX_RECENT_SESSIONS
        #    across all games, so a heavily-played game's true total may exceed
        #    what's visible here -- steps 2-3 correct the game-keyed totals
        #    directly rather than relying on summing this list.
        archived_starts = [
            s.get("start_time")
            for s in self._recent_sessions
            if self._game_name_matches(s.get("game"), clean_target)
        ]
        archived_unlocks = [
            (a.get("game"), a.get("name"))
            for a in self._recent_achievements
            if self._game_name_matches(a.get("game"), clean_target)
        ]
        before = len(self._recent_sessions)
        self._recent_sessions = [
            s
            for s in self._recent_sessions
            if not self._game_name_matches(s.get("game"), clean_target)
        ]
        purged = purged or (len(self._recent_sessions) != before)

        # 2. Today's live per-game breakdown + daily/weekly totals
        match_key = next(
            (
                k
                for k in self._weekly_game_breakdown
                if self._game_name_matches(k, clean_target)
            ),
            None,
        )
        if match_key is not None:
            today_secs = self._weekly_game_breakdown.pop(match_key)
            self._daily_play_time = max(
                0, int((self._daily_play_time or 0) - today_secs)
            )
            self._weekly_play_time = max(
                0, int((self._weekly_play_time or 0) - today_secs)
            )
            purged = True

        # 2b. All-time (lifetime) total -- never pruned like weekly/history, so
        #     it must be purged explicitly here too, or "permanently purge
        #     every trace" above wouldn't actually be true for this game.
        match_key = next(
            (
                k
                for k in self._all_time_game_seconds
                if self._game_name_matches(k, clean_target)
            ),
            None,
        )
        if match_key is not None:
            self._all_time_game_seconds.pop(match_key)
            purged = True

        # 3. Archived days
        for date_str, day_data in list(self._play_history.items()):
            if not isinstance(day_data, dict):
                continue
            gb = day_data.get("game_breakdown", {})
            match_key = next(
                (k for k in gb if self._game_name_matches(k, clean_target)), None
            )
            if match_key is None:
                continue
            secs = gb.pop(match_key)
            day_data["total_seconds"] = max(0, day_data.get("total_seconds", 0) - secs)
            # weekly_play_time accumulates across the whole current week
            # independent of the daily reset, so an archived-but-still-this-week
            # day must also correct it.
            if _day_week_key(date_str) == self._last_weekly_reset:
                self._weekly_play_time = max(
                    0, int((self._weekly_play_time or 0) - secs)
                )
            purged = True
            if not gb and day_data.get("total_seconds", 0) == 0:
                del self._play_history[date_str]

        # 4. Longest-session records that referenced this game
        if self._game_name_matches(
            self._longest_session_details.get("game"), clean_target
        ):
            remaining_today = [
                s
                for s in self._recent_sessions
                if s.get("date") == self._last_reset_date
            ]
            if remaining_today:
                best = max(remaining_today, key=lambda s: s.get("duration_seconds", 0))
                self._longest_session_details = {
                    "game": best["game"],
                    "duration": best["duration_seconds"],
                }
            else:
                self._longest_session_details = {"game": None, "duration": 0}
        for day_data in self._play_history.values():
            hist_longest = (
                day_data.get("longest_session") if isinstance(day_data, dict) else None
            )
            if isinstance(hist_longest, dict) and self._game_name_matches(
                hist_longest.get("game"), clean_target
            ):
                day_data["longest_session"] = {"game": None, "duration": 0}

        # 5. last_played_game
        if self._game_name_matches(self._last_played_game, clean_target):
            self._last_played_game = None
            purged = True

        # 6. Achievement/trophy unlock history -- both the cumulative,
        #    cross-session list and, if this is the currently active game,
        #    the current-game snapshot exposed as recent_unlocked_achievements/
        #    recent_unlocked_trophies -- so "permanently purge every trace"
        #    actually holds for achievement data too, not just playtime.
        before = len(self._recent_achievements)
        self._recent_achievements = [
            entry
            for entry in self._recent_achievements
            if not self._game_name_matches(entry.get("game"), clean_target)
        ]
        purged = purged or (len(self._recent_achievements) != before)
        if self._cached_recent_unlocks and self._game_name_matches(
            self._current_game, clean_target
        ):
            self._cached_recent_unlocks = []
            purged = True

        # 7. Long-term history, which can hold this game when nothing above did.
        archive = get_archive(self.hass)
        archived = 0
        if archive is not None:
            archived = await archive.async_delete_game(
                safe_owner_slug(self._owner_name),
                self._gaming_type,
                clean_target,
                archived_starts,
                archived_unlocks,
            )

        if not purged:
            return bool(archived)

        self._mark_history_changed()
        self._write_common_attributes()
        await self._store.async_save(self._get_store_data())
        self.async_write_ha_state()
        return True

    def get_session_entry(self, game, start_time):
        """Read-only lookup of one specific recorded session in this sensor's
        own recent_sessions, by (fuzzy-matched) game name + exact start_time.
        See async_find_session for ones that are older than that."""
        clean_target = _format_game_name_for_display(get_base_game_name(game))
        return next(
            (
                s
                for s in self._recent_sessions
                if self._game_name_matches(s.get("game"), clean_target)
                and s.get("start_time") == start_time
            ),
            None,
        )

    async def async_find_session(self, game, start_time):
        """One recorded session, from recent_sessions or, once it's older than
        those, from the long-term play history. Shared by async_delete_session
        and the reassign_session service handler (which needs to find the
        source entry without removing it until the destination add has already
        succeeded)."""
        entry = self.get_session_entry(game, start_time)
        archive = get_archive(self.hass)
        if entry is not None or archive is None:
            return entry
        clean_target = _format_game_name_for_display(get_base_game_name(game))
        for saved in await archive.async_find_sessions(
            safe_owner_slug(self._owner_name), self._gaming_type, start_time
        ):
            if self._game_name_matches(saved["game"], clean_target):
                # Still a recent one if only the time was written differently.
                return self.get_session_entry(game, saved["start_time"]) or saved
        return None

    async def async_delete_session(self, game, start_time):
        """async_delete_sessions for one. Returns whether this sensor had it."""
        return bool(await self.async_delete_sessions(game, [start_time]))

    async def async_delete_sessions(self, game, start_times):
        """Permanently remove specific recorded sessions of a game, correcting
        only their contribution to daily/weekly/all-time totals -- unlike
        async_delete_game, this leaves every other session of the same game
        untouched. A start time identifies each, since a sensor only ever
        records one session at a time (see async_find_session). Returns the
        start times this sensor had."""
        found = []
        # The session the "last played" fields described before any of this.
        deleted_newest = None
        for start_time in start_times:
            entry = await self.async_find_session(game, start_time)
            if entry is None:
                continue
            found.append(start_time)
            if self._remove_session(game, entry) and deleted_newest is None:
                deleted_newest = entry
        if not found:
            return found

        # Deleting the newest session: point the "last session" fields at the
        # newest one left, rather than leaving the deleted one on show. Skipped
        # while a game is playing (those fields then track the live game) and
        # when nothing is left to fall back to.
        fallback = None
        if deleted_newest and not self._current_game and self._recent_sessions:
            fallback = self._recent_sessions[0]
            self._fall_back_to_session(fallback, deleted_newest)

        self._mark_history_changed()
        self._write_common_attributes()
        await self._store.async_save(self._get_store_data())
        self.async_write_ha_state()

        if fallback is not None:
            await self._refetch_fallback_art(fallback)
        return found

    def _remove_session(self, game, target_entry):
        """Take one session out of the history and every total. The caller
        saves the result. Returns whether it was the newest."""
        clean_target = _format_game_name_for_display(get_base_game_name(game))

        # recent_sessions is newest-first, so index 0 is the session the
        # "last played" fields currently describe. A session found only in
        # the long-term history isn't in it at all.
        was_newest = (
            bool(self._recent_sessions) and self._recent_sessions[0] is target_entry
        )
        self._recent_sessions = [
            s for s in self._recent_sessions if s is not target_entry
        ]
        self._archive_drop_session(target_entry)
        if getattr(self, "_all_time_session_count", 0) > 0:
            self._all_time_session_count -= 1
        secs = target_entry.get("duration_seconds", 0)
        date_str = target_entry.get("date")

        # All-time (lifetime) total is never pruned, so it must be corrected
        # regardless of which day this session falls on.
        match_key = next(
            (
                k
                for k in self._all_time_game_seconds
                if self._game_name_matches(k, clean_target)
            ),
            None,
        )
        if match_key is not None:
            self._all_time_game_seconds[match_key] = max(
                0, self._all_time_game_seconds[match_key] - secs
            )
            if self._all_time_game_seconds[match_key] == 0:
                del self._all_time_game_seconds[match_key]

        if date_str == self._last_reset_date:
            # Today's still-live per-game breakdown + daily/weekly totals.
            match_key = next(
                (
                    k
                    for k in self._weekly_game_breakdown
                    if self._game_name_matches(k, clean_target)
                ),
                None,
            )
            if match_key is not None:
                self._weekly_game_breakdown[match_key] = max(
                    0, self._weekly_game_breakdown[match_key] - secs
                )
                if self._weekly_game_breakdown[match_key] == 0:
                    del self._weekly_game_breakdown[match_key]
            self._daily_play_time = max(0, int((self._daily_play_time or 0) - secs))
            self._weekly_play_time = max(0, int((self._weekly_play_time or 0) - secs))
        elif date_str in self._play_history:
            day_data = self._play_history[date_str]
            if isinstance(day_data, dict):
                gb = day_data.get("game_breakdown", {})
                match_key = next(
                    (k for k in gb if self._game_name_matches(k, clean_target)), None
                )
                if match_key is not None:
                    gb[match_key] = max(0, gb[match_key] - secs)
                    if gb[match_key] == 0:
                        del gb[match_key]
                    day_data["total_seconds"] = max(
                        0, day_data.get("total_seconds", 0) - secs
                    )
                    # weekly_play_time accumulates across the whole current week
                    # independent of the daily reset, so an archived-but-still-
                    # this-week day must also correct it.
                    if _day_week_key(date_str) == self._last_weekly_reset:
                        self._weekly_play_time = max(
                            0, int((self._weekly_play_time or 0) - secs)
                        )
                    if not gb and day_data.get("total_seconds", 0) == 0:
                        del self._play_history[date_str]
        # else: this session had already aged past both "today" and the
        # 8-day play_history window (recent_sessions has its own, separate
        # 20-slot cap) -- only the all-time correction above applies.

        # Longest-session records that referenced exactly this session.
        # Matched by exact (game, duration) equality against the entry we
        # already have in hand, not the fuzzy _game_name_matches used above,
        # since precision matters more here than title-variant tolerance.
        # Accepted, documented limitation (same class async_delete_game
        # already has): on an archived day there's no per-session log left
        # to recompute from, so two same-duration sessions of the same game
        # on the same day could occasionally blank a still-valid record.
        if (
            self._longest_session_details.get("game") == target_entry.get("game")
            and self._longest_session_details.get("duration") == secs
        ):
            remaining_today = [
                s
                for s in self._recent_sessions
                if s.get("date") == self._last_reset_date
            ]
            if remaining_today:
                best = max(remaining_today, key=lambda s: s.get("duration_seconds", 0))
                self._longest_session_details = {
                    "game": best["game"],
                    "duration": best["duration_seconds"],
                }
            else:
                self._longest_session_details = {"game": None, "duration": 0}
        if date_str in self._play_history:
            day_data = self._play_history[date_str]
            hist_longest = (
                day_data.get("longest_session") if isinstance(day_data, dict) else None
            )
            if (
                isinstance(hist_longest, dict)
                and hist_longest.get("game") == target_entry.get("game")
                and hist_longest.get("duration") == secs
            ):
                day_data["longest_session"] = {"game": None, "duration": 0}

        # last_played_game is refreshed continuously while a game is actively
        # being played (not just at session end), so it almost always
        # mirrors whichever session is most likely to be the one just
        # deleted. Unlike async_delete_game (which can clear it
        # unconditionally since it purges everything at once), only clear it
        # here if this game genuinely has zero traces left anywhere.
        if self._game_name_matches(self._last_played_game, clean_target):
            still_exists = (
                any(
                    self._game_name_matches(s.get("game"), clean_target)
                    for s in self._recent_sessions
                )
                or any(
                    self._game_name_matches(k, clean_target)
                    for k in self._weekly_game_breakdown
                )
                or any(
                    self._game_name_matches(k, clean_target)
                    for k in self._all_time_game_seconds
                )
                or any(
                    isinstance(d, dict)
                    and any(
                        self._game_name_matches(k, clean_target)
                        for k in d.get("game_breakdown", {})
                    )
                    for d in self._play_history.values()
                )
            )
            if not still_exists:
                self._last_played_game = None
        return was_newest

    def _last_seen_secondary(self):
        """The offline "Last seen <ago>: <game> (<duration>)" line."""
        time_ago, _ = _calculate_time_ago_v2(self._last_online_valid_timestamp)
        if not time_ago:
            return "Offline"
        if not self._last_played_game:
            return f"Last seen {time_ago}"
        secondary = f"Last seen {time_ago}: {self._last_played_game}"
        if self._last_session_play_time and self._last_session_play_time >= 60:
            secondary = f"{secondary} ({_format_time(self._last_session_play_time)})"
        return secondary

    def _fall_back_to_session(self, entry, deleted_entry):
        """Re-derive the "last session" fields from `entry` after the newer
        `deleted_entry` was removed. Cover art comes from the entry when it
        has one (sessions recorded before cover_art_url existed don't);
        logo and icon are never stored per session, so they're cleared here
        and refilled by _refetch_fallback_art."""
        self._last_played_game = entry.get("game")
        self._last_session_play_time = int(entry.get("duration_seconds") or 0)
        deleted_game = deleted_entry.get("game")
        if deleted_game and not self._game_name_matches(
            deleted_game,
            _format_game_name_for_display(get_base_game_name(entry.get("game"))),
        ):
            self._deleted_last_seen_game = deleted_game

        end_time = entry.get("end_time")
        if end_time:
            self._last_game_stopped_timestamp = end_time
            # "Last seen" tracks being online, not playing, so only roll it
            # back if it was set by the deleted session ending. If it is
            # well past that session's end, the player was seen online
            # since (e.g. on the dashboard), and that's still true.
            last_seen = _safe_parse_datetime(self._last_online_valid_timestamp)
            deleted_end = _safe_parse_datetime(deleted_entry.get("end_time"))
            slack = self._active_settings.get("GRACE_PERIOD_SECONDS", 180) + 60
            if (
                last_seen is None
                or deleted_end is None
                or last_seen.timestamp() <= deleted_end.timestamp() + slack
            ):
                self._last_online_valid_timestamp = end_time

        self._cached_game_hero = entry.get("hero_art_url")
        self._cached_game_cover = entry.get("cover_art_url")
        self._cached_game_color = entry.get("game_dominant_color")
        self._cached_game_logo = None
        self._cached_game_icon = None

        self._attr_extra_state_attributes["secondary"] = self._last_seen_secondary()

    async def _refetch_fallback_art(self, entry):
        """Fill in the art _fall_back_to_session couldn't take from the
        session entry. Art the entry did carry is kept as is, since it's
        what was on show when that session was played."""
        game = entry.get("game")
        if not game:
            return
        try:
            fetched = await utils.fetch_game_assets(self.hass, game)
        except Exception as e:
            _LOGGER.error(
                "Gaming Status: artwork fetch failed for fallback session %r: %s",
                game,
                e,
            )
            return
        # A game may have started, or another delete may have moved the
        # fallback on, while the fetch was running.
        if not fetched or self._current_game or self._last_played_game != game:
            return

        changed = False
        for attr, key in (
            ("_cached_game_cover", "grid"),
            ("_cached_game_hero", "hero"),
            ("_cached_game_logo", "logo"),
            ("_cached_game_icon", "icon"),
        ):
            if not getattr(self, attr) and fetched.get(key):
                setattr(self, attr, fetched[key])
                changed = True
        if changed:
            self._write_common_attributes()
            self._store.async_delay_save(self._get_store_data, 5.0)
            self.async_write_ha_state()

    async def async_add_session(
        self,
        game,
        start_time,
        end_time,
        hero_art_url=None,
        game_dominant_color=None,
        cover_art_url=None,
    ):
        """Manually insert a completed session into this sensor's history --
        the mirror image of async_delete_session. Credits the exact same
        buckets that method debits: recent_sessions, weekly/all-time totals,
        play_history (today's live buckets, an existing archived day, or a
        freshly-synthesized one), and longest-session records. If the caller
        doesn't already have art to pass through (e.g. reassign_session,
        which carries over the original session's real art), a best-effort
        SteamGridDB lookup is attempted here since utils.fetch_game_assets is
        self-contained and safe to call outside the live tracking flow --
        unlike dominant-color extraction, which needs a locally-cached image
        file and isn't worth reproducing for a one-off manual entry, so
        game_dominant_color stays None unless explicitly passed in. Returns
        whether the times made sense, so it was added."""
        clean_title = _format_game_name_for_display(get_base_game_name(game))
        start_dt = _safe_parse_datetime(start_time)
        end_dt = _safe_parse_datetime(end_time)
        if not start_dt or not end_dt or end_dt <= start_dt:
            _LOGGER.warning(
                "Gaming Status: add_session got an invalid time range (%r -> %r) for %r on %s",
                start_time,
                end_time,
                game,
                self.entity_id,
            )
            return False

        if hero_art_url is None or cover_art_url is None:
            try:
                fetched = await utils.fetch_game_assets(self.hass, clean_title)
                # Matches organic sessions exactly: hero_art_url only ever
                # holds the "hero" (wide) asset, never "grid" (cover-style,
                # different aspect ratio) as a substitute.
                if hero_art_url is None:
                    hero_art_url = fetched.get("hero")
                if cover_art_url is None:
                    cover_art_url = fetched.get("grid")
            except Exception as e:
                _LOGGER.error(
                    "Gaming Status: artwork fetch failed for manually-added session %r: %s",
                    clean_title,
                    e,
                )

        local_start = dt_util.as_local(start_dt)
        local_end = dt_util.as_local(end_dt)
        secs = int(_elapsed_seconds(local_start, local_end))
        date_str = local_start.strftime("%Y-%m-%d")

        # recent_sessions is newest-first, and an added session can be older
        # than the ones already there.
        position = next(
            (
                i
                for i, session in enumerate(self._recent_sessions)
                if (started := _safe_parse_datetime(session.get("start_time")))
                and started <= start_dt
            ),
            len(self._recent_sessions),
        )
        self._recent_sessions.insert(
            position,
            {
                "game": clean_title,
                "platform": self._platform_label(clean_title, fallback_to_last=False),
                "platform_key": self._platform_key_for(
                    clean_title, fallback_to_last=False
                ),
                "gamertag": self._gamertag_for(clean_title),
                "duration_seconds": secs,
                "date": date_str,
                "start_time": local_start.isoformat(),
                "end_time": local_end.isoformat(),
                "hero_art_url": hero_art_url,
                "cover_art_url": cover_art_url,
                "game_dominant_color": game_dominant_color,
            },
        )
        self._archive_sessions(self._recent_sessions[position : position + 1])
        if len(self._recent_sessions) > MAX_RECENT_SESSIONS:
            del self._recent_sessions[MAX_RECENT_SESSIONS:]

        self._all_time_session_count = getattr(self, "_all_time_session_count", 0) + 1

        # All-time total is never pruned, so it's credited regardless of date --
        # find an existing (possibly differently-cased/spelled) bucket to merge
        # into, same fuzzy lookup async_delete_session uses, falling back to
        # this normalized title as a brand-new key if none matches.
        match_key = next(
            (
                k
                for k in self._all_time_game_seconds
                if self._game_name_matches(k, clean_title)
            ),
            clean_title,
        )
        self._all_time_game_seconds[match_key] = (
            self._all_time_game_seconds.get(match_key, 0) + secs
        )

        if date_str == self._last_reset_date:
            # Today's still-live per-game breakdown + daily/weekly totals.
            match_key = next(
                (
                    k
                    for k in self._weekly_game_breakdown
                    if self._game_name_matches(k, clean_title)
                ),
                clean_title,
            )
            self._weekly_game_breakdown[match_key] = (
                self._weekly_game_breakdown.get(match_key, 0) + secs
            )
            self._daily_play_time = int((self._daily_play_time or 0) + secs)
            self._weekly_play_time = int((self._weekly_play_time or 0) + secs)
            if secs > self._longest_session_details.get("duration", 0):
                self._longest_session_details = {"game": clean_title, "duration": secs}
        elif date_str in self._play_history and isinstance(
            self._play_history[date_str], dict
        ):
            day_data = self._play_history[date_str]
            gb = day_data.setdefault("game_breakdown", {})
            match_key = next(
                (k for k in gb if self._game_name_matches(k, clean_title)), clean_title
            )
            gb[match_key] = gb.get(match_key, 0) + secs
            day_data["total_seconds"] = day_data.get("total_seconds", 0) + secs
            # weekly_play_time accumulates across the whole current week
            # independent of the daily reset, so an archived-but-still-
            # this-week day must also be credited here.
            if _day_week_key(date_str) == self._last_weekly_reset:
                self._weekly_play_time = int((self._weekly_play_time or 0) + secs)
            hist_longest = day_data.get("longest_session") or {}
            if secs > hist_longest.get("duration", 0):
                day_data["longest_session"] = {"game": clean_title, "duration": secs}
        else:
            # No existing archived entry for this date at all -- synthesize a
            # fresh one in the same shape organic daily-reset archiving uses.
            week_str = _week_key(local_start.date())
            self._play_history[date_str] = {
                "total_seconds": secs,
                "game_breakdown": {clean_title: secs},
                "longest_session": {"game": clean_title, "duration": secs},
                "week_str": week_str,
            }
            if week_str == self._last_weekly_reset:
                self._weekly_play_time = int((self._weekly_play_time or 0) + secs)

        # Only advance last_played_game/last_online_valid_timestamp if this
        # session is chronologically the most recent thing tracked -- a
        # backfilled OLDER session shouldn't override what's already
        # correctly showing as "last played."
        current_last_ts = (
            _safe_parse_datetime(self._last_online_valid_timestamp)
            if self._last_online_valid_timestamp
            else None
        )
        if not current_last_ts or local_end > current_last_ts:
            self._last_played_game = clean_title
            self._last_online_valid_timestamp = local_end.isoformat()
            self._last_session_play_time = secs

        self._mark_history_changed()
        self._write_common_attributes()
        await self._store.async_save(self._get_store_data())
        self.async_write_ha_state()
        return True

    async def async_added_to_hass(self):
        await super().async_added_to_hass()

        # --- DYNAMIC DEVICE REGISTRY DISCOVERY ---
        registry = er.async_get(self.hass)
        entry = registry.async_get(self._source_entity_id)
        if entry and entry.device_id:
            device_entries = er.async_entries_for_device(registry, entry.device_id)
            for e in device_entries:
                if e.domain == "image":
                    # Explicitly hunt for the correct image type based on the platform!
                    if (self._gaming_type == "xbox" and "gamerpic" in e.entity_id) or (
                        self._gaming_type == "playstation" and "avatar" in e.entity_id
                    ):
                        self._avatar_entity_id = e.entity_id
                elif (
                    e.domain == "sensor"
                    and self._gaming_type == "xbox"
                    and getattr(e, "translation_key", None) == "now_playing"
                ):
                    self._xbox_now_playing_entity_id = e.entity_id
                elif (
                    e.domain == "sensor"
                    and self._gaming_type == "xbox"
                    and getattr(e, "translation_key", None) == "last_online"
                ):
                    self._xbox_last_online_entity_id = e.entity_id
                elif (
                    e.domain == "sensor"
                    and self._gaming_type == "steam"
                    and e.platform == HA_STEAM_ONLINE_DOMAIN
                    and e.entity_id != self._source_entity_id
                ):
                    # Each Steam account (the user's own or a friend
                    # subentry) is its own device, so these are always the
                    # tracked player's.
                    steam_tk = getattr(e, "translation_key", None)
                    if steam_tk == "now_playing":
                        self._steam_now_playing_entity_id = e.entity_id
                    elif steam_tk == "last_online":
                        self._steam_last_online_entity_id = e.entity_id

        # --- NATIVE ENRICHMENT CREDENTIAL/ID RESOLUTION ---
        # Reuses whatever's already configured on the owning steam_online/
        # playstation_network/xbox config entry -- see utils.resolve_*
        # (shared with the library-scan subsystem, which needs the identical
        # entity-registry -> config-entry walk). Falls back to the manual
        # Advanced Settings override for steam/psn if no owning entry is found.
        #
        # Gated per-platform on whichever toggle(s) actually need the
        # credential: Steam ratings need no credential at all (public store
        # API), so only achievement tracking triggers resolution for that
        # platform. PSN ratings DO need the resolved npsso/account_id (to
        # call get_presence()/title concepts), and Xbox ratings now also need
        # the resolved client/xuid (for the catalog content-rating lookup in
        # _fetch_native_rating's xbox branch, alongside the free sibling-
        # entity min_age read that needs no credential), so both resolve if
        # either toggle is on.
        await self._async_resolve_credentials()

        stored_data = await self._store.async_load()
        if stored_data:
            self._play_history = stored_data.get("history", {})
            self._recent_sessions = stored_data.get("recent_sessions", [])
            self._recent_achievements = stored_data.get("recent_achievements", [])
            backups = stored_data.get("backups", {})
            self._backup_last_session_time = backups.get("backup_last_session_time", 0)
            self._backup_last_online_timestamp = backups.get(
                "backup_last_online_timestamp"
            )
            self._backup_last_played_game = backups.get("backup_last_played_game")
            self._backup_last_game_stopped_timestamp = backups.get(
                "backup_last_game_stopped_timestamp"
            )
            internal = stored_data.get("internal_state", {})
            temp_off = internal.get("temp_offline_start")
            self._temp_offline_start = (
                _safe_parse_datetime(temp_off) if temp_off else None
            )
            self._daily_play_time_yesterday = int(
                internal.get("daily_play_time_yesterday", 0)
            )
            self._last_reset_date = internal.get("last_reset_date")
            self._last_weekly_reset = _migrate_week_key(
                internal.get("last_weekly_reset")
            )
            self._last_session_play_time = int(
                internal.get("last_session_play_time", 0)
            )
            self._deleted_last_seen_game = internal.get("deleted_last_seen_game")
            self._xbox_play_proof = internal.get("xbox_play_proof")
            self._xbox_device = internal.get("xbox_device")
            self._weekly_game_breakdown = internal.get("weekly_game_breakdown", {})
            self._calendar_weekly_breakdown_last_week = internal.get(
                "calendar_weekly_breakdown_last_week", {}
            )
            _LOGGER.debug(
                "Gaming Status: %s -- restore: calendar_weekly_breakdown_last_week "
                "from store=%r, last_weekly_reset=%r, play_history dates=%r",
                self.entity_id,
                self._calendar_weekly_breakdown_last_week,
                self._last_weekly_reset,
                sorted(self._play_history.keys()),
            )
            if (
                not self._calendar_weekly_breakdown_last_week
                and self._last_weekly_reset
            ):
                # One-time backfill for a sensor whose Store predates this
                # field -- reconstructs the most recently completed
                # calendar week from whatever play_history still retains,
                # so the weekly report's per-game list works right away
                # instead of staying empty until the next real week
                # rollover naturally populates it. Best-effort: if play_
                # history's 8-day retention has already dropped part of
                # that week by the time this runs, the reconstruction is
                # simply incomplete for those early days -- no worse than
                # not having it at all, and it's overwritten for real at
                # the next actual rollover regardless. Gated on
                # _last_weekly_reset already being set so a brand-new
                # player with no history yet doesn't get a pointless empty
                # computation.
                today = dt_util.as_local(dt_util.now()).date()
                this_week_start = today - timedelta(days=(today.weekday() + 1) % 7)
                outgoing_week_start = this_week_start - timedelta(days=7)
                self._calendar_weekly_breakdown_last_week = (
                    self._breakdown_for_date_range(outgoing_week_start, this_week_start)
                )
                _LOGGER.debug(
                    "Gaming Status: %s -- backfill ran: today=%s, "
                    "range=[%s, %s), result=%r",
                    self.entity_id,
                    today,
                    outgoing_week_start,
                    this_week_start,
                    self._calendar_weekly_breakdown_last_week,
                )
            else:
                _LOGGER.debug(
                    "Gaming Status: %s -- backfill skipped (already populated, "
                    "or _last_weekly_reset is falsy)",
                    self.entity_id,
                )
            self._longest_session_details = internal.get(
                "longest_session_details", {"game": None, "duration": 0}
            )
            self._session_ticks_persistent = internal.get("session_ticks", {})
            self._active_elsewhere_blocked_seconds = internal.get("blocked_seconds", {})
            # Absent for a Store written before per-day tracking existed --
            # the close-time reconciliation falls back to a wall-clock split
            # when these are empty, so an in-flight session survives the
            # upgrade without needing a migration.
            self._session_ticks_by_day = internal.get("session_ticks_by_day", {})
            self._active_elsewhere_blocked_by_day = internal.get(
                "blocked_seconds_by_day", {}
            )

            all_time = stored_data.get("all_time", {})
            self._all_time_game_seconds = all_time.get("game_seconds", {})
            if not isinstance(self._all_time_game_seconds, dict):
                self._all_time_game_seconds = {}
            self._all_time_session_count = int(all_time.get("session_count", 0) or 0)
            self._all_time_seeded = bool(all_time.get("seeded", False))

            # Restore live running tallies from JSON backup if RAM wipe occurs
            self._daily_play_time = int(internal.get("daily_play_time", 0))
            self._weekly_play_time = int(internal.get("weekly_play_time", 0))
            self._weekly_play_time_last_week = int(
                internal.get("weekly_play_time_last_week", 0)
            )

            self._cached_game_cover = stored_data.get("cached_game_cover")
            self._cached_game_hero = stored_data.get("game_hero_art")
            self._cached_game_logo = stored_data.get("game_logo_art")
            self._cached_game_icon = stored_data.get("game_icon_art")
            self._cached_game_rating = stored_data.get("cached_game_rating")
            self._cached_achievements_earned = stored_data.get(
                "cached_achievements_earned"
            )
            self._cached_achievements_total = stored_data.get(
                "cached_achievements_total"
            )
            self._cached_achievements_source = stored_data.get(
                "cached_achievements_source"
            )
            self._cached_gamerscore_earned = stored_data.get("cached_gamerscore_earned")
            self._cached_gamerscore_total = stored_data.get("cached_gamerscore_total")
            self._cached_trophies_earned = stored_data.get("cached_trophies_earned")
            self._cached_trophies_total = stored_data.get("cached_trophies_total")
            self._cached_recent_unlocks = stored_data.get("cached_recent_unlocks") or []
            _raw_color = stored_data.get("game_dominant_color")
            if _raw_color and not re.match(r"^#[0-9A-Fa-f]{6}$", str(_raw_color)):
                _raw_color = None
            self._cached_game_color = _raw_color
            raw_color_history = stored_data.get("color_history_cache", {})
            self._color_history_cache = {}
            for k, v in raw_color_history.items():
                if (
                    isinstance(v, dict)
                    and "color" in v
                    and re.match(r"^#[0-9A-Fa-f]{6}$", str(v["color"]))
                ):
                    self._color_history_cache[k] = v
                elif isinstance(v, str) and re.match(r"^#[0-9A-Fa-f]{6}$", str(v)):
                    # Backwards compatibility for the old string-based cache
                    self._color_history_cache[k] = {"color": v, "timestamp": 0}
        else:
            self._play_history = {}
            self._recent_sessions = []
            self._recent_achievements = []
            self._color_history_cache = {}
            self._backup_last_session_time = 0
            self._backup_last_online_timestamp = None
            self._backup_last_played_game = None
            self._backup_last_game_stopped_timestamp = None
            self._deleted_last_seen_game = None
            self._temp_offline_start = None
            self._daily_play_time_yesterday = 0
            self._last_reset_date = None
            self._last_weekly_reset = None
            self._last_session_play_time = 0
            self._weekly_game_breakdown = {}
            self._longest_session_details = {"game": None, "duration": 0}
            self._all_time_game_seconds = {}
            self._all_time_session_count = 0
            self._all_time_seeded = False

        # --- TEMPORARY ONE-OFF MIGRATION -- SAFE TO DELETE THIS BLOCK ---
        # Re-cleans already-recorded recent_achievements "game" names that
        # predate _ingest_recent_unlocks's game-name-refresh fix. Existing
        # entries never got their "game" field retroactively cleaned by
        # normal re-ingestion (that only happens on NEW activity for that
        # title), so a game with nothing new since a title-cleanup rule
        # (trademark-symbol stripping, Title Overrides/Cleanups) was added
        # or changed stays stuck showing its original, uncleaned name
        # forever. Idempotent and cheap (only rewrites entries that
        # actually differ) -- once every existing installation has run
        # this at least once, it and this comment can be removed entirely.
        _migrated_any_achievement_name = False
        for _achievement_entry in self._recent_achievements:
            _cleaned_game_name = utils._format_game_name_for_display(
                _achievement_entry.get("game")
            )
            if _cleaned_game_name and _cleaned_game_name != _achievement_entry.get(
                "game"
            ):
                _achievement_entry["game"] = _cleaned_game_name
                _migrated_any_achievement_name = True
        if _migrated_any_achievement_name:
            self._store.async_delay_save(self._get_store_data, 5.0)
        # --- END TEMPORARY ONE-OFF MIGRATION ---

        # --- TEMPORARY ONE-OFF MIGRATION -- SAFE TO DELETE THIS BLOCK ---
        # Cleans up the fallout from a brief window where Xbox entries
        # carried a "console" field derived from title.devices -- since
        # removed (that field lists every device a title's ENTITLEMENT
        # covers, e.g. an Xbox Play Anywhere title lists both PC and
        # console for one purchase, not which device a given unlock
        # actually happened on -- unlike PSN's genuinely per-console
        # trophyTitlePlatform, which is kept). During that window, an old
        # entry (no "console" field at all) and a freshly re-ingested copy
        # of the SAME achievement (a real console value, not matching the
        # old entry's key) briefly produced duplicate rows, before
        # _ingest_recent_unlocks's legacy-entry fallback matching existed
        # to prevent it. Strips "console" from every Xbox entry, then
        # merges any now-identical duplicates (same normalized game +
        # achievement name + unlocked_at), keeping whichever copy has the
        # most fields already filled in. Idempotent -- once every existing
        # installation has run this at least once, it and this comment can
        # be removed entirely.
        _migrated_duplicates = False
        _xbox_label = PLATFORM_CONFIG.get("xbox", {}).get("name_suffix", "Xbox")
        for _achievement_entry in self._recent_achievements:
            if (
                _achievement_entry.get("platform") == _xbox_label
                and _achievement_entry.get("console") is not None
            ):
                _achievement_entry["console"] = None
                _migrated_duplicates = True

        _seen_by_dupe_key = {}
        _deduped_achievements = []
        for _achievement_entry in self._recent_achievements:
            _dupe_key = (
                _normalize_game_name(_achievement_entry.get("game")),
                _achievement_entry.get("name"),
                _achievement_entry.get("unlocked_at"),
            )
            _prior = _seen_by_dupe_key.get(_dupe_key)
            if _prior is None:
                _seen_by_dupe_key[_dupe_key] = _achievement_entry
                _deduped_achievements.append(_achievement_entry)
            else:
                for _field in (
                    "icon_url",
                    "description",
                    "tier",
                    "console",
                    "hero_art_url",
                    "game_dominant_color",
                ):
                    if not _prior.get(_field) and _achievement_entry.get(_field):
                        _prior[_field] = _achievement_entry.get(_field)
                _migrated_duplicates = True
        if _migrated_duplicates:
            self._recent_achievements = _deduped_achievements
            self._store.async_delay_save(self._get_store_data, 5.0)
        # --- END TEMPORARY ONE-OFF MIGRATION ---

        if not getattr(self, "_all_time_seeded", False):
            # One-time backfill for installs upgrading from before this feature
            # existed. play_history only ever holds ~8 days, so this is a
            # best-effort starting point, not a true reconstruction of
            # playtime that already aged out before now.
            for day_data in self._play_history.values():
                if isinstance(day_data, dict):
                    for game, secs in day_data.get("game_breakdown", {}).items():
                        if isinstance(secs, (int, float)):
                            self._all_time_game_seconds[game] = (
                                self._all_time_game_seconds.get(game, 0) + int(secs)
                            )
            for game, secs in self._weekly_game_breakdown.items():
                if isinstance(secs, (int, float)):
                    self._all_time_game_seconds[game] = self._all_time_game_seconds.get(
                        game, 0
                    ) + int(secs)
            if not self._all_time_session_count:
                self._all_time_session_count = len(self._recent_sessions)
            self._all_time_seeded = True
            self._store.async_delay_save(self._get_store_data, 5.0)

        self._cached_history_seconds = sum(
            day.get("total_seconds", day) if isinstance(day, dict) else day
            for day in self._play_history.values()
        )

        def _check_local_avatar(prefix):
            # Same-origin relative path -- see fetch_game_assets.
            base_url = ""
            safe_name = re.sub(
                r"[^a-z0-9_]", "", self._owner_name.lower().replace(" ", "_")
            )
            for ext in ["png", "jpg"]:
                file_name = f"{prefix}_{safe_name}_avatar.{ext}"
                if file_name in self._available_avatars:
                    return f"{base_url}/local/gaming_status/{file_name}"
            return None

        self._local_avatar_path = _check_local_avatar(self._gaming_type)
        # Used only when the platform supplies no avatar of its own.
        self._default_avatar_path = _check_local_avatar("default")

        last_state = await self.async_get_last_state()
        if self._active_settings["RESET_HISTORY"]:
            self._attr_native_value = "Offline"
            self._attr_extra_state_attributes = {}
            # Actually wipe the persisted playtime/session history -- the
            # option's own name/description always implied this, but it
            # previously only blanked the displayed attributes for one load
            # cycle; stored_data (just loaded above) had already repopulated
            # every one of these fields with the real history, so it must be
            # explicitly overridden here, not left to whatever stored_data
            # set. Deliberately does NOT touch _recent_achievements/
            # _cached_recent_unlocks -- achievement/trophy history has its
            # own separate, dedicated "Clear achievement/trophy history"
            # player option instead, so the two stay independently scoped.
            self._play_history = {}
            self._recent_sessions = []
            self._backup_last_session_time = 0
            self._backup_last_online_timestamp = None
            self._backup_last_played_game = None
            self._backup_last_game_stopped_timestamp = None
            self._deleted_last_seen_game = None
            self._temp_offline_start = None
            self._daily_play_time_yesterday = 0
            self._last_reset_date = None
            self._last_weekly_reset = None
            self._last_session_play_time = 0
            self._weekly_game_breakdown = {}
            self._longest_session_details = {"game": None, "duration": 0}
            self._session_ticks_persistent = {}
            self._active_elsewhere_blocked_seconds = {}
            self._session_ticks_by_day = {}
            self._active_elsewhere_blocked_by_day = {}
            self._all_time_game_seconds = {}
            self._all_time_session_count = 0
            self._daily_play_time = 0
            self._weekly_play_time = 0
            self._weekly_play_time_last_week = 0
            self._last_played_game = None
            # Immediate, awaited save (not the usual delayed save) -- same
            # reasoning as the achievements checkbox's own fix: the
            # self-reset write-back below triggers a config-entry reload of
            # its own, and a delayed save's timer would get cancelled by
            # that reload tearing this entity down before it ever fires,
            # silently discarding the wipe.
            await self._store.async_save(self._get_store_data())
            _LOGGER.warning(
                "Gaming Status: cleared play/session history for %s (%s) "
                "via 'Reset play history on restart'",
                self._owner_name,
                self._gaming_type,
            )
            # Self-reset the global "Reset play history on restart" toggle,
            # so it only ever applies once instead of wiping every future
            # restart -- same self-terminating idea as the per-player
            # "Clear achievement/trophy history" checkbox. Safe to skip the
            # elif last_state restoration branch here (unlike that
            # checkbox's own fix): this branch is a mutually exclusive
            # alternative to it, not something that runs before it, so
            # there's no later restoration step that could undo this write.
            # RESET_HISTORY is a single flat global option (not per-player),
            # and this same shared active_settings dict is seen by every
            # player's every platform sensor on this reload -- each one
            # harmlessly repeating this write converges on the same final
            # "off" value, just redundant extra writes, not a correctness
            # issue (same tradeoff already accepted for the achievements
            # checkbox, just fanned out across every tracked sensor here).
            if self._config_entry is not None:
                new_options = dict(self._config_entry.options)
                if new_options.get(OPT_RESET_HISTORY):
                    new_options[OPT_RESET_HISTORY] = False
                    self.hass.config_entries.async_update_entry(
                        self._config_entry, options=new_options
                    )
                    _LOGGER.warning(
                        "Gaming Status: 'Reset play history on restart' applied -- "
                        "switching the option back off automatically"
                    )
        elif last_state:
            self._attr_native_value = last_state.state
            attrs = last_state.attributes
            if self._gaming_type == "gsa":
                self._cached_launcher = attrs.get("launcher")
                self._cached_console = attrs.get("console")
                # Otherwise a restart while idle would fall back to the
                # idle payload's device name (see _get_platform_data).
                self._cached_gamertag = attrs.get("gamertag")
            elif self._gaming_type == "nintendo":
                self._cached_console = attrs.get("console")
            self._last_online_valid_timestamp = attrs.get("last_online_valid_timestamp")
            self._last_game_stopped_timestamp = attrs.get("last_game_stopped_timestamp")
            self._last_state_change_ts = last_state.last_changed
            restored_last_game = attrs.get("last_played_game")
            self._last_played_game = self._clean_restored_game_name(restored_last_game)

            if not getattr(self, "_cached_game_cover", None):
                self._cached_game_cover = attrs.get("cached_game_cover")
            if not getattr(self, "_cached_game_hero", None):
                self._cached_game_hero = attrs.get("game_hero_art")
            if not getattr(self, "_cached_game_logo", None):
                self._cached_game_logo = attrs.get("game_logo_art")
            if not getattr(self, "_cached_game_icon", None):
                self._cached_game_icon = attrs.get("game_icon_art")
            if not getattr(self, "_cached_game_rating", None):
                self._cached_game_rating = attrs.get("game_content_rating")
            if getattr(self, "_cached_achievements_earned", None) is None:
                self._cached_achievements_earned = attrs.get(
                    "current_game_achievements_earned"
                )
            if getattr(self, "_cached_achievements_total", None) is None:
                self._cached_achievements_total = attrs.get(
                    "current_game_achievements_total"
                )
            if not getattr(self, "_cached_achievements_source", None):
                self._cached_achievements_source = attrs.get("achievements_source")
            if getattr(self, "_cached_gamerscore_earned", None) is None:
                self._cached_gamerscore_earned = attrs.get(
                    "current_game_gamerscore_earned"
                )
            if getattr(self, "_cached_gamerscore_total", None) is None:
                self._cached_gamerscore_total = attrs.get(
                    "current_game_gamerscore_total"
                )
            if not getattr(self, "_cached_trophies_earned", None):
                _restored_trophies_earned = {
                    tier: attrs[f"current_game_trophies_{tier}"]
                    for tier in ("bronze", "silver", "gold", "platinum")
                    if f"current_game_trophies_{tier}" in attrs
                }
                if _restored_trophies_earned:
                    self._cached_trophies_earned = _restored_trophies_earned
            if not getattr(self, "_cached_trophies_total", None):
                _restored_trophies_total = {
                    tier: attrs[f"current_game_trophies_{tier}_total"]
                    for tier in ("bronze", "silver", "gold", "platinum")
                    if f"current_game_trophies_{tier}_total" in attrs
                }
                if _restored_trophies_total:
                    self._cached_trophies_total = _restored_trophies_total
            if not getattr(self, "_cached_recent_unlocks", None):
                self._cached_recent_unlocks = (
                    attrs.get("recent_unlocked_achievements")
                    or attrs.get("recent_unlocked_trophies")
                    or []
                )

            if not stored_data or "internal_state" not in stored_data:
                self._temp_offline_start = _safe_parse_datetime(
                    attrs.get("temp_offline_start")
                )
                self._last_session_play_time = int(
                    attrs.get("last_session_play_time") or 0
                )
                self._daily_play_time_yesterday = int(
                    float(attrs.get("daily_play_time_yesterday") or 0)
                )
                self._last_reset_date = attrs.get("last_reset_date")
                self._last_weekly_reset = attrs.get("last_weekly_reset")
                try:
                    self._daily_play_time = int(
                        float(attrs.get("daily_play_time") or 0)
                    )
                    self._weekly_play_time = int(
                        float(attrs.get("weekly_play_time") or 0)
                    )
                    self._weekly_play_time_last_week = int(
                        float(attrs.get("weekly_play_time_last_week") or 0)
                    )
                except (ValueError, TypeError):
                    self._daily_play_time = 0
                    self._weekly_play_time = 0
            if attrs.get("current_game") and attrs.get("play_start_time"):
                self._current_game = self._clean_restored_game_name(
                    attrs.get("current_game")
                )
                self._play_start_time = attrs.get("play_start_time")
            if self._attr_native_value and self._attr_native_value.lower() != "offline":
                is_stale = False
                last_ts = None
                if self._last_online_valid_timestamp:
                    last_ts = _safe_parse_datetime(self._last_online_valid_timestamp)
                    if last_ts:
                        now_dt = dt_util.now()
                        # Safeguard 1: Force identical timezone awareness
                        if last_ts.tzinfo is None:
                            last_ts = last_ts.replace(tzinfo=now_dt.tzinfo)
                        else:
                            last_ts = last_ts.astimezone(now_dt.tzinfo)

                        # Safeguard 2: Catch Raspberry Pi negative boot-clock drift
                        delta_seconds = _elapsed_seconds(last_ts, now_dt)
                        if delta_seconds < 0:
                            _LOGGER.warning(
                                "Negative time delta detected for %s. System clock may be out of sync.",
                                self.entity_id,
                            )
                            is_stale = False
                        elif (
                            delta_seconds
                            > self._active_settings["GRACE_PERIOD_SECONDS"]
                        ):
                            is_stale = True

                if (
                    self._gaming_type == "xbox"
                    and "last seen" in self._attr_native_value.lower()
                ) or is_stale:
                    self._attr_native_value = "Offline"
                    if self._current_game and self._play_start_time:
                        # Properly close out whatever session was in progress before
                        # this gap/restart instead of silently discarding it. Uses the
                        # last confirmed-online timestamp (not "now") as the end time,
                        # so the outage itself never gets counted as playtime -- this
                        # also sets _current_game/_play_start_time back to None.
                        self._handle_game_transition(None, explicit_end_time=last_ts)
                    else:
                        self._current_game = None
                        self._play_start_time = None
                else:
                    self._previous_state_online = True
            self._attr_extra_state_attributes = dict(attrs)
            self._attr_entity_picture = attrs.get("entity_picture")
            if (
                self._last_played_game
                and str(self._last_played_game).lower() == "offline"
            ):
                self._last_played_game = None
            if self._current_game and str(self._current_game).lower() == "offline":
                self._current_game = None
                self._play_start_time = None
                self._attr_native_value = "Offline"
            if self._current_game and _normalize_game_name(self._current_game) in (
                self._global_exclusions_lower | self._exclude_games
            ):
                # This game was added to the global or this player's own
                # exclusion list since the session started -- end it
                # immediately (crediting whatever time genuinely accrued
                # before the exclusion was added), instead of silently
                # continuing to track an app that should never count as a
                # game, until the player naturally switches away.
                self._handle_game_transition(None)
                self._attr_native_value = "Offline"
                self._attr_extra_state_attributes["current_game"] = None
            if self._last_game_stopped_timestamp:
                self._last_online_valid_timestamp = self._last_game_stopped_timestamp

        # Achievement Store Overrides also apply to unlocks recorded before
        # the line was added: relabel them once here (options changes reload
        # the integration, so this runs whenever the overrides change).
        if utils.ACHIEVEMENT_STORE_OVERRIDES and self._relabel_overridden_unlocks():
            self._store.async_delay_save(self._get_store_data, 5.0)

        if self._gaming_type == "steam":
            # Unlocks recorded before Steam icons were moved off its legacy
            # image host keep that URL -- an existing entry's icon is never
            # replaced -- so recently added icons stay broken. Rewrite them
            # once here; utils.steam_achievement_icon_url explains the hosts.
            if utils.repair_steam_achievement_icons(self._recent_achievements):
                self._store.async_delay_save(self._get_store_data, 5.0)
            utils.repair_steam_achievement_icons(self._cached_recent_unlocks)

        for zombie in ZOMBIE_ATTRIBUTES:
            if zombie in self._attr_extra_state_attributes:
                del self._attr_extra_state_attributes[zombie]
        for legacy_debug in [
            "debug_raw_source_state",
            "debug_time_ago",
            "debug_sync",
            "source_entity",
            "play_history",
            "code_version",
            "last_update_timestamp",
            "backup_last_session_time",
            "backup_last_online_timestamp",
            "backup_last_played_game",
            "backup_last_game_stopped_timestamp",
            "temp_offline_start",
            "daily_play_time_yesterday",
            "last_reset_date",
            "last_weekly_reset",
            "last_session_play_time",
            "daily_play_limit_minutes",
            "remaining_play_time_minutes",
        ]:
            if legacy_debug in self._attr_extra_state_attributes:
                del self._attr_extra_state_attributes[legacy_debug]

        if self._clear_achievements_requested:
            # Must run AFTER the RestoreEntity block above, not before it --
            # that block (a) unconditionally overwrites the whole
            # _attr_extra_state_attributes dict with the last-known-state
            # snapshot (line ~2843's `dict(attrs)`), and (b) re-populates
            # _cached_recent_unlocks from that same stale snapshot whenever
            # it's falsy (`if not getattr(self, "_cached_recent_unlocks", ...)`
            # -- an empty list IS falsy), silently re-importing the exact
            # data this is supposed to wipe. Running this block last means
            # nothing downstream in this method can undo it.
            self._recent_achievements = []
            self._cached_recent_unlocks = []
            self._attr_extra_state_attributes["recent_achievements"] = []
            if self._gaming_type in ("xbox", "steam"):
                self._attr_extra_state_attributes["recent_unlocked_achievements"] = []
            elif self._gaming_type == "playstation":
                self._attr_extra_state_attributes["recent_unlocked_trophies"] = []
            # Immediate, awaited save (not the usual delayed save) -- the
            # flag-reset below triggers a config-entry reload of its own,
            # and a delayed save's timer would get cancelled by that reload
            # tearing this entity down before it ever fires, silently
            # discarding the wipe.
            await self._store.async_save(self._get_store_data())
            archive = get_archive(self.hass)
            if archive is not None:
                await archive.async_clear_achievements(
                    safe_owner_slug(self._owner_name)
                )
            _LOGGER.warning(
                "Gaming Status: cleared achievement/trophy history for %s (%s) "
                "via the 'Clear achievement/trophy history' player option",
                self._owner_name,
                self._gaming_type,
            )
            # Self-reset the checkbox that requested this, so it only ever
            # fires once instead of wiping every future achievement too.
            # Done here (immediately after the save completes), not from
            # async_setup_entry after constructing every sensor, since
            # async_add_entities there doesn't wait for async_added_to_hass
            # to actually finish -- that ordering could flip the flag back
            # off before this wipe ever ran. A player with 2-3 tracked
            # platforms may harmlessly repeat this write once per platform
            # (each converges on the same final "off" value, just a few
            # redundant reloads, not a correctness issue).
            if self._config_entry is not None:
                current_players = _load_opt_json(
                    self._config_entry.options, OPT_PLAYERS, {}
                )
                player_entry = current_players.get(self._owner_name)
                if isinstance(player_entry, dict) and player_entry.get(
                    "clear_achievements"
                ):
                    player_entry["clear_achievements"] = False
                    new_options = dict(self._config_entry.options)
                    new_options[OPT_PLAYERS] = json.dumps(current_players)
                    self.hass.config_entries.async_update_entry(
                        self._config_entry, options=new_options
                    )

        # Seeds the long-term history on the first start with it, and adds
        # anything a crash kept out of it.
        self._archive_sessions(self._recent_sessions)
        self._archive_achievements(self._recent_achievements)

        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._update_play_time, timedelta(seconds=30)
            )
        )
        # This class has no async_will_remove_from_hass, so teardown goes
        # through async_on_remove like everything else here. Cancels whatever
        # pending-confirmation one-shot happens to be armed at the time.
        self.async_on_remove(self._cancel_pending_recheck)
        self.async_on_remove(self._cancel_unlock_publish)
        self.async_on_remove(self._async_ubisoft_removed)

        if self._gaming_type == "discord":
            self.async_on_remove(
                self.hass.bus.async_listen(
                    f"gaming_status_discord_{self._source_entity_id}",
                    self._async_discord_update,
                )
            )
        else:
            source_state = self._current_source_state()
            if source_state:
                await self._try_force_sync(source_state)

            entities_to_watch = list(self._source_entity_ids)
            if self._avatar_entity_id:
                entities_to_watch.append(self._avatar_entity_id)
            if self._gaming_type == "playstation" and self._ps3_entity_id:
                # Unlike the Xbox now_playing sibling (same device, tends to
                # update in tandem with its primary source), a PS3 media_player
                # is a fully independent entity -- watch it explicitly so its
                # own state changes trigger an update promptly, rather than
                # only being read reactively whenever the primary source
                # happens to fire.
                entities_to_watch.append(self._ps3_entity_id)

            # Fallback: track avatar image entity if device lookup didn't find it.
            # Use translation_key to strip the (possibly translated) suffix from the
            # source entity ID so the gamertag prefix is extracted correctly in any locale.
            if self._gaming_type == "playstation" and not self._avatar_entity_id:
                try:
                    reg_entry = er.async_get(self.hass).async_get(
                        self._source_entity_id
                    )
                    tk = (
                        getattr(reg_entry, "translation_key", None)
                        if reg_entry
                        else None
                    )
                    object_id = self._source_entity_id.split(".")[1]
                    suffix = f"_{tk}" if tk else "_now_playing"
                    if object_id.endswith(suffix):
                        gamertag = object_id[: -len(suffix)]
                        entities_to_watch.append(f"image.{gamertag}_avatar")
                    elif object_id.endswith("_now_playing"):
                        gamertag = object_id[: -len("_now_playing")]
                        entities_to_watch.append(f"image.{gamertag}_avatar")
                except Exception:
                    pass
            elif self._gaming_type == "xbox" and not self._avatar_entity_id:
                try:
                    gamertag = _get_gamertag_from_entity(self._source_entity_id, "xbox")
                    if gamertag:
                        safe_tag = gamertag.lower().replace(" ", "_")
                        image_entity = f"image.{safe_tag}_gamerpic"
                        entities_to_watch.append(image_entity)
                except Exception:
                    pass

            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, entities_to_watch, self._async_state_changed
                )
            )
            if self._xbox_last_online_entity_id:
                # Separate listener, not entities_to_watch: a new Last online
                # time can only prove the session, never change it.
                self.async_on_remove(
                    async_track_state_change_event(
                        self.hass,
                        [self._xbox_last_online_entity_id],
                        self._async_xbox_last_online_changed,
                    )
                )
            if self._steam_now_playing_entity_id:
                # Separate listener, not entities_to_watch: it ignores every
                # change while the account sensor still has its deprecated
                # "game" attribute -- see _async_steam_now_playing_changed.
                self.async_on_remove(
                    async_track_state_change_event(
                        self.hass,
                        [self._steam_now_playing_entity_id],
                        self._async_steam_now_playing_changed,
                    )
                )
            # In the background: for anyone mid-game this fetches artwork,
            # ratings and Steam data, and Home Assistant's startup (and every
            # reload after saving options) waited for all of it. Tied to the
            # config entry when there is one, so an unload cancels it.
            first_sync = self._trigger_source_update(force=True)
            name = f"{DOMAIN}_first_sync_{self.entity_id}"
            if self._config_entry is not None:
                self._config_entry.async_create_background_task(
                    self.hass, first_sync, name
                )
            else:
                self.hass.async_create_background_task(first_sync, name)

    async def _async_verify_artwork(self):
        """Restore this session's artwork if its local cache files vanished."""
        try:
            entry = {
                "grid": self._cached_game_cover,
                "hero": self._cached_game_hero,
                "logo": self._cached_game_logo,
                "icon": self._cached_game_icon,
            }
            cache_dir = Path(self.hass.config.path("www/gaming_status_cache"))
            if await self.hass.async_add_executor_job(
                utils._local_cache_files_exist, entry, cache_dir
            ):
                return
            _LOGGER.debug(
                "Artwork files for %s missing from cache; re-fetching",
                self._current_game,
            )
            # fetch_game_assets notices the missing files itself and
            # re-downloads; re-running the pipeline publishes the new URLs.
            self._cover_fetch_attempted = False
            await self._trigger_source_update()
        except Exception as e:
            _LOGGER.debug("Artwork verification failed: %s", e)
        finally:
            self._art_verify_pending = False

    def _current_source_state(self):
        """The source state the session logic runs on: the primary's for
        every platform, or for a Gaming Status Agent tracker fed by several
        computers, the one select_gsa_source picks."""
        if self._gaming_type != "gsa" or len(self._source_entity_ids) <= 1:
            return self.hass.states.get(self._source_entity_id)
        states = {eid: self.hass.states.get(eid) for eid in self._source_entity_ids}
        chosen = select_gsa_source(states, self._source_entity_ids, self._active_source)
        if chosen != self._active_source:
            _LOGGER.debug(
                "Gaming Status: %s GSA now following %s", self._owner_name, chosen
            )
            self._active_source = chosen
        return states.get(chosen)

    def _gsa_ubisoft_topic(self, platform_data):
        """The Ubisoft feed topic to follow. Only the Windows Agent publishes
        one, so with several computers it comes from whichever Agent sensor
        advertises it, not from the one currently feeding the tracker --
        otherwise playing on a Steam Deck would detach the PC's Ubisoft
        feed."""
        if len(self._source_entity_ids) <= 1:
            return platform_data.get("ubisoft_topic")
        for eid in self._source_entity_ids:
            state = self.hass.states.get(eid)
            if state is not None:
                topic = _agent_attr(state.attributes, GSA_ATTR_UBISOFT_TOPIC)
                if topic:
                    return topic
        return None

    async def _trigger_source_update(self, force=False):
        if self._gaming_type == "discord":
            return
        source = self._current_source_state()
        if source:
            await self._unified_update(
                source.state, source.attributes, force_update=force
            )

    async def _try_force_sync(self, source_state):
        if self._last_online_valid_timestamp:
            return
        s_ts = None
        if self._gaming_type == "steam":
            s_ts = source_state.attributes.get(
                "last_logoff"
            ) or source_state.attributes.get("last_online")
            # Deprecated attribute gone (HA 2027.2+): steam_online's own Last
            # online sensor holds the same timestamp.
            if (
                not s_ts
                and "last_online" not in source_state.attributes
                and self._steam_last_online_entity_id
            ):
                last_online = self.hass.states.get(self._steam_last_online_entity_id)
                if last_online and str(last_online.state).lower() not in (
                    "unknown",
                    "unavailable",
                    "none",
                    "",
                ):
                    s_ts = last_online.state
        elif self._gaming_type == "xbox":
            s_ts = source_state.attributes.get(
                "last_seen"
            ) or source_state.attributes.get("timestamp")
            if not s_ts:
                s_ts = _parse_relative_time_from_status(source_state.state)
        if s_ts:
            try:
                s_dt = _safe_parse_datetime(s_ts)
                if not s_dt:
                    raise ValueError("Failed to parse")
                self._last_online_valid_timestamp = s_dt.isoformat()
                self._last_game_stopped_timestamp = s_dt.isoformat()
            except Exception:
                pass
        if not self._attr_extra_state_attributes:
            self._attr_extra_state_attributes = {}

    @callback
    def _async_xbox_last_online_changed(self, _event):
        self._note_xbox_play_proof()

    @callback
    def _async_state_changed(self, event):
        new_state = event.data.get("new_state")
        if new_state is not None and new_state.entity_id == self._source_entity_id:
            self._note_xbox_play_proof(new_state.state)
        self.hass.async_create_task(self._trigger_source_update())

    @callback
    def _async_discord_update(self, event):
        # A genuinely NEW piece of information from Discord's gateway --
        # recorded here (not inside _get_platform_data, which re-evaluates
        # the same cached state on every poll cycle) so the "discord" branch
        # can tell a fresh event apart from a stale one still describing an
        # already-ended console session.
        #
        # Only advance the timestamp on a genuine SUBSTANCE change (the
        # reported game/app_id actually different from last time) --
        # Discord's gateway can re-fire on_presence_update/on_member_update
        # for reasons unrelated to the activity itself (e.g. an idle/status
        # change bundled alongside an unchanged "still playing X"), and
        # every one of those would otherwise look "just now" relative to
        # any past console-active timestamp, defeating this check entirely.
        data = event.data
        state = data["state"]
        reported_key = (state, data["app_id"])
        if reported_key != self._discord_last_reported_key:
            self._discord_last_reported_key = reported_key
            self._discord_last_event_at = dt_util.now()
        attrs = {
            "application_id": data["app_id"],
            "discord_data": {
                "discord_user": {"id": data["user_id"], "avatar": None},
                "display_name": data.get("display_name"),
            },
            "entity_picture": data["avatar_url"],
        }
        self._discord_last_event = (state, attrs)
        self.hass.async_create_task(self._unified_update(state, attrs))

    async def _async_resolve_credentials(self):
        """Read this platform's login from its official integration, if a
        setting that needs it is on."""
        if self._gaming_type == "steam" and self._achievement_tracking_enabled:
            (
                self._steam_api_key,
                self._steam_id64,
                self._steam_confirmed_owner,
            ) = utils.resolve_steam_credentials(self.hass, self._source_entity_id)
        elif self._gaming_type == "playstation" and (
            utils.ENABLE_NATIVE_RATINGS or self._achievement_tracking_enabled
        ):
            self._psn_npsso, self._psn_account_id = utils.resolve_psn_credentials(
                self.hass, self._source_entity_id
            )
        elif self._gaming_type == "xbox" and (
            utils.ENABLE_NATIVE_RATINGS or self._achievement_tracking_enabled
        ):
            # The session reads the entry's current token itself, so only a
            # different entry (the integration removed or added again) needs
            # a new one. The entry changes hourly, as its token is renewed.
            _, owner, _ = utils.resolve_owning_config_entry(
                self.hass, self._source_entity_id
            )
            if owner is not None and owner is self._xbox_config_entry:
                return
            (
                self._xbox_config_entry,
                self._xbox_oauth_session,
                self._xbox_xuid,
            ) = await utils.resolve_xbox_entry_and_session(
                self.hass, self._source_entity_id
            )

    @callback
    def async_source_login_changed(self):
        """The official integration's config entry changed: use its login as
        it is now. Runs right away except for any wait Xbox needs."""
        self.hass.async_create_task(
            self._async_resolve_credentials(),
            f"gaming_status_credentials_{self.entity_id}",
        )

    def _xbox_should_take_over(self):
        """Whether Xbox still names a game that Discord or the Agent has
        stopped tracking, on a player whose PC trackers come first. Xbox only
        looks at its siblings when its own status changes, and a steady
        status never does while the game goes on."""
        if (
            self._gaming_type != "xbox"
            or not self._pc_over_xbox
            or self._current_game
            or self._pending_first_seen is not None
            or not self._xbox_now_playing_entity_id
        ):
            return False
        playing = self.hass.states.get(self._xbox_now_playing_entity_id)
        return (
            playing is not None
            and str(playing.state).lower()
            not in ("unknown", "unavailable", "none", "", "offline")
            and not self._is_game_active_elsewhere(playing.state)
        )

    def _discord_should_take_over(self):
        """Whether Xbox is tracking a PC game that Discord also reports, on a
        player whose Discord comes first for those. Discord only looks at its
        siblings when it reports something, and it reports a game once: if
        Xbox hadn't said yet that the game is on a PC, Discord stepped aside
        and nothing else would make it look again."""
        if (
            self._gaming_type != "discord"
            or not self._pc_over_xbox
            or self._current_game
        ):
            return False
        game = self._reported_pc_game()
        xbox = self._sibling_sensor("xbox") if game else None
        return (
            xbox is not None
            and self._is_same_game(xbox._current_game, game)
            and self._xbox_plays_on_pc(game)
        )

    async def _replay_discord_event(self):
        """Re-run the last Discord event through _unified_update.

        Discord has no state entity to re-read, so _trigger_source_update
        does nothing for it. A grace period is only ever finished by the
        NEXT event, though, and Discord can go silent right after the one
        that started it -- a PC shut down mid-game sends a single "Offline"
        presence and nothing more until the player is back. Without this
        the session sat in "Paused (Grace Period)" indefinitely, still
        showing the game.

        Replaying is accurate: any event reporting a playable game would
        already have cleared the grace period, so the last event is by
        definition the "not playing" report that opened it.
        """
        if self._discord_last_event is None:
            return
        state, attrs = self._discord_last_event
        await self._unified_update(state, attrs)

    async def _async_fetch_epic_achievements(self, game_name_normalized):
        """Fetch the current Epic game's achievements from the player's public
        profile into the current-game caches. Returns True when fresh data
        was stored (the game is still the one being played). Matching uses
        the Agent's sandboxId when it sends one, else the game's title -- a
        game with nothing unlocked yet isn't on the profile, so it only
        starts matching after its first unlock (each recheck tries again)."""
        result = await utils.fetch_epic_achievements(
            self.hass,
            self._epic_account_id,
            self._epic_query_title or self._current_game,
            sandbox_id=self._cached_epic_sandbox_id,
        )
        if (
            not result
            or _normalize_game_name(self._current_game) != game_name_normalized
        ):
            return False
        self._cached_achievements_earned = result.get("earned")
        self._cached_achievements_total = result.get("total")
        self._cached_achievements_source = "epic"
        self._cached_recent_unlocks = result.get("recent_unlocks") or []
        self._archive_unlocks(result.get("all_unlocks"), self._current_game)
        return True

    async def _async_fetch_gog_achievements(self, game_name_normalized):
        """Fetch the current GOG game's achievements from the player's public
        profile into the current-game caches. Returns True when fresh data
        was stored (the game is still the one being played). Matching uses
        the Agent's GOG game ID when it sends one, else the game's title
        against every game the profile owns."""
        result = await utils.fetch_gog_achievements(
            self.hass,
            self._gog_username,
            self._gog_query_title or self._current_game,
            game_id=self._cached_gog_game_id,
        )
        if (
            not result
            or _normalize_game_name(self._current_game) != game_name_normalized
        ):
            return False
        self._cached_achievements_earned = result.get("earned")
        self._cached_achievements_total = result.get("total")
        self._cached_achievements_source = "gog"
        self._cached_recent_unlocks = result.get("recent_unlocks") or []
        self._archive_unlocks(result.get("all_unlocks"), self._current_game)
        return True

    @callback
    async def _recheck_achievements(self):
        """Periodic mid-session recheck for newly-earned achievements/
        trophies on all three platforms (Xbox's own gamerscore is refreshed
        more cheaply every _unified_update via a sibling entity's own
        attribute, but its detailed recent-unlocks list -- like Steam's and
        PSN's -- is otherwise only ever fetched once per game transition,
        so it needs this same periodic recheck to feed recent_achievements
        mid-session). Dispatched via hass.async_create_task from the
        synchronous _update_play_time tick, same non-blocking shape as the
        existing _trigger_source_update pattern there -- never delays/
        blocks the core play-time tick that scheduled it."""
        try:
            game_name_display = self._current_game
            if not game_name_display:
                return
            game_name_normalized = _normalize_game_name(game_name_display)
            if (
                self._gaming_type == "steam"
                and self._steam_api_key
                and self._steam_id64
                and self._cached_steam_appid
            ):
                # A confirmed non-owner Steam account will 401/403 on every
                # single fetch, permanently -- never a real "earned" number,
                # so skip the call entirely and record it as unknown rather
                # than a misleading 0. See utils.resolve_steam_credentials'
                # is_confirmed_owner docstring.
                treat_as_restricted = (
                    self._multi_steam_account_household
                    and self._steam_confirmed_owner is False
                )
                result = await utils.fetch_steam_achievements(
                    self.hass,
                    self._steam_id64,
                    self._steam_api_key,
                    self._cached_steam_appid,
                    skip_earned=treat_as_restricted,
                )
                if (
                    result
                    and _normalize_game_name(self._current_game) == game_name_normalized
                ):
                    self._cached_achievements_earned = result.get("earned")
                    self._cached_achievements_total = result.get("total")
                    self._cached_achievements_source = "steam"
                    self._cached_recent_unlocks = result.get("recent_unlocks") or []
                    self._ingest_recent_unlocks(
                        self._cached_recent_unlocks, history=result.get("all_unlocks")
                    )
                    self._write_common_attributes()
                    self.async_write_ha_state()
            elif (
                self._gaming_type == "xbox"
                and self._xbox_config_entry
                and self._xbox_oauth_session
                and self._xbox_xuid
            ):
                result = await utils.fetch_xbox_achievements(
                    self.hass,
                    self._xbox_config_entry,
                    self._xbox_oauth_session,
                    self._xbox_xuid,
                )
                if (
                    result
                    and _normalize_game_name(self._current_game) == game_name_normalized
                ):
                    self._cached_achievements_earned = result.get("earned")
                    self._cached_achievements_total = result.get("total")
                    self._cached_achievements_source = "xbox"
                    self._cached_recent_unlocks = result.get("recent_unlocks") or []
                    self._ingest_recent_unlocks(
                        self._cached_recent_unlocks, history=result.get("all_unlocks")
                    )
                    self._write_common_attributes()
                    self.async_write_ha_state()
            elif (
                self._gaming_type == "playstation"
                and self._psn_npsso
                and self._psn_account_id
            ):
                title_id = await utils.resolve_psn_title_id(
                    self.hass, self._psn_npsso, self._psn_account_id
                )
                result = await utils.fetch_psn_trophies(
                    self.hass,
                    self._psn_npsso,
                    self._psn_account_id,
                    game_name_display,
                    title_id=title_id,
                    include_recent_unlocks=True,
                )
                if (
                    result
                    and _normalize_game_name(self._current_game) == game_name_normalized
                ):
                    self._cached_trophies_earned = result.get("earned")
                    self._cached_trophies_total = result.get("total")
                    self._cached_achievements_source = "psn"
                    self._cached_achievements_earned = sum(
                        (result.get("earned") or {}).values()
                    )
                    self._cached_achievements_total = sum(
                        (result.get("total") or {}).values()
                    )
                    self._cached_recent_unlocks = result.get("recent_unlocks") or []
                    self._ingest_recent_unlocks(
                        self._cached_recent_unlocks, history=result.get("all_unlocks")
                    )
                    self._write_common_attributes()
                    self.async_write_ha_state()
            elif self._is_epic_session():
                if await self._async_fetch_epic_achievements(game_name_normalized):
                    self._ingest_recent_unlocks(self._cached_recent_unlocks)
                    self._write_common_attributes()
                    self.async_write_ha_state()
            elif self._is_gog_session():
                if await self._async_fetch_gog_achievements(game_name_normalized):
                    self._ingest_recent_unlocks(self._cached_recent_unlocks)
                    self._write_common_attributes()
                    self.async_write_ha_state()
        except Exception as e:
            _LOGGER.error(
                "Achievement/trophy recheck failed for %s: %s", self.entity_id, e
            )

    @callback
    def _update_play_time(self, now=None):
        try:
            # --- PREVENT CRASHES: Ensure restored JSON cache objects are dicts, not NoneTypes ---
            if not isinstance(self._weekly_game_breakdown, dict):
                self._weekly_game_breakdown = {}
                self._mark_history_changed()
            if not isinstance(self._longest_session_details, dict):
                self._longest_session_details = {"game": None, "duration": 0}
                self._mark_history_changed()
            if not isinstance(self._play_history, dict):
                self._play_history = {}
                self._mark_history_changed()
            if not isinstance(getattr(self, "_all_time_game_seconds", None), dict):
                self._all_time_game_seconds = {}
                self._mark_history_changed()

            was_offline = self._attr_native_value.lower() == "offline"
            old_daily = self._daily_play_time
            old_secondary = self._attr_extra_state_attributes.get("secondary")
            self._check_daily_reset()
            if (
                self._last_played_game
                and str(self._last_played_game).lower() == "offline"
            ):
                self._last_played_game = None
            now_dt = dt_util.now()
            delta_seconds = 30
            if self._last_update_dt:
                delta = _elapsed_seconds(self._last_update_dt, now_dt)
                if 0 < delta < 120:
                    delta_seconds = int(delta)
                else:
                    delta_seconds = 30
            if not self._attr_extra_state_attributes:
                self._attr_extra_state_attributes = {}
            if self._temp_offline_start:
                time_in_limbo = _elapsed_seconds(self._temp_offline_start, now_dt)
                if time_in_limbo > self._active_settings["GRACE_PERIOD_SECONDS"]:
                    if self._gaming_type == "discord":
                        self.hass.async_create_task(self._replay_discord_event())
                    else:
                        self.hass.async_create_task(self._trigger_source_update())
            self._note_xbox_play_proof()
            if self._discord_should_take_over():
                self.hass.async_create_task(self._replay_discord_event())
            elif self._xbox_should_take_over():
                self.hass.async_create_task(self._trigger_source_update())
            # Backstop for the session-start confirmation timer: if that
            # one-shot was ever lost, a pending game would otherwise sit
            # unconfirmed forever. Mirrors the limbo self-heal directly above.
            if self._pending_first_seen is not None:
                pending_for = _elapsed_seconds(self._pending_first_seen, now_dt)
                if pending_for >= self._session_start_window():
                    self.hass.async_create_task(self._trigger_source_update())
            # --- SOURCE RECONCILE ---
            # Ask the source what it actually says, whenever either check
            # below needs to know. Deliberately NOT gated on
            # _temp_offline_start: that gating is precisely why neither
            # self-heal above could rescue a session that reached "Running"
            # without ever entering grace -- both were dead, the source was
            # quiet, and nothing could ever correct it.
            #
            # Discord is skipped because it has no state entity to re-read
            # (_trigger_source_update early-returns for it), so probing here
            # would look handled while doing nothing.
            believes_playing = bool(self._current_game and self._play_start_time)
            # Artwork is only fetched once per session (_cover_fetch_attempted),
            # so files pruned or deleted from the local cache mid-session would
            # otherwise stay broken until the game changes. Re-check on this
            # timer and re-run the pipeline if any are missing.
            if (
                believes_playing
                and utils.USE_LOCAL_CACHE
                and self._gaming_type != "discord"
                and not self._art_verify_pending
            ):
                self._art_verify_pending = True
                self.hass.async_create_task(self._async_verify_artwork())
            orphan_display = (
                self._attr_native_value.lower() != "offline" and not self._current_game
            )
            source_reports_game = None
            if self._gaming_type != "discord" and (believes_playing or orphan_display):
                src = self._current_source_state()
                if src is not None:
                    # _get_platform_data is the canonical "what is the source
                    # reporting" derivation -- the same one _unified_update
                    # itself uses -- so these two can never disagree about
                    # what counts as a game. Deriving it from src.state here
                    # would miss the exclusion handling it applies.
                    probe = self._get_platform_data(src.state, src.attributes)
                    # None for a "None"/empty state, which _unified_update
                    # ignores too: no information either way, same as a
                    # missing source.
                    if probe is not None:
                        source_reports_game = bool(
                            probe.get("is_online") and probe.get("current_game")
                        )

            if believes_playing and source_reports_game is False:
                # Hand off to _unified_update rather than ending the session
                # here. It owns the grace state machine (so a genuine brief
                # dropout still gets its full window), the end-of-session
                # bookkeeping, and the consistency write that clears
                # _attr_native_value alongside _current_game. Calling
                # _handle_game_transition(None) directly would leave
                # _attr_native_value as the game name for the block below to
                # re-adopt on the very next tick -- trading one stuck session
                # for an endless series of 30-second ones.
                self.hass.async_create_task(self._trigger_source_update())

            if orphan_display:
                if source_reports_game is False:
                    # _current_game is the authoritative session field;
                    # _attr_native_value is display output. Adopting a session
                    # FROM the display string is what let a stale publish
                    # manufacture one out of nothing. Correct the display
                    # instead.
                    self._attr_native_value = "Offline"
                else:
                    # Source corroborates, or couldn't be probed (discord, or
                    # a missing source entity) -- keep the original
                    # restart-recovery behaviour rather than discarding a
                    # session on incomplete information.
                    self._current_game = self._attr_native_value
                    if not self._play_start_time:
                        self._play_start_time = now_dt.isoformat()
            if self._current_game and not self._play_start_time:
                self._play_start_time = now_dt.isoformat()
            timer_status = "Inactive"
            secondary = ""
            if self._play_start_time and self._current_game:
                is_blocked = False
                block_reason = ""
                if self._is_game_active_elsewhere(self._current_game):
                    is_blocked = True
                    block_reason = "Active Elsewhere"
                    self._active_elsewhere_blocked_seconds[self._current_game] = (
                        self._active_elsewhere_blocked_seconds.get(
                            self._current_game, 0
                        )
                        + delta_seconds
                    )
                    self._bump_day_map(
                        self._active_elsewhere_blocked_by_day,
                        self._current_game,
                        delta_seconds,
                        now_dt,
                    )
                elif self._temp_offline_start is not None:
                    is_blocked = True
                    block_reason = "Grace Period"
                if not is_blocked:
                    self._last_online_valid_timestamp = now_dt.isoformat()
                    self._daily_play_time = int(
                        (self._daily_play_time or 0) + delta_seconds
                    )
                    self._weekly_play_time = int(
                        (self._weekly_play_time or 0) + delta_seconds
                    )

                    self._bump_playtime(self._current_game, delta_seconds)
                    self._session_ticks_persistent[self._current_game] = (
                        self._session_ticks_persistent.get(self._current_game, 0)
                        + int(delta_seconds)
                    )
                    self._bump_day_map(
                        self._session_ticks_by_day,
                        self._current_game,
                        delta_seconds,
                        now_dt,
                    )

                    # Xbox too: _recheck_achievements has always had an Xbox
                    # branch, but it was never added here, so an Xbox
                    # player's recent unlocks were fetched only at game start.
                    if self._achievement_tracking_enabled and (
                        self._gaming_type in ("steam", "xbox", "playstation")
                        or self._is_epic_session()
                        or self._is_gog_session()
                    ):
                        due = (
                            self._last_achievements_check_dt is None
                            or _elapsed_seconds(
                                self._last_achievements_check_dt, now_dt
                            )
                            >= utils.ACHIEVEMENT_RECHECK_SECONDS
                        )
                        if due:
                            self._last_achievements_check_dt = now_dt
                            self.hass.async_create_task(self._recheck_achievements())

                    timer_status = "Running"
                else:
                    timer_status = f"Paused ({block_reason})"
                session_seconds, play_time_text = self._get_session_info()

                if (
                    session_seconds > self._longest_session_details.get("duration", 0)
                    and not is_blocked
                ):
                    self._longest_session_details = {
                        "game": self._current_game,
                        "duration": int(session_seconds),
                    }

                if play_time_text:
                    secondary = f"({play_time_text})"
                else:
                    secondary = "Playing now"
                if (
                    session_seconds > self._active_settings["MIN_SESSION_DURATION"]
                    and not is_blocked
                ):
                    self._last_played_game = self._current_game
            else:
                timer_status = "Stopped (Offline)"
                if self._attr_native_value.lower() != "offline":
                    self._attr_native_value = "Offline"
                if (
                    not self._last_online_valid_timestamp
                    and self._last_game_stopped_timestamp
                ):
                    self._last_online_valid_timestamp = (
                        self._last_game_stopped_timestamp
                    )
                secondary = self._last_seen_secondary()
            self._write_common_attributes(secondary, timer_status=timer_status)
            self._last_update_dt = now_dt
            if (
                was_offline
                and timer_status == "Stopped (Offline)"
                and self._daily_play_time == old_daily
                and secondary == old_secondary
            ):
                return
            self.async_write_ha_state()
        except Exception as e:
            _LOGGER.error(
                "Error in _update_play_time for %s: %s",
                self.entity_id,
                e,
                exc_info=True,
            )

    async def _unified_update(self, current_state, attrs, force_update=False):
        try:
            platform_data = self._get_platform_data(current_state, attrs)
            if not platform_data:
                return
            # Identity data, not game-state data -- updated regardless of
            # online/offline, and kept at its last known value on a
            # transient miss (a sibling entity briefly unavailable) rather
            # than flickering blank.
            self._cached_gamertag = (
                platform_data.get("gamertag") or self._cached_gamertag
            )
            if platform_data.get("current_game") and platform_data.get("gamertag"):
                if len(self._gamertag_by_game) > 50:
                    self._gamertag_by_game.clear()
                self._gamertag_by_game[
                    _normalize_game_name(platform_data["current_game"])
                ] = platform_data["gamertag"]
            if self._gaming_type == "gsa":
                self._async_set_ubisoft_topic(self._gsa_ubisoft_topic(platform_data))
                self._ubisoft_game_id = platform_data.get("ubisoft_game_id")
            if self._gaming_type == "nintendo" and platform_data.get("current_game"):
                # Kept after the game ends, like the Agent's launcher/console.
                self._cached_console = platform_data.get("console")
            if platform_data.get("launcher"):
                self._cached_launcher = platform_data["launcher"]
                self._cached_console = platform_data.get("console")
                if platform_data.get("current_game"):
                    if len(self._launcher_by_game) > 50:
                        self._launcher_by_game.clear()
                    self._launcher_by_game[
                        _normalize_game_name(platform_data["current_game"])
                    ] = platform_data["launcher"]
            self._check_daily_reset()
            now_dt = dt_util.now()

            is_offline_now = not platform_data.get("is_online")
            in_grace_period = False

            current_grace_limit = self._active_settings["GRACE_PERIOD_SECONDS"]
            if platform_data.get("offline_reason") == "away":
                current_grace_limit = self._active_settings["AWAY_GRACE_PERIOD_SECONDS"]
            if self._current_game and is_offline_now:
                if self._temp_offline_start is None:
                    can_start_grace = True
                    if self._last_online_valid_timestamp:
                        last_ts = _safe_parse_datetime(
                            self._last_online_valid_timestamp
                        )
                        if last_ts:
                            time_since_valid = _elapsed_seconds(last_ts, now_dt)
                            if time_since_valid > current_grace_limit:
                                can_start_grace = False
                    if can_start_grace:
                        self._temp_offline_start = now_dt
                        self._store.async_delay_save(self._get_store_data, 5.0)
                if self._temp_offline_start:
                    offline_duration = _elapsed_seconds(
                        self._temp_offline_start, now_dt
                    )
                    if offline_duration <= current_grace_limit:
                        in_grace_period = True
            elif not is_offline_now:
                if self._temp_offline_start:
                    missed_seconds = _elapsed_seconds(self._temp_offline_start, now_dt)
                    if missed_seconds > 0:
                        # Same day-awareness as the session-close gap: a grace
                        # window that spans local midnight must repay each day
                        # its own share, not credit all of it to today.
                        repaid = self._credit_seconds_across_days(
                            self._current_game,
                            self._temp_offline_start,
                            now_dt,
                            int(missed_seconds),
                        )
                        self._session_ticks_persistent[self._current_game] = (
                            self._session_ticks_persistent.get(self._current_game, 0)
                            + int(missed_seconds)
                        )
                        # Mirror the repayment into the per-day tick record so
                        # the session-close reconciliation doesn't later see
                        # these seconds as a gap and credit them a second time.
                        per_game = self._session_ticks_by_day.setdefault(
                            self._current_game, {}
                        )
                        for day, share in (repaid or {}).items():
                            key = day.strftime("%Y-%m-%d")
                            per_game[key] = int(per_game.get(key, 0)) + int(share)
                if self._temp_offline_start is not None:
                    self._temp_offline_start = None
                    self._store.async_delay_save(self._get_store_data, 5.0)
            display_state = "Offline"
            game_cover = None
            secondary = ""
            pending_hold = False
            # Stays None on the offline path; set once this invocation has
            # settled on a game, so the publish at the bottom can tell
            # whether it has since been superseded by a newer one.
            current_game_normalized = None
            if platform_data.get("current_game"):
                raw_game_name = platform_data["current_game"]
                raw_game_name = self._apply_title_override(raw_game_name)

                # Sanitize the final display name as a last line of defense
                game_name_display = self._sanitize_game_title(
                    _format_game_name_for_display(raw_game_name)
                )
                normalized_new = _normalize_game_name(game_name_display)
                normalized_current = (
                    _normalize_game_name(self._current_game)
                    if self._current_game
                    else None
                )
                new_transition = False
                if normalized_new != normalized_current:
                    if self._current_game and _is_same_base_game(
                        self._current_game,
                        game_name_display,
                        self._active_settings["SAME_GAME_PREFIX_WORDS"],
                    ):
                        # Same underlying game (menu/lobby/match state text churn) — keep the
                        # session and canonical name locked to what was already playing.
                        game_name_display = self._current_game
                    elif self._temp_game_lost_time and self._current_game:
                        time_since_lost = _elapsed_seconds(
                            self._temp_game_lost_time, now_dt
                        )
                        if (
                            _normalize_game_name(self._current_game) == normalized_new
                            and time_since_lost
                            <= self._active_settings["GAME_TRANSITION_GRACE_SECONDS"]
                        ):
                            self._current_game = game_name_display
                        else:
                            self._handle_game_transition(game_name_display)
                            new_transition = True
                    elif self._current_game is None and self._session_start_pending(
                        game_name_display, now_dt
                    ):
                        # Newly detected game that hasn't held long enough to
                        # be believed yet -- start nothing and publish
                        # nothing. Scoped to a cold start (no session in
                        # progress) on purpose: see the comment at the
                        # pending_hold override before this method publishes.
                        pending_hold = True
                    else:
                        confirmed_first_seen = self._pending_first_seen
                        self._clear_pending_session_start()
                        self._handle_game_transition(game_name_display)
                        if confirmed_first_seen is not None:
                            # Backdate to the FIRST sighting so the
                            # confirmation window isn't charged against the
                            # player. The tick-reconciliation gap in
                            # _handle_game_transition's close path credits the
                            # seconds that never got ticked.
                            self._play_start_time = confirmed_first_seen.isoformat()
                        new_transition = True
                    if not pending_hold:
                        self._temp_game_lost_time = None
                else:
                    self._clear_pending_session_start()
                    self._current_game = game_name_display
                    self._temp_game_lost_time = None
                if not pending_hold:
                    display_state = game_name_display
                # Captured once game_name_display has settled for this
                # invocation, and compared via its normalized form in every
                # post-await guard below -- a concurrent invocation that
                # resolves the same underlying game to a differently-spelled
                # title (see the _is_same_base_game branch above) would
                # otherwise look like a game change under exact string
                # equality, dropping this invocation's artwork/rating/
                # achievement writeback for the rest of the session.
                current_game_normalized = _normalize_game_name(game_name_display)

                if new_transition:
                    # Publish now, before the artwork/rating pipeline below (live
                    # SteamGridDB + native rating API calls, sequential) -- a sibling sensor's
                    # ghost/"Active Elsewhere" check reads this sensor's PUBLISHED
                    # current_game attribute, not this internal variable, so waiting
                    # until the full pipeline finished left a multi-second window
                    # where that check could run first and miss entirely.
                    self._attr_native_value = display_state
                    self._write_common_attributes(
                        "Playing now", game_cover=self._cached_game_cover
                    )
                    self.async_write_ha_state()

                # Artwork and the PSN title_id + rating lookups are independent
                # network calls, so they run together. Achievements stay after
                # both: _ingest_recent_unlocks reads the cached hero art/colour.
                _psn_title_id = None

                async def _fetch_art():
                    if normalized_new and not self._cover_fetch_attempted:
                        self._cover_fetch_attempted = True
                        try:
                            fetched = await utils.fetch_game_assets(
                                self.hass, game_name_display
                            )
                            if (
                                _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                if fetched and any(fetched.values()):
                                    self._cached_game_cover = fetched.get(
                                        "grid"
                                    ) or platform_data.get("game_cover_url")
                                    self._cached_game_hero = fetched.get("hero")
                                    self._cached_game_logo = fetched.get("logo")
                                    self._cached_game_icon = fetched.get("icon")
                                else:
                                    self._cached_game_cover = platform_data.get(
                                        "game_cover_url"
                                    )
                        except Exception as e:
                            _LOGGER.error(
                                "Artwork fetch failed for %s: %s", game_name_display, e
                            )
                            if (
                                _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                self._cached_game_cover = platform_data.get(
                                    "game_cover_url"
                                )

                # Resolved once here (if applicable) and reused for both the
                # native-rating lookup below and the trophy fetch further
                # down, so a PSN player only gets one get_presence() call per
                # transition, not two. Triggers independently for whichever
                # of ratings/achievement-tracking is actually on, so a
                # ratings-only or achievement-only PSN setup each still
                # resolve it on their own.
                async def _fetch_title_id_then_rating():
                    nonlocal _psn_title_id
                    if (
                        self._gaming_type == "playstation"
                        and self._psn_npsso
                        and self._psn_account_id
                        and (
                            (
                                utils.ENABLE_NATIVE_RATINGS
                                and not self._rating_fetch_attempted
                            )
                            or (
                                self._achievement_tracking_enabled
                                and not self._achievements_fetch_attempted
                            )
                        )
                    ):
                        _psn_title_id = await utils.resolve_psn_title_id(
                            self.hass, self._psn_npsso, self._psn_account_id
                        )

                    if normalized_new and not self._rating_fetch_attempted:
                        self._rating_fetch_attempted = True
                        try:
                            native_platform, native_context = None, None
                            if utils.ENABLE_NATIVE_RATINGS:
                                if self._gaming_type == "xbox":
                                    native_platform, native_context = (
                                        "xbox",
                                        {
                                            "min_age": platform_data.get(
                                                "xbox_min_age_attr"
                                            ),
                                            "xbox_config_entry": self._xbox_config_entry,
                                            "oauth_session": self._xbox_oauth_session,
                                            "xuid": self._xbox_xuid,
                                        },
                                    )
                                elif self._gaming_type == "steam" and platform_data.get(
                                    "steam_appid"
                                ):
                                    native_platform, native_context = (
                                        "steam",
                                        {"appid": platform_data["steam_appid"]},
                                    )
                                elif (
                                    self._gaming_type == "playstation"
                                    and self._psn_npsso
                                    and _psn_title_id
                                ):
                                    native_platform, native_context = (
                                        "psn",
                                        {
                                            "npsso": self._psn_npsso,
                                            "title_id": _psn_title_id,
                                        },
                                    )
                            fetched_rating = await utils.fetch_game_rating(
                                self.hass,
                                game_name_display,
                                platform=native_platform,
                                platform_context=native_context,
                            )
                            if (
                                _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                self._cached_game_rating = fetched_rating
                        except Exception as e:
                            _LOGGER.error(
                                "Rating fetch failed for %s: %s", game_name_display, e
                            )
                            if (
                                _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                self._cached_game_rating = None

                await asyncio.gather(_fetch_art(), _fetch_title_id_then_rating())

                # Xbox gamerscore: cheap local-attribute read (no HTTP call),
                # refreshed every update rather than gated by
                # _achievements_fetch_attempted, since the official Xbox
                # integration's sibling sensor already keeps it current.
                if self._achievement_tracking_enabled and self._gaming_type == "xbox":
                    gs_earned, gs_total = _parse_fraction_attr(
                        platform_data.get("xbox_gamerscore_attr")
                    )
                    self._cached_gamerscore_earned = gs_earned
                    self._cached_gamerscore_total = gs_total

                # Ubisoft: pushed by the Agent, so just read the latest data.
                if normalized_new and self._is_ubisoft_session():
                    feed = ubisoft_feed.get_feed(self.hass, self._ubisoft_topic)
                    self._apply_ubisoft_current(feed.library if feed else None)

                # --- Native achievement/trophy enrichment (steam/xbox/playstation, opt-in) ---
                if (
                    normalized_new
                    and self._achievement_tracking_enabled
                    and not self._achievements_fetch_attempted
                    and (
                        self._gaming_type in ("steam", "xbox", "playstation")
                        or self._is_epic_session()
                        or self._is_gog_session()
                    )
                ):
                    self._achievements_fetch_attempted = True
                    self._last_achievements_check_dt = now_dt
                    try:
                        if (
                            self._gaming_type == "steam"
                            and self._steam_api_key
                            and self._steam_id64
                            and platform_data.get("steam_appid")
                        ):
                            self._cached_steam_appid = platform_data["steam_appid"]
                            treat_as_restricted = (
                                self._multi_steam_account_household
                                and self._steam_confirmed_owner is False
                            )
                            result = await utils.fetch_steam_achievements(
                                self.hass,
                                self._steam_id64,
                                self._steam_api_key,
                                platform_data["steam_appid"],
                                skip_earned=treat_as_restricted,
                            )
                            if (
                                result
                                and _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                self._cached_achievements_earned = result.get("earned")
                                self._cached_achievements_total = result.get("total")
                                self._cached_achievements_source = "steam"
                                self._cached_recent_unlocks = (
                                    result.get("recent_unlocks") or []
                                )
                                self._ingest_recent_unlocks(
                                    self._cached_recent_unlocks,
                                    history=result.get("all_unlocks"),
                                )
                        elif (
                            self._gaming_type == "xbox"
                            and self._xbox_config_entry
                            and self._xbox_oauth_session
                            and self._xbox_xuid
                        ):
                            result = await utils.fetch_xbox_achievements(
                                self.hass,
                                self._xbox_config_entry,
                                self._xbox_oauth_session,
                                self._xbox_xuid,
                            )
                            if (
                                result
                                and _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                self._cached_achievements_earned = result.get("earned")
                                self._cached_achievements_total = result.get("total")
                                self._cached_achievements_source = "xbox"
                                self._cached_recent_unlocks = (
                                    result.get("recent_unlocks") or []
                                )
                                self._ingest_recent_unlocks(
                                    self._cached_recent_unlocks,
                                    history=result.get("all_unlocks"),
                                )
                        elif (
                            self._gaming_type == "playstation"
                            and self._psn_npsso
                            and self._psn_account_id
                        ):
                            result = await utils.fetch_psn_trophies(
                                self.hass,
                                self._psn_npsso,
                                self._psn_account_id,
                                game_name_display,
                                title_id=_psn_title_id,
                                include_recent_unlocks=True,
                            )
                            if (
                                result
                                and _normalize_game_name(self._current_game)
                                == current_game_normalized
                            ):
                                self._cached_trophies_earned = result.get("earned")
                                self._cached_trophies_total = result.get("total")
                                self._cached_achievements_source = "psn"
                                self._cached_achievements_earned = sum(
                                    (result.get("earned") or {}).values()
                                )
                                self._cached_achievements_total = sum(
                                    (result.get("total") or {}).values()
                                )
                                self._cached_recent_unlocks = (
                                    result.get("recent_unlocks") or []
                                )
                                self._ingest_recent_unlocks(
                                    self._cached_recent_unlocks,
                                    history=result.get("all_unlocks"),
                                )
                        elif self._is_epic_session():
                            # Raw Agent title (before any title override) is
                            # what matches the Epic profile's product name.
                            self._epic_query_title = (
                                platform_data.get("current_game") or game_name_display
                            )
                            self._cached_epic_sandbox_id = platform_data.get(
                                "epic_sandbox_id"
                            )
                            if await self._async_fetch_epic_achievements(
                                current_game_normalized
                            ):
                                self._ingest_recent_unlocks(self._cached_recent_unlocks)
                        elif self._is_gog_session():
                            # Raw Agent title, as for Epic above.
                            self._gog_query_title = (
                                platform_data.get("current_game") or game_name_display
                            )
                            self._cached_gog_game_id = platform_data.get("gog_game_id")
                            if await self._async_fetch_gog_achievements(
                                current_game_normalized
                            ):
                                self._ingest_recent_unlocks(self._cached_recent_unlocks)
                    except Exception as e:
                        _LOGGER.error(
                            "Achievement/trophy fetch failed for %s: %s",
                            game_name_display,
                            e,
                        )

                # --- BACKGROUND DISK SCAN (runs only while a fallback is still missing) ---
                # Only hit the filesystem while something is still unresolved --
                # once all four fallbacks are set AND (if enabled) a color has
                # already been resolved, every branch below is a no-op, so skip
                # the scan entirely. Color extraction needs its own condition
                # here too: it's the only thing that reads local_scan's
                # "color_path", which nothing else in this block computes.
                needs_local_scan = (
                    not self._cached_game_cover
                    or url_host_matches(self._cached_game_cover, "akamaihd.net")
                    or not self._cached_game_hero
                    or not self._cached_game_logo
                    or not self._cached_game_icon
                    or (
                        utils.ENABLE_VIBRANT_COLOR
                        and not self._cached_game_color
                        and not getattr(utils, "GAME_COLOR_OVERRIDES", {}).get(
                            _normalize_game_name(game_name_display)
                        )
                    )
                )
                local_scan = (
                    await self.hass.async_add_executor_job(
                        saved_art_files,
                        Path(self.hass.config.path("www", "gaming_status_cache")),
                        game_name_display,
                    )
                    if needs_local_scan
                    else {}
                )

                # Apply local fallbacks to RAM if the API didn't provide them
                if not self._cached_game_cover or url_host_matches(
                    self._cached_game_cover, "akamaihd.net"
                ):
                    self._cached_game_cover = (
                        local_scan.get("grid") or self._cached_game_cover
                    )
                if not self._cached_game_hero:
                    self._cached_game_hero = local_scan.get("hero")
                if not self._cached_game_logo:
                    self._cached_game_logo = local_scan.get("logo")
                if not self._cached_game_icon:
                    self._cached_game_icon = local_scan.get("icon")

                # 1. ALWAYS Check for Manual Override FIRST (Costs zero CPU/Disk I/O)
                override = getattr(utils, "GAME_COLOR_OVERRIDES", {}).get(
                    _normalize_game_name(game_name_display)
                )
                if override:
                    self._cached_game_color = override

                # 2. Only run the heavy background extraction if the feature is enabled
                elif utils.ENABLE_VIBRANT_COLOR:
                    try:
                        local_path = local_scan.get("color_path")
                        current_mtime = local_scan.get("color_mtime", 0)

                        # 3. Check the Internal Cache SECOND (with Timestamp Awareness)
                        if (
                            not self._cached_game_color
                            and game_name_display in self._color_history_cache
                        ):
                            cached_data = self._color_history_cache[game_name_display]

                            if isinstance(cached_data, dict):
                                cached_color = cached_data.get("color")
                                cached_time = cached_data.get("timestamp", 0)
                            else:
                                cached_color = cached_data
                                cached_time = 0

                            # If the physical file is newer than our cache, bypass to force re-extraction
                            if current_mtime > 0 and current_mtime > cached_time:
                                pass
                            else:
                                self._cached_game_color = cached_color

                        # 3. ONLY extract if both are empty
                        if not self._cached_game_color and local_path:
                            self._cached_game_color = (
                                await self.hass.async_add_executor_job(
                                    utils.extract_vibrant_color, local_path
                                )
                            )

                            if self._cached_game_color:
                                self._color_history_cache[game_name_display] = {
                                    "color": self._cached_game_color,
                                    "timestamp": current_mtime,
                                }
                                if len(self._color_history_cache) > 50:
                                    oldest_game = next(iter(self._color_history_cache))
                                    del self._color_history_cache[oldest_game]
                                self._store.async_delay_save(self._get_store_data, 5.0)
                    except Exception as e:
                        _LOGGER.error(
                            "Color extraction failed for %s: %s", game_name_display, e
                        )

                if not self._cached_game_cover and platform_data.get("game_cover_url"):
                    self._cached_game_cover = platform_data.get("game_cover_url")

                game_cover = self._cached_game_cover

                session_seconds, play_time_text = self._get_session_info()
                if session_seconds > self._active_settings["MIN_SESSION_DURATION"]:
                    if not self._is_game_active_elsewhere(
                        game_name_display
                    ) and not self._is_ghost_session(game_name_display):
                        self._last_played_game = game_name_display
                if play_time_text:
                    secondary = f"({play_time_text})"
                else:
                    secondary = "Playing now"
            elif self._current_game and in_grace_period:
                display_state = self._current_game
                session_seconds, play_time_text = self._get_session_info()
                if play_time_text:
                    secondary = f"({play_time_text})"
                else:
                    secondary = "Playing now"
                game_cover = (
                    platform_data.get("game_cover_url") or self._cached_game_cover
                )
                if not self._temp_game_lost_time:
                    self._temp_game_lost_time = now_dt
            else:
                display_state = "Offline"
                game_cover = None
                # The source stopped reporting a game, so any half-confirmed
                # one is void. Without this the stale first-seen timestamp
                # would survive, and the same title reappearing much later
                # would satisfy the window instantly instead of restarting it.
                self._clear_pending_session_start()
                if self._current_game:
                    if self._temp_offline_start:
                        limit_to_check = self._active_settings["GRACE_PERIOD_SECONDS"]
                        if platform_data.get("offline_reason") == "away":
                            limit_to_check = self._active_settings[
                                "AWAY_GRACE_PERIOD_SECONDS"
                            ]
                        if (
                            _elapsed_seconds(self._temp_offline_start, now_dt)
                            > limit_to_check
                        ):
                            self._handle_game_transition(
                                None, explicit_end_time=self._temp_offline_start
                            )
                            self._temp_offline_start = None
                            self._temp_game_lost_time = None
                            self._store.async_delay_save(self._get_store_data, 5.0)
                    elif self._temp_game_lost_time:
                        if (
                            _elapsed_seconds(self._temp_game_lost_time, now_dt)
                            > self._active_settings["GAME_TRANSITION_GRACE_SECONDS"]
                        ):
                            self._handle_game_transition(None)
                            self._temp_game_lost_time = None
                    else:
                        self._handle_game_transition(None)
                self._temp_offline_start = None
                if is_offline_now:
                    if self._gaming_type == "xbox" and platform_data.get(
                        "xbox_last_seen_game"
                    ):
                        new_xbox_game = _format_game_name_for_display(
                            self._clean_restored_game_name(
                                platform_data["xbox_last_seen_game"]
                            )
                        )
                        idle_list = XBOX_IDLE_STATES
                        is_ghost = self._is_ghost_session(new_xbox_game)
                        is_excluded = _normalize_game_name(new_xbox_game) in (
                            self._global_exclusions_lower | self._exclude_games
                        )
                        # Xbox still names a game whose newest session was
                        # deleted; keep the fallen-back-to session instead.
                        is_deleted = bool(
                            self._deleted_last_seen_game
                        ) and self._game_name_matches(
                            self._deleted_last_seen_game,
                            _format_game_name_for_display(
                                get_base_game_name(new_xbox_game)
                            ),
                        )
                        if (
                            new_xbox_game.lower() not in idle_list
                            and not is_ghost
                            and not is_excluded
                            and not is_deleted
                        ):
                            self._last_played_game = new_xbox_game
                secondary = self._last_seen_secondary()
            if pending_hold:
                # A newly seen game is still being confirmed: stay Offline and
                # show no artwork for it. Only ever reachable with no session
                # in progress (see the cold-start condition on the gate), so
                # the _current_game/_play_start_time reset just below is a
                # no-op here rather than something that could silently discard
                # a live session without closing it properly.
                display_state = "Offline"
                game_cover = None
            # A superseded invocation must publish nothing. display_state was
            # frozen before this method's ~9 awaits (artwork, ratings), so an
            # invocation that suspended mid-pipeline can resume AFTER a later
            # one already ended the session -- and would then write the stale
            # game name back into _attr_native_value while leaving
            # _current_game as the newer invocation left it. That divergence
            # is what the 30s tick used to turn into a session with no source
            # behind it, running forever. The existing post-await guards above
            # don't catch it: they compare against self._current_game, and
            # _normalize_game_name(None) returns "", so they quietly evaluate
            # False and fall through to here.
            #
            # Scoped to game publishes only. The Offline path must always be
            # allowed through -- it's the write that actually heals the
            # divergence, by clearing _attr_native_value and both session
            # fields together. pending_hold is likewise an intentional
            # Offline publish, not a stale one.
            if (
                not pending_hold
                and current_game_normalized is not None
                and display_state != "Offline"
                and _normalize_game_name(self._current_game) != current_game_normalized
            ):
                return
            self._attr_native_value = display_state
            if display_state == "Offline":
                self._current_game = None
                self._play_start_time = None
                # Never leave a stale play_start_time attribute behind:
                # _write_common_attributes' recovery path will hand it back
                # and resurrect a session that has already ended.
                self._attr_extra_state_attributes.pop("play_start_time", None)
            entity_pic = self._local_avatar_path
            if not entity_pic and platform_data.get("avatar_url"):
                entity_pic = platform_data.get("avatar_url")
            if not entity_pic:
                entity_pic = self._default_avatar_path
            self._attr_entity_picture = entity_pic
            self._write_common_attributes(
                secondary,
                game_cover=game_cover,
                xbox_suppressed=platform_data.get("xbox_suppressed", False),
            )
            self.async_write_ha_state()
        except Exception as e:
            _LOGGER.error(
                "Error in _unified_update for %s: %s",
                self.entity_id,
                e,
                exc_info=True,
            )

    async def _process_avatar_cache(self, url, filename):
        await utils.fetch_and_cache_image(self.hass, url, filename)


# ------------------------------------------------------------------
# 2. MASTER SENSOR CLASS
# ------------------------------------------------------------------


def _candidate_wins_handoff(
    candidate_state, active_state, same_game_prefix_words, handoff_grace_seconds
):
    """Decides whether `candidate_state` should take over from `active_state`
    as the active platform. Shared hand-off tiebreak between MasterGamingSensor
    and PCGamingSensor.

    Rule 1 (glitch correction): a "Running" game ALWAYS beats a
    "Paused/Grace Period" one, even for the same base game -- this recovers
    from a platform-specific hiccup regardless of priority order or which
    platform is currently active.

    Rule 2 (tiebreak): only decides between two genuinely different games,
    and only once the incumbent has been genuinely stale for a sustained
    period (not just this one tick) -- otherwise a platform with a brief
    connectivity blip can repeatedly steal and relinquish control from an
    incumbent that's continuously, legitimately still active (two truly
    simultaneous sessions on different platforms should settle on one and
    stop flapping, not re-litigate the "winner" on every tick).
    """
    candidate_t_status = candidate_state.attributes.get("timer_status", "")
    active_t_status = active_state.attributes.get("timer_status", "")
    same_game = _is_same_base_game(
        active_state.attributes.get("current_game"),
        candidate_state.attributes.get("current_game"),
        same_game_prefix_words,
    )

    if "Running" in candidate_t_status and "Paused" in active_t_status:
        return True

    if not same_game and (
        ("Running" in candidate_t_status and "Running" in active_t_status)
        or ("Paused" in candidate_t_status and "Paused" in active_t_status)
    ):
        new_start = _safe_parse_datetime(
            candidate_state.attributes.get("play_start_time")
        )
        curr_start = _safe_parse_datetime(
            active_state.attributes.get("play_start_time")
        )
        incumbent_last_valid = _safe_parse_datetime(
            active_state.attributes.get("last_online_valid_timestamp")
        )
        incumbent_stale = (
            incumbent_last_valid is None
            or _elapsed_seconds(incumbent_last_valid, dt_util.now())
            >= handoff_grace_seconds
        )
        return bool(
            new_start and curr_start and new_start > curr_start and incumbent_stale
        )

    return False


class MasterGamingSensor(RestoreSensor):
    _attr_should_poll = False

    # Exclude from database to completely prevent bloat
    _unrecorded_attributes = frozenset(
        {
            "secondary",
            "game_cover_art",
            "game_hero_art",
            "game_logo_art",
            "game_icon_art",
            "entity_picture",
            "last_online_valid_timestamp",
            "current_game",
            "daily_play_limit_minutes",
            "remaining_play_time_minutes",
            "weekly_breakdown",
            "platform_split",
            "longest_session",
            "rolling_weekly_breakdown",
            "calendar_weekly_breakdown",
            "rolling_longest_session",
            "calendar_longest_session",
            "raw_rolling_breakdown",
            "raw_calendar_breakdown",
            "raw_calendar_breakdown_last_week",
            "play_history",
            "game_content_rating",
            "rating_exceeded",
            "recent_sessions",
            "recent_achievements",
            "all_time_total_hours",
            "all_time_session_count",
            "all_time_top_games",
            "active_platform",
            "active_platform_key",
            "game_dominant_color",
            "current_game_rating",
            "play_start_time",
            "total_daily_hours",
            "total_weekly_hours",
            "rolling_weekly_hours",
            "total_weekly_hours_last_week",
            "last_played_game",
            "color_extraction_enabled",
            "achievement_tracking_enabled",
            "steam_gamertag",
            "xbox_gamertag",
            "psn_gamertag",
            "nintendo_gamertag",
            "discord_gamertag",
            "gsa_gamertag",
            "epic_gamertag",
            "gog_gamertag",
            "ubisoft_gamertag",
            "gamertag",
        }
    )

    def __init__(
        self,
        hass,
        name,
        resolved_platform_entities,
        parental_rules=None,
        same_game_prefix_words=DEFAULT_SAME_GAME_PREFIX_WORDS,
        handoff_grace_seconds=DEFAULT_MASTER_HANDOFF_GRACE_SECONDS,
        device_info=None,
        achievement_tracking_enabled=True,
    ):
        self.hass = hass
        # Parental rules are read live (see the _parental_rules property)
        # so a change from a setting entity applies without a reload; this
        # setup-time copy is only the fallback if no config entry is found.
        self._player_name = name
        self._initial_parental_rules = parental_rules or {}
        self._same_game_prefix_words = same_game_prefix_words
        self._handoff_grace_seconds = handoff_grace_seconds
        self._achievement_tracking_enabled = achievement_tracking_enabled
        safe_owner = safe_owner_slug(name)
        self._attr_name = f"{name} Gaming Status"
        self._attr_unique_id = f"gaming_status_{safe_owner}_master_v6"
        self.entity_id = f"sensor.gaming_status_{safe_owner}_master"
        self._attr_device_info = device_info
        self._attr_native_value = "Offline"
        self._attr_icon = "mdi:controller"
        self._attr_entity_picture = None
        self._attr_extra_state_attributes = {}
        # Keyed by each platform sensor's REAL, already-resolved entity_id
        # (see resolve_registered_entity_id in device.py) -- not a guessed
        # string re-derived from the player's name, which can permanently
        # diverge from what Home Assistant actually registered.
        self._platform_sensors = {}
        for platform in PLATFORM_PRIORITY:
            real_id = resolved_platform_entities.get(platform)
            if real_id:
                self._platform_sensors[real_id] = platform

        # Coalesces a burst of near-simultaneous platform-sensor changes
        # (e.g. Discord and a console both reporting the same game launch
        # within a second of each other) into one recompute+state-write
        # instead of one per contributing platform. immediate=True means a
        # single, isolated change still updates right away -- only
        # additional triggers arriving within the cooldown get folded into
        # one trailing recompute, so the final settled state is still
        # captured.
        self._update_debouncer = Debouncer(
            hass,
            _LOGGER,
            cooldown=1.0,
            immediate=True,
            function=self._update_master_state_safe,
        )

    @property
    def available(self):
        return True

    async def async_added_to_hass(self):
        """Run when the entity is added to Home Assistant to restore state."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()

        if last_state and last_state.state not in [STATE_UNKNOWN, STATE_UNAVAILABLE]:
            self._attr_native_value = last_state.state
            self._attr_extra_state_attributes = dict(last_state.attributes)
            self._attr_entity_picture = last_state.attributes.get("entity_picture")
            lp = self._attr_extra_state_attributes.get("last_played_game")
            if lp and str(lp).lower() == "offline":
                self._attr_extra_state_attributes["last_played_game"] = None

        if self._platform_sensors:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass,
                    list(self._platform_sensors.keys()),
                    self._async_platform_changed,
                )
            )
        self.async_on_remove(self._update_debouncer.async_shutdown)
        # A setting entity changed a live setting (limits, rating limit,
        # parental controls on/off) -- recompute the parental attributes.
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        from .settings import SIGNAL_SETTINGS_UPDATED

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_SETTINGS_UPDATED, self._async_platform_changed
            )
        )
        await self._update_master_state_safe()

    @property
    def player_name(self) -> str:
        return self._player_name

    @property
    def platform_sensors(self) -> dict[str, str]:
        """{entity ID: platform} of the sensors this one combines."""
        return self._platform_sensors

    @callback
    def _async_platform_changed(self, event=None):
        self.hass.async_create_task(self._update_debouncer.async_call())

    @property
    def _parental_rules(self) -> dict:
        from .settings import get_entry, parental_rules_live

        if get_entry(self.hass) is None:
            return self._initial_parental_rules
        return parental_rules_live(self.hass, self._player_name)

    async def _update_master_state_safe(self):
        """Wraps _update_master_state so unexpected/malformed data on any
        one contributing platform sensor can't silently freeze this
        aggregator at whatever it last wrote (or its "Offline" default, if
        it never once succeeded since the last reload) -- a crash here is
        always a real bug worth surfacing loudly, not a transient
        condition to swallow quietly."""
        try:
            await self._update_master_state()
        except Exception:
            _LOGGER.error(
                "Gaming Status: %s failed to update", self.entity_id, exc_info=True
            )

    async def _update_master_state(self):
        _LOGGER.debug(
            "Gaming Status: %s update starting, checking %d platform(s)",
            self.entity_id,
            len(self._platform_sensors),
        )
        active_sensor_id = None
        active_state = None
        total_daily_seconds = 0
        total_weekly_seconds = 0
        total_rolling_weekly_hours = 0.0
        total_weekly_seconds_last_week = 0
        most_recent_ts = None
        most_recent_sensor = None
        most_recent_key = None

        # Trackers for the new Dual-Window Rich Data attributes
        master_rolling_breakdown = {}
        master_calendar_breakdown = {}
        master_calendar_breakdown_last_week = {}
        master_history = {}
        master_recent_sessions = []
        master_recent_achievements = []
        master_all_time_hours = 0.0
        master_all_time_seconds_by_game = {}
        master_all_time_sessions = 0
        platform_totals = {}
        max_rolling_duration = 0
        max_rolling_game = None
        max_calendar_duration = 0
        max_calendar_game = None
        gamertags_by_platform = {}

        for platform_sensor_id, p_key in self._platform_sensors.items():
            platform_state = self.hass.states.get(platform_sensor_id)
            if not platform_state:
                _LOGGER.debug(
                    "Gaming Status: %s -- %s (%s) not found in hass.states",
                    self.entity_id,
                    platform_sensor_id,
                    p_key,
                )
                continue
            _LOGGER.debug(
                "Gaming Status: %s -- %s (%s) state=%r timer_status=%r",
                self.entity_id,
                platform_sensor_id,
                p_key,
                platform_state.state,
                platform_state.attributes.get("timer_status"),
            )

            gamertag = platform_state.attributes.get("gamertag")
            if gamertag:
                gamertags_by_platform[p_key] = gamertag

            d_time = platform_state.attributes.get("daily_play_time")
            w_time = platform_state.attributes.get("weekly_play_time")
            wl_time = platform_state.attributes.get("weekly_play_time_last_week")

            if d_time:
                total_daily_seconds += int(d_time)
            if wl_time:
                total_weekly_seconds_last_week += int(wl_time)

            # Platform Total Tracking
            if w_time:
                total_weekly_seconds += int(w_time)
                platform_totals[p_key] = platform_totals.get(p_key, 0) + int(w_time)

            # Aggregate Rolling Breakdowns
            r_breakdown = platform_state.attributes.get("rolling_weekly_breakdown", {})
            for game, duration in r_breakdown.items():
                master_rolling_breakdown[game] = (
                    master_rolling_breakdown.get(game, 0) + duration
                )

            # Aggregate Calendar Breakdowns
            c_breakdown = platform_state.attributes.get("calendar_weekly_breakdown", {})
            for game, duration in c_breakdown.items():
                master_calendar_breakdown[game] = (
                    master_calendar_breakdown.get(game, 0) + duration
                )

            # Aggregate last calendar week's breakdown (same shape as
            # calendar_weekly_breakdown above, one week behind)
            cl_breakdown = platform_state.attributes.get(
                "calendar_weekly_breakdown_last_week", {}
            )
            for game, duration in cl_breakdown.items():
                master_calendar_breakdown_last_week[game] = (
                    master_calendar_breakdown_last_week.get(game, 0) + duration
                )

            # Aggregate per-day game history
            for date_str, game_breakdown in platform_state.attributes.get(
                "play_history", {}
            ).items():
                if isinstance(game_breakdown, dict):
                    day = master_history.setdefault(date_str, {})
                    for game, seconds in game_breakdown.items():
                        day[game] = day.get(game, 0) + int(seconds)

            # Aggregate recent sessions
            master_recent_sessions.extend(
                platform_state.attributes.get("recent_sessions", [])
            )

            # Aggregate recent achievement/trophy unlocks
            master_recent_achievements.extend(
                platform_state.attributes.get("recent_achievements", [])
            )

            # Aggregate all-time (lifetime) stats. Total hours/session count are
            # summed directly from each platform's exact numbers; only the
            # top-games ranking is derived from (necessarily bounded) candidate
            # lists, so a game split across platforms can rarely be
            # under-ranked here even though the total is always exact.
            master_all_time_hours += (
                platform_state.attributes.get("all_time_total_hours", 0) or 0
            )
            master_all_time_sessions += (
                platform_state.attributes.get("all_time_session_count", 0) or 0
            )
            for game_entry in platform_state.attributes.get("all_time_top_games", []):
                game_name = game_entry.get("game")
                if game_name:
                    master_all_time_seconds_by_game[game_name] = (
                        master_all_time_seconds_by_game.get(game_name, 0)
                        + game_entry.get("hours", 0) * 3600
                    )

            # Find Longest Sessions
            r_longest = platform_state.attributes.get(
                "rolling_longest_session_details", {}
            )
            r_dur = r_longest.get("duration", 0)
            if r_dur > max_rolling_duration:
                max_rolling_duration = r_dur
                max_rolling_game = r_longest.get("game")

            c_longest = platform_state.attributes.get(
                "calendar_longest_session_details", {}
            )
            c_dur = c_longest.get("duration", 0)
            if c_dur > max_calendar_duration:
                max_calendar_duration = c_dur
                max_calendar_game = c_longest.get("game")

            ts_str = platform_state.attributes.get("last_online_valid_timestamp")
            if ts_str:
                try:
                    ts = parser.isoparse(ts_str)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if most_recent_ts is None or ts > most_recent_ts:
                        most_recent_ts = ts
                        most_recent_sensor = platform_state
                        most_recent_key = p_key
                except (ValueError, OverflowError, TypeError):
                    pass

            state_value = platform_state.state
            idle_states = PLATFORM_CONFIG.get(p_key, {}).get("idle_states", [])

            # Only process if NOT offline/unknown AND NOT in the idle list
            if (
                state_value.lower()
                not in ["offline", "source missing", "unavailable", "unknown"]
                and state_value not in idle_states
            ):
                t_status = platform_state.attributes.get("timer_status", "")

                # Ignore sensors that have explicitly yielded to consoles
                if "Active Elsewhere" not in t_status:
                    if not active_state or _candidate_wins_handoff(
                        platform_state,
                        active_state,
                        self._same_game_prefix_words,
                        self._handoff_grace_seconds,
                    ):
                        active_sensor_id = platform_sensor_id
                        active_state = platform_state

        # Different platforms can report the same game with different
        # capitalization ("Roblox" vs "ROBLOX"), which would otherwise show up
        # here as two games. Merge them for the Master sensor's own attributes
        # only: each platform sensor's stored data is untouched, and Title
        # Overrides still apply per platform before anything is stored. A
        # Title Override's display name is preferred as the merged spelling,
        # then the spelling with the most playtime.
        spelling_weight = {}
        for game_seconds in (
            master_all_time_seconds_by_game,
            master_rolling_breakdown,
            master_calendar_breakdown,
            master_calendar_breakdown_last_week,
            *master_history.values(),
        ):
            for game, seconds in game_seconds.items():
                spelling_weight[game] = spelling_weight.get(game, 0) + (seconds or 0)
        for entry in (*master_recent_sessions, *master_recent_achievements):
            game = entry.get("game") if isinstance(entry, dict) else None
            if game and game not in spelling_weight:
                spelling_weight[game] = 0
        spellings = case_variant_spellings(
            spelling_weight, utils.GAME_TITLE_OVERRIDES.values()
        )
        if spellings:
            master_rolling_breakdown = merge_case_variants(
                master_rolling_breakdown, spellings
            )
            master_calendar_breakdown = merge_case_variants(
                master_calendar_breakdown, spellings
            )
            master_calendar_breakdown_last_week = merge_case_variants(
                master_calendar_breakdown_last_week, spellings
            )
            master_all_time_seconds_by_game = merge_case_variants(
                master_all_time_seconds_by_game, spellings
            )
            master_history = {
                day: merge_case_variants(games, spellings)
                for day, games in master_history.items()
            }
            # Copies, not in-place edits: these dicts belong to the platform
            # sensors' own state attributes.
            master_recent_sessions = [
                {**s, "game": spellings[s["game"]]}
                if isinstance(s, dict) and s.get("game") in spellings
                else s
                for s in master_recent_sessions
            ]
            master_recent_achievements = [
                {**a, "game": spellings[a["game"]]}
                if isinstance(a, dict) and a.get("game") in spellings
                else a
                for a in master_recent_achievements
            ]
            max_rolling_game = spellings.get(max_rolling_game, max_rolling_game)
            max_calendar_game = spellings.get(max_calendar_game, max_calendar_game)

        # Compute rolling_weekly_hours directly from master_history (play_history aggregated
        # from all platform sensors, including today's live _weekly_game_breakdown).
        # Platform sensors do not expose a rolling_weekly_hours attribute, so reading it
        # from them always returns 0 — this is the authoritative calculation instead.
        # days=6 with an inclusive >= below is a true 7 days (today + 6 prior),
        # matching the cards' own window. days=7 here was an off-by-one that
        # made the legend total cover 8 days while the bars covered 7.
        rolling_cutoff = (dt_util.as_local(dt_util.now()) - timedelta(days=6)).date()
        rolling_secs = 0
        for _date_str, _day_data in master_history.items():
            try:
                if _parse_day(_date_str) >= rolling_cutoff:
                    rolling_secs += sum(int(v) for v in _day_data.values())
            except (ValueError, OverflowError, TypeError, AttributeError):
                pass
        total_rolling_weekly_hours = round(rolling_secs / 3600, 2)

        # --- Generate Formatted Rich Data Attributes ---
        # 1. Top Games Breakdowns
        sort_rolling = dict(
            sorted(
                master_rolling_breakdown.items(), key=lambda item: item[1], reverse=True
            )
        )
        fmt_rolling_breakdown = {
            k: utils._format_time(v) for k, v in sort_rolling.items() if v >= 60
        }
        raw_rolling_breakdown = {
            k: round(v / 3600, 2) for k, v in sort_rolling.items() if v >= 60
        }  # For Charting

        sort_calendar = dict(
            sorted(
                master_calendar_breakdown.items(),
                key=lambda item: item[1],
                reverse=True,
            )
        )
        fmt_calendar_breakdown = {
            k: utils._format_time(v) for k, v in sort_calendar.items() if v >= 60
        }
        raw_calendar_breakdown = {
            k: round(v / 3600, 2) for k, v in sort_calendar.items() if v >= 60
        }  # For Charting

        sort_calendar_last_week = dict(
            sorted(
                master_calendar_breakdown_last_week.items(),
                key=lambda item: item[1],
                reverse=True,
            )
        )
        raw_calendar_breakdown_last_week = {
            k: round(v / 3600, 2) for k, v in sort_calendar_last_week.items() if v >= 60
        }  # Exact per-game match for total_weekly_hours_last_week -- used by the weekly report

        # 2. Platform Split (Percentages)
        platform_split = {}
        if total_weekly_seconds > 0:
            grouped_totals = {}
            # Step 1: Combine the raw seconds by their shared analytic group
            for plat, plat_secs in platform_totals.items():
                if plat_secs > 0:
                    config = PLATFORM_CONFIG.get(plat, {})
                    # Pull the analytic group, gracefully falling back to the suffix if missing
                    group_name = config.get(
                        "group", config.get("name_suffix", plat.title())
                    )
                    grouped_totals[group_name] = (
                        grouped_totals.get(group_name, 0) + plat_secs
                    )

            # Step 2: Calculate the percentages from the grouped totals
            for group_name, combined_secs in grouped_totals.items():
                pct = round((combined_secs / total_weekly_seconds) * 100)
                platform_split[group_name] = f"{pct}%"

        # 3. Longest Session Outputs
        rolling_longest_text = "None"
        if max_rolling_game and max_rolling_duration >= 60:
            rolling_longest_text = (
                f"{max_rolling_game} ({utils._format_time(max_rolling_duration)})"
            )

        calendar_longest_text = "None"
        if max_calendar_game and max_calendar_duration >= 60:
            calendar_longest_text = (
                f"{max_calendar_game} ({utils._format_time(max_calendar_duration)})"
            )

        # --- Parental Calculation Logic ---
        daily_play_limit_minutes = 0
        remaining_play_time_minutes = 0
        st_rule = self._parental_rules.get("screen_time", {})
        if st_rule.get("enabled"):
            daily_play_limit_minutes = daily_limit(self.hass, self.player_name, st_rule)
            spent = int(total_daily_seconds / 60)
            remaining_play_time_minutes = max(0, daily_play_limit_minutes - spent)

        rating_exceeded = False
        current_game_rating = None
        rt_rule = self._parental_rules.get("ratings", {})
        if rt_rule.get("enabled") and active_state:
            rating_info = active_state.attributes.get("game_content_rating") or {}
            age_floor = rating_info.get("age_floor")
            max_age_floor = rt_rule.get("max_age_floor")
            current_game_rating = rating_info.get("esrb") or rating_info.get("pegi")
            if (
                age_floor is not None
                and max_age_floor is not None
                and age_floor > int(max_age_floor)
            ):
                rating_exceeded = True

        total_daily_hours = round(total_daily_seconds / 3600, 2)
        total_weekly_hours = round(total_weekly_seconds / 3600, 2)
        total_rolling_weekly_hours = round(total_rolling_weekly_hours, 2)
        total_weekly_hours_last_week = round(total_weekly_seconds_last_week / 3600, 2)

        new_state_value = "Offline"
        new_icon = "mdi:controller"
        new_entity_picture = None
        new_attrs = {}

        if active_state:
            new_state_value = active_state.state
            new_entity_picture = active_state.attributes.get("entity_picture")
            platform_key = self._platform_sensors.get(active_sensor_id, "gaming")
            active_launcher = active_state.attributes.get("launcher")
            pretty_platform_name = _platform_display_name(platform_key, active_launcher)

            new_attrs = {
                "secondary": active_state.attributes.get("secondary", ""),
                "active_platform": pretty_platform_name,
                "active_platform_key": _effective_platform_key(
                    platform_key, active_launcher
                ),
                "game_cover_art": active_state.attributes.get("game_cover_art"),
                "game_hero_art": active_state.attributes.get("game_hero_art"),
                "game_logo_art": active_state.attributes.get("game_logo_art"),
                "game_icon_art": active_state.attributes.get("game_icon_art"),
                "game_dominant_color": active_state.attributes.get(
                    "game_dominant_color"
                ),
                "game_content_rating": active_state.attributes.get(
                    "game_content_rating"
                ),
                "current_game_rating": current_game_rating,
                "rating_exceeded": rating_exceeded,
                "current_game": active_state.attributes.get("current_game"),
                "play_start_time": active_state.attributes.get("play_start_time"),
                "last_online_valid_timestamp": active_state.attributes.get(
                    "last_online_valid_timestamp"
                ),
                "total_daily_hours": total_daily_hours,
                "total_weekly_hours": total_weekly_hours,
                "rolling_weekly_hours": total_rolling_weekly_hours,
                "total_weekly_hours_last_week": total_weekly_hours_last_week,
                "last_played_game": active_state.attributes.get("last_played_game"),
                "entity_picture": new_entity_picture,
                "daily_play_limit_minutes": daily_play_limit_minutes,
                "remaining_play_time_minutes": remaining_play_time_minutes,
                "weekly_breakdown": fmt_rolling_breakdown,
                "rolling_weekly_breakdown": fmt_rolling_breakdown,
                "calendar_weekly_breakdown": fmt_calendar_breakdown,
                "raw_rolling_breakdown": raw_rolling_breakdown,
                "raw_calendar_breakdown": raw_calendar_breakdown,
                "raw_calendar_breakdown_last_week": raw_calendar_breakdown_last_week,
                "platform_split": platform_split,
                "longest_session": rolling_longest_text,
                "rolling_longest_session": rolling_longest_text,
                "calendar_longest_session": calendar_longest_text,
            }
            if platform_key in PLATFORM_CONFIG:
                new_icon = _platform_icon(platform_key, active_launcher)
        elif most_recent_sensor:
            recent_launcher = most_recent_sensor.attributes.get("launcher")
            pretty_name = (
                _platform_display_name(most_recent_key, recent_launcher)
                if most_recent_key in PLATFORM_CONFIG
                else "Gaming"
            )
            new_entity_picture = most_recent_sensor.attributes.get("entity_picture")

            new_attrs = {
                "secondary": most_recent_sensor.attributes.get("secondary", "Offline"),
                "active_platform": pretty_name,
                "active_platform_key": _effective_platform_key(
                    most_recent_key, recent_launcher
                ),
                "game_cover_art": most_recent_sensor.attributes.get("game_cover_art"),
                "game_hero_art": most_recent_sensor.attributes.get("game_hero_art"),
                "game_logo_art": most_recent_sensor.attributes.get("game_logo_art"),
                "game_icon_art": most_recent_sensor.attributes.get("game_icon_art"),
                "game_dominant_color": most_recent_sensor.attributes.get(
                    "game_dominant_color"
                ),
                "game_content_rating": most_recent_sensor.attributes.get(
                    "game_content_rating"
                ),
                "current_game_rating": None,
                "rating_exceeded": False,
                "last_played_game": most_recent_sensor.attributes.get(
                    "last_played_game"
                ),
                "last_online_valid_timestamp": most_recent_sensor.attributes.get(
                    "last_online_valid_timestamp"
                ),
                "total_daily_hours": total_daily_hours,
                "total_weekly_hours": total_weekly_hours,
                "rolling_weekly_hours": total_rolling_weekly_hours,
                "total_weekly_hours_last_week": total_weekly_hours_last_week,
                "entity_picture": new_entity_picture,
                "daily_play_limit_minutes": daily_play_limit_minutes,
                "remaining_play_time_minutes": remaining_play_time_minutes,
                "weekly_breakdown": fmt_rolling_breakdown,
                "rolling_weekly_breakdown": fmt_rolling_breakdown,
                "calendar_weekly_breakdown": fmt_calendar_breakdown,
                "raw_rolling_breakdown": raw_rolling_breakdown,
                "raw_calendar_breakdown": raw_calendar_breakdown,
                "raw_calendar_breakdown_last_week": raw_calendar_breakdown_last_week,
                "platform_split": platform_split,
                "longest_session": rolling_longest_text,
                "rolling_longest_session": rolling_longest_text,
                "calendar_longest_session": calendar_longest_text,
            }
            lp = new_attrs.get("last_played_game")
            if lp and str(lp).lower() == "offline":
                new_attrs["last_played_game"] = None
            if most_recent_key in PLATFORM_CONFIG:
                new_icon = _platform_icon(most_recent_key, recent_launcher)
        else:
            new_attrs = {
                "secondary": "Offline",
                "game_cover_art": self._attr_extra_state_attributes.get(
                    "game_cover_art"
                ),
                "game_hero_art": self._attr_extra_state_attributes.get("game_hero_art"),
                "game_logo_art": self._attr_extra_state_attributes.get("game_logo_art"),
                "game_icon_art": self._attr_extra_state_attributes.get("game_icon_art"),
                "game_dominant_color": self._attr_extra_state_attributes.get(
                    "game_dominant_color"
                ),
                "game_content_rating": self._attr_extra_state_attributes.get(
                    "game_content_rating"
                ),
                "current_game_rating": None,
                "rating_exceeded": False,
                "last_played_game": self._attr_extra_state_attributes.get(
                    "last_played_game"
                ),
                "last_online_valid_timestamp": self._attr_extra_state_attributes.get(
                    "last_online_valid_timestamp"
                ),
                "total_daily_hours": total_daily_hours,
                "total_weekly_hours": total_weekly_hours,
                "rolling_weekly_hours": total_rolling_weekly_hours,
                "total_weekly_hours_last_week": total_weekly_hours_last_week,
                "entity_picture": self._attr_extra_state_attributes.get(
                    "entity_picture"
                ),
                "daily_play_limit_minutes": daily_play_limit_minutes,
                "remaining_play_time_minutes": remaining_play_time_minutes,
                "weekly_breakdown": fmt_rolling_breakdown,
                "rolling_weekly_breakdown": fmt_rolling_breakdown,
                "calendar_weekly_breakdown": fmt_calendar_breakdown,
                "raw_rolling_breakdown": raw_rolling_breakdown,
                "raw_calendar_breakdown": raw_calendar_breakdown,
                "raw_calendar_breakdown_last_week": raw_calendar_breakdown_last_week,
                "platform_split": platform_split,
                "longest_session": rolling_longest_text,
                "rolling_longest_session": rolling_longest_text,
                "calendar_longest_session": calendar_longest_text,
            }

        new_attrs["play_history"] = dict(sorted(master_history.items()))
        new_attrs["recent_sessions"] = sorted(
            master_recent_sessions,
            key=lambda r: r.get("start_time") or "",
            reverse=True,
        )[:MAX_RECENT_SESSIONS]
        # A flat global sort+cap here would let one much-more-active platform
        # (e.g. Xbox generating 30+ recent unlocks) completely starve a
        # quieter one (e.g. PlayStation, untouched in months) out of every
        # single slot -- even though the quiet platform's own history is
        # perfectly intact, just never recent enough to compete globally.
        # Guarantee each platform present a minimum reserved share of the
        # cap first; only the leftover budget is filled by pure recency.
        achievements_by_platform = {}
        for entry in master_recent_achievements:
            achievements_by_platform.setdefault(entry.get("platform"), []).append(entry)
        guaranteed_achievements = []
        leftover_achievements = []
        for platform_entries in achievements_by_platform.values():
            platform_entries.sort(
                key=lambda a: a.get("unlocked_at") or "", reverse=True
            )
            guaranteed_achievements.extend(
                platform_entries[:MASTER_RECENT_ACHIEVEMENTS_RESERVED_PER_PLATFORM]
            )
            leftover_achievements.extend(
                platform_entries[MASTER_RECENT_ACHIEVEMENTS_RESERVED_PER_PLATFORM:]
            )
        leftover_achievements.sort(
            key=lambda a: a.get("unlocked_at") or "", reverse=True
        )
        remaining_budget = max(
            0, MAX_RECENT_ACHIEVEMENT_UNLOCKS - len(guaranteed_achievements)
        )
        final_achievements = (
            guaranteed_achievements + leftover_achievements[:remaining_budget]
        )
        final_achievements.sort(key=lambda a: a.get("unlocked_at") or "", reverse=True)
        new_attrs["recent_achievements"] = final_achievements
        new_attrs["all_time_total_hours"] = round(master_all_time_hours, 1)
        new_attrs["all_time_session_count"] = master_all_time_sessions
        new_attrs["all_time_top_games"] = top_n_games(
            master_all_time_seconds_by_game, MAX_ALL_TIME_TOP_GAMES
        )
        new_attrs["color_extraction_enabled"] = utils.ENABLE_VIBRANT_COLOR
        new_attrs["achievement_tracking_enabled"] = self._achievement_tracking_enabled

        # Exposed both per-platform (for cards that know which platform
        # they care about) and as a single convenience field for cards
        # with no platform context. The convenience field tracks whoever
        # is actually active right now (active_state), falling back to
        # whoever was most recently active (most_recent_sensor) while
        # offline -- reusing the exact same winner-selection this method
        # already computed above for game art/rating, rather than a
        # fixed platform priority, so it matches what a player is (or
        # was last) actually doing instead of always preferring Steam.
        new_attrs["steam_gamertag"] = gamertags_by_platform.get("steam")
        new_attrs["xbox_gamertag"] = gamertags_by_platform.get("xbox")
        new_attrs["psn_gamertag"] = gamertags_by_platform.get("playstation")
        new_attrs["nintendo_gamertag"] = gamertags_by_platform.get("nintendo")
        new_attrs["discord_gamertag"] = gamertags_by_platform.get("discord")
        new_attrs["gsa_gamertag"] = gamertags_by_platform.get("gsa")
        # Epic/GOG/Ubisoft have no platform sensor; their account names come
        # from the player's library scan (see device.library_gamertag).
        for library_platform in LIBRARY_GAMERTAG_PLATFORMS:
            new_attrs[f"{library_platform}_gamertag"] = library_gamertag(
                self.hass, self._player_name, library_platform
            )
        new_attrs["gamertag"] = (
            active_state.attributes.get("gamertag") if active_state else None
        ) or (
            most_recent_sensor.attributes.get("gamertag")
            if most_recent_sensor
            else None
        )

        if (
            self._attr_native_value == new_state_value
            and self._attr_icon == new_icon
            and self._attr_entity_picture == new_entity_picture
            and self._attr_extra_state_attributes == new_attrs
        ):
            return

        self._attr_native_value = new_state_value
        self._attr_icon = new_icon
        self._attr_entity_picture = new_entity_picture
        self._attr_extra_state_attributes = new_attrs
        self.async_write_ha_state()


# ------------------------------------------------------------------
# 3. GLOBAL ONLINE COUNT SENSOR
# ------------------------------------------------------------------


class GlobalOnlineCountSensor(SensorEntity):
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass, players):
        self.hass = hass
        self._attr_name = "Players Online"
        self._attr_unique_id = "gaming_status_players_online_count_v2"
        self.entity_id = "sensor.gaming_status_players_online"
        self._attr_icon = "mdi:account-group"
        self._attr_device_info = hub_device_info()
        self._attr_native_value = 0
        self._own_masters = []
        for player_name in players:
            safe_owner = safe_owner_slug(player_name)
            self._own_masters.append(f"sensor.gaming_status_{safe_owner}_master")

    async def async_added_to_hass(self):
        from .shared_players import async_track_masters

        await super().async_added_to_hass()
        # Friends' players (shared through Gaming Status Server) count too,
        # and come and go without a reload.
        self.async_on_remove(
            async_track_masters(
                self.hass, self._own_masters, self._async_master_changed
            )
        )
        self._update_count()

    @callback
    def _async_master_changed(self, event):
        self._update_count()

    def _update_count(self):
        from .shared_players import all_masters

        count = 0
        active_games = []
        for entity_id in all_masters(self.hass, self._own_masters):
            state = self.hass.states.get(entity_id)
            if state and state.state.lower() not in [
                "offline",
                "unavailable",
                "unknown",
                "source missing",
            ]:
                count += 1
                active_games.append(state.state)
        new_games_str = ", ".join(active_games) if active_games else "None"
        current_games_str = getattr(self, "_attr_extra_state_attributes", {}).get(
            "active_games", "None"
        )
        if self._attr_native_value == count and current_games_str == new_games_str:
            return
        self._attr_native_value = count
        self._attr_extra_state_attributes = {"active_games": new_games_str}
        self.async_write_ha_state()


# ------------------------------------------------------------------
# 4. PC SUB-MASTER SENSOR
# ------------------------------------------------------------------


class PCGamingSensor(RestoreSensor):
    _attr_should_poll = False
    _attr_icon = "mdi:monitor"

    # Exclude bulky/volatile attributes from the recorder database (same
    # rationale as PersistentStatusSensor/MasterGamingSensor's equivalents).
    _unrecorded_attributes = frozenset(
        {
            "secondary",
            "game_cover_art",
            "game_hero_art",
            "game_logo_art",
            "game_icon_art",
            "entity_picture",
            "last_online_valid_timestamp",
            "current_game",
            "game_dominant_color",
            "game_content_rating",
            "rolling_weekly_breakdown",
            "calendar_weekly_breakdown",
            "play_history",
            "recent_sessions",
            "recent_achievements",
            "active_platform",
            "active_platform_key",
            "last_played_game",
            "play_start_time",
            "daily_play_time",
            "weekly_play_time",
            "weekly_play_time_last_week",
            "color_extraction_enabled",
            "achievement_tracking_enabled",
            "gamertag",
        }
    )

    def __init__(
        self,
        hass,
        name,
        pc_entities,
        same_game_prefix_words=DEFAULT_SAME_GAME_PREFIX_WORDS,
        handoff_grace_seconds=DEFAULT_MASTER_HANDOFF_GRACE_SECONDS,
        device_info=None,
        achievement_tracking_enabled=True,
        pc_platform_keys=None,
    ):
        self.hass = hass
        self._pc_entities = pc_entities
        self._pc_platform_keys = pc_platform_keys or {}
        self._same_game_prefix_words = same_game_prefix_words
        self._handoff_grace_seconds = handoff_grace_seconds
        self._achievement_tracking_enabled = achievement_tracking_enabled
        safe_owner = safe_owner_slug(name)
        self._attr_name = f"{name} PC"
        self._attr_unique_id = f"gaming_status_{safe_owner}_pc_v2"
        self.entity_id = f"sensor.gaming_status_{safe_owner}_pc"
        self._attr_device_info = device_info
        self._attr_native_value = "Offline"
        self._attr_extra_state_attributes = {}
        self._attr_entity_picture = None
        # Monotonic time of the last recompute; lets the 30s safety-net poll
        # skip when the state listener already refreshed us moments ago.
        self._last_pc_update = 0.0

        # Coalesces a burst of near-simultaneous triggers -- from either the
        # state-change listener or the 30s poll below firing close together
        # -- into one recompute+state-write instead of one per trigger.
        # immediate=True means a single, isolated change still updates
        # right away; see MasterGamingSensor's identical debouncer for the
        # full rationale.
        self._update_debouncer = Debouncer(
            hass,
            _LOGGER,
            cooldown=1.0,
            immediate=True,
            function=self._update_pc_state_safe,
        )

    def _platform_of(self, entity_id):
        """Platform key ("steam", "gsa", ...) of one of this player's PC
        platform sensors: from setup, which knows it, rather than parsed from
        the entity id, which Home Assistant may have suffixed ("_2")."""
        return self._pc_platform_keys.get(entity_id) or entity_id.split("_")[-1]

    async def async_added_to_hass(self):
        """Run when the entity is added to Home Assistant to restore state."""
        await super().async_added_to_hass()

        # Pull the last known state from the Home Assistant database
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in [STATE_UNKNOWN, STATE_UNAVAILABLE]:
            self._attr_native_value = last_state.state
            self._attr_extra_state_attributes = dict(last_state.attributes)
            self._attr_entity_picture = last_state.attributes.get("entity_picture")

        # Start listening for live changes
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._pc_entities, self._async_pc_changed
            )
        )
        # Periodic poll as a safety net — catches any state change events that were missed
        # during startup, reload, or edge cases (gsa/playnite sensors can be slow to fire)
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_pc_poll, timedelta(seconds=30)
            )
        )
        self.async_on_remove(self._update_debouncer.async_shutdown)
        await self._update_pc_state_safe()

        # FORCE UPDATE: Wait for HA to finish booting, pause 5 seconds, then check platforms again
        from homeassistant.helpers.start import async_at_started

        async def _force_delayed_update(_hass=None):
            await asyncio.sleep(5)
            await self._update_pc_state_safe()

        # Runs right away on a reload (HA already started), otherwise once HA
        # has started. Unlike a bare async_listen_once, the listener is
        # removed if this sensor is removed first (a reload during startup),
        # so it can't fire on a removed entity.
        self.async_on_remove(async_at_started(self.hass, _force_delayed_update))

    @callback
    def _async_pc_changed(self, event):
        self.hass.async_create_task(self._update_debouncer.async_call())

    @callback
    def _async_pc_poll(self, now=None):
        # During play the contributing sensors write every ~30s, so the
        # listener has usually just recomputed; only poll when it hasn't.
        if time.monotonic() - self._last_pc_update < 25:
            return
        self.hass.async_create_task(self._update_debouncer.async_call())

    async def _update_pc_state_safe(self):
        """Wraps _update_pc_state so unexpected/malformed data on any one
        contributing platform sensor can't silently freeze this aggregator
        at whatever it last wrote -- a crash here is always a real bug
        worth surfacing loudly, not a transient condition to swallow
        quietly."""
        try:
            await self._update_pc_state()
        except Exception:
            _LOGGER.error(
                "Gaming Status: %s failed to update", self.entity_id, exc_info=True
            )

    async def _update_pc_state(self):
        self._last_pc_update = time.monotonic()
        _LOGGER.debug(
            "Gaming Status: %s update starting, checking %d entity(ies)",
            self.entity_id,
            len(self._pc_entities),
        )
        # Fetched once and reused by every loop below instead of re-calling
        # hass.states.get() for the same handful of entities up to 4 times
        # per update pass.
        pc_states = {
            entity_id: self.hass.states.get(entity_id)
            for entity_id in self._pc_entities
        }

        # Gamertag must only reflect whichever PC platform is actually the
        # winning (active, or most-recently-active) one -- not shown
        # unconditionally. Mirrors MasterGamingSensor's own
        # gamertags_by_platform pattern; playnite naturally contributes
        # None here since its own _get_platform_data never sets one (gsa
        # contributes the Agent's Profile Name). winning_platform is set below by whichever of the three
        # branches actually has one; it stays None for the
        # fully-offline-with-no-history branch, which correctly means "no
        # gamertag" too.
        gamertags_by_platform = {}
        for entity_id, state in pc_states.items():
            if state:
                gamertags_by_platform[self._platform_of(entity_id)] = (
                    state.attributes.get("gamertag")
                )
        winning_platform = None

        # Snapshot of the previously-published state, so a poll that ends up
        # producing identical output can skip the write -- same no-change
        # guard MasterGamingSensor's equivalent aggregation already has.
        old_native_value = self._attr_native_value
        old_icon = self._attr_icon
        old_entity_picture = self._attr_entity_picture
        old_attrs = dict(self._attr_extra_state_attributes)

        active_state = None
        most_recent_state = None
        most_recent_ts = None

        # Entities are passed in strict priority order (playnite -> gsa -> steam -> discord)
        for entity_id, state in pc_states.items():
            if not state:
                _LOGGER.debug(
                    "Gaming Status: %s -- %s not found in hass.states",
                    self.entity_id,
                    entity_id,
                )
                continue
            _LOGGER.debug(
                "Gaming Status: %s -- %s state=%r timer_status=%r",
                self.entity_id,
                entity_id,
                state.state,
                state.attributes.get("timer_status"),
            )

            # Track most recent for offline fallback
            # NEW: Only treat as an offline fallback if the integration isn't actively tracking a live or paused game
            t_status = state.attributes.get("timer_status", "") or ""
            if (
                "Running" not in t_status
                and "Paused" not in t_status
                and "Active Elsewhere" not in t_status
            ):
                ts_str = state.attributes.get("last_online_valid_timestamp")
                if ts_str:
                    try:
                        ts = parser.isoparse(ts_str)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=UTC)
                        if most_recent_ts is None or ts > most_recent_ts:
                            most_recent_ts = ts
                            most_recent_state = state
                    except (ValueError, OverflowError, TypeError):
                        pass

            # Set active state (smart conflict resolution)
            if state.state.lower() not in [
                "offline",
                "unavailable",
                "unknown",
                "source missing",
            ]:
                t_status = state.attributes.get("timer_status", "")
                if "Active Elsewhere" not in t_status:
                    if not active_state or _candidate_wins_handoff(
                        state,
                        active_state,
                        self._same_game_prefix_words,
                        self._handoff_grace_seconds,
                    ):
                        active_state = state

        if active_state:
            self._attr_native_value = active_state.state

            # Dynamically grab the icon and name from the winning platform
            winning_platform = self._platform_of(active_state.entity_id)
            winning_launcher = active_state.attributes.get("launcher")
            self._attr_icon = _platform_icon(winning_platform, winning_launcher)
            pretty_platform_name = _platform_display_name(
                winning_platform, winning_launcher
            )

            self._attr_extra_state_attributes = {
                "secondary": active_state.attributes.get("secondary", ""),
                "active_platform": pretty_platform_name,
                "active_platform_key": _effective_platform_key(
                    winning_platform, winning_launcher
                ),
                "game_cover_art": active_state.attributes.get("game_cover_art"),
                "game_hero_art": active_state.attributes.get("game_hero_art"),
                "game_logo_art": active_state.attributes.get("game_logo_art"),
                "game_icon_art": active_state.attributes.get("game_icon_art"),
                "game_dominant_color": active_state.attributes.get(
                    "game_dominant_color"
                ),
                "game_content_rating": active_state.attributes.get(
                    "game_content_rating"
                ),
                "current_game": active_state.attributes.get("current_game"),
                "last_played_game": active_state.attributes.get("last_played_game"),
                "play_start_time": active_state.attributes.get("play_start_time"),
            }
            self._attr_entity_picture = active_state.attributes.get("entity_picture")
        else:
            self._attr_native_value = "Offline"
            self._attr_icon = "mdi:monitor"

            # If everything is offline, inherit the 'Last seen...' data from the most recently active PC platform
            if most_recent_state:
                winning_platform = self._platform_of(most_recent_state.entity_id)
                winning_launcher = most_recent_state.attributes.get("launcher")
                pretty_platform_name = _platform_display_name(
                    winning_platform, winning_launcher
                )
                self._attr_icon = _platform_icon(winning_platform, winning_launcher)

                self._attr_extra_state_attributes = {
                    "secondary": most_recent_state.attributes.get(
                        "secondary", "Offline"
                    ),
                    "active_platform": pretty_platform_name,
                    "active_platform_key": _effective_platform_key(
                        winning_platform, winning_launcher
                    ),
                    "game_cover_art": most_recent_state.attributes.get(
                        "game_cover_art"
                    ),
                    "game_hero_art": most_recent_state.attributes.get("game_hero_art"),
                    "game_logo_art": most_recent_state.attributes.get("game_logo_art"),
                    "game_icon_art": most_recent_state.attributes.get("game_icon_art"),
                    "game_dominant_color": most_recent_state.attributes.get(
                        "game_dominant_color"
                    ),
                    "game_content_rating": most_recent_state.attributes.get(
                        "game_content_rating"
                    ),
                    "last_online_valid_timestamp": most_recent_state.attributes.get(
                        "last_online_valid_timestamp"
                    ),
                    "last_played_game": most_recent_state.attributes.get(
                        "last_played_game"
                    ),
                    "play_start_time": None,
                }
                self._attr_entity_picture = most_recent_state.attributes.get(
                    "entity_picture"
                )
            else:
                self._attr_extra_state_attributes = {
                    "secondary": "Offline",
                    "play_start_time": None,
                }

                # Fallback to Steam avatar if completely offline and blank, otherwise grab the first available avatar
                fallback_pic = None
                for entity_id, state in pc_states.items():
                    if state and state.attributes.get("entity_picture"):
                        fallback_pic = state.attributes.get("entity_picture")
                        if "steam" in entity_id:
                            break
                self._attr_entity_picture = fallback_pic

        # Aggregate play time and history from all PC platform sensors
        total_daily = 0
        total_weekly = 0
        total_weekly_last = 0
        merged_rolling = {}
        merged_calendar = {}
        merged_history = {}
        merged_sessions = []
        merged_achievements = []

        for state in pc_states.values():
            if not state:
                continue
            attrs = state.attributes
            try:
                total_daily += int(attrs.get("daily_play_time") or 0)
                total_weekly += int(attrs.get("weekly_play_time") or 0)
                total_weekly_last += int(attrs.get("weekly_play_time_last_week") or 0)
            except (ValueError, TypeError):
                pass
            for game, secs in attrs.get("rolling_weekly_breakdown", {}).items():
                merged_rolling[game] = merged_rolling.get(game, 0) + secs
            for game, secs in attrs.get("calendar_weekly_breakdown", {}).items():
                merged_calendar[game] = merged_calendar.get(game, 0) + secs
            for date_str, day_breakdown in attrs.get("play_history", {}).items():
                if not isinstance(day_breakdown, dict):
                    continue
                if date_str not in merged_history:
                    merged_history[date_str] = {}
                for game, secs in day_breakdown.items():
                    merged_history[date_str][game] = (
                        merged_history[date_str].get(game, 0) + secs
                    )
            merged_sessions.extend(attrs.get("recent_sessions", []))
            merged_achievements.extend(attrs.get("recent_achievements", []))

        self._attr_extra_state_attributes["daily_play_time"] = total_daily
        self._attr_extra_state_attributes["weekly_play_time"] = total_weekly
        self._attr_extra_state_attributes["weekly_play_time_last_week"] = (
            total_weekly_last
        )
        self._attr_extra_state_attributes["rolling_weekly_breakdown"] = merged_rolling
        self._attr_extra_state_attributes["calendar_weekly_breakdown"] = merged_calendar
        self._attr_extra_state_attributes["play_history"] = dict(
            sorted(merged_history.items())
        )
        self._attr_extra_state_attributes["recent_sessions"] = sorted(
            merged_sessions, key=lambda r: r.get("start_time") or "", reverse=True
        )[:MAX_RECENT_SESSIONS]
        # Same per-platform starvation risk as MasterGamingSensor's own
        # cross-platform merge (see _update_master_state) -- a flat global
        # sort+cap here would let one much-more-active PC platform (Steam
        # vs. Playnite) squeeze the other out of every slot entirely.
        achievements_by_platform = {}
        for entry in merged_achievements:
            achievements_by_platform.setdefault(entry.get("platform"), []).append(entry)
        guaranteed_achievements = []
        leftover_achievements = []
        for platform_entries in achievements_by_platform.values():
            platform_entries.sort(
                key=lambda a: a.get("unlocked_at") or "", reverse=True
            )
            guaranteed_achievements.extend(
                platform_entries[:MASTER_RECENT_ACHIEVEMENTS_RESERVED_PER_PLATFORM]
            )
            leftover_achievements.extend(
                platform_entries[MASTER_RECENT_ACHIEVEMENTS_RESERVED_PER_PLATFORM:]
            )
        leftover_achievements.sort(
            key=lambda a: a.get("unlocked_at") or "", reverse=True
        )
        remaining_budget = max(
            0, MAX_RECENT_ACHIEVEMENT_UNLOCKS - len(guaranteed_achievements)
        )
        final_achievements = (
            guaranteed_achievements + leftover_achievements[:remaining_budget]
        )
        final_achievements.sort(key=lambda a: a.get("unlocked_at") or "", reverse=True)
        self._attr_extra_state_attributes["recent_achievements"] = final_achievements
        self._attr_extra_state_attributes["color_extraction_enabled"] = (
            utils.ENABLE_VIBRANT_COLOR
        )
        self._attr_extra_state_attributes["achievement_tracking_enabled"] = (
            self._achievement_tracking_enabled
        )
        self._attr_extra_state_attributes["gamertag"] = gamertags_by_platform.get(
            winning_platform
        )

        if (
            self._attr_native_value == old_native_value
            and self._attr_icon == old_icon
            and self._attr_entity_picture == old_entity_picture
            and self._attr_extra_state_attributes == old_attrs
        ):
            return

        self.async_write_ha_state()


async def async_setup_entry(hass, config_entry, async_add_entities):
    # Friends' players, shared through Gaming Status Server, are added to
    # this platform as they arrive (shared_players.py).
    from .shared_players import ADD_ENTITIES_KEY

    hass.data.setdefault(DOMAIN, {}).setdefault(ADD_ENTITIES_KEY, {})["sensor"] = (
        async_add_entities
    )
    opts = config_entry.options
    active_settings = {
        "RESET_HISTORY": opts.get(OPT_RESET_HISTORY, DEFAULT_RESET_HISTORY),
        "GRACE_PERIOD_SECONDS": opts.get(
            OPT_GRACE_PERIOD, DEFAULT_GRACE_PERIOD_SECONDS
        ),
        "AWAY_GRACE_PERIOD_SECONDS": opts.get(
            OPT_AWAY_GRACE_PERIOD, DEFAULT_AWAY_GRACE_PERIOD_SECONDS
        ),
        "GAME_TRANSITION_GRACE_SECONDS": opts.get(
            OPT_TRANSITION_GRACE, DEFAULT_GAME_TRANSITION_GRACE_SECONDS
        ),
        "MIN_SESSION_DURATION": opts.get(OPT_MIN_SESSION, DEFAULT_MIN_SESSION_DURATION),
        "SAME_GAME_PREFIX_WORDS": opts.get(
            OPT_SAME_GAME_PREFIX_WORDS, DEFAULT_SAME_GAME_PREFIX_WORDS
        ),
        "SESSION_START_CONFIRM_SECONDS": opts.get(
            OPT_SESSION_START_CONFIRM, DEFAULT_SESSION_START_CONFIRM_SECONDS
        ),
        "XBOX_SESSION_START_CONFIRM_SECONDS": opts.get(
            OPT_XBOX_SESSION_START_CONFIRM, DEFAULT_XBOX_SESSION_START_CONFIRM_SECONDS
        ),
        "XBOX_GHOST_SESSION_CHECK": opts.get(
            OPT_XBOX_GHOST_SESSION_CHECK, DEFAULT_XBOX_GHOST_SESSION_CHECK
        ),
        "POST_SESSION_SUPPRESSION_SECONDS": opts.get(
            OPT_POST_SESSION_SUPPRESSION, DEFAULT_POST_SESSION_SUPPRESSION_SECONDS
        ),
        "MASTER_HANDOFF_GRACE_SECONDS": opts.get(
            OPT_MASTER_HANDOFF_GRACE, DEFAULT_MASTER_HANDOFF_GRACE_SECONDS
        ),
    }
    raw_overrides = _load_opt_json(opts, OPT_TITLE_OVERRIDES, {})
    utils.GAME_TITLE_OVERRIDES = {
        _normalize_game_name(k): v for k, v in raw_overrides.items()
    }
    # After GAME_TITLE_OVERRIDES: each game is also keyed by its display name.
    utils.ACHIEVEMENT_STORE_OVERRIDES = utils.load_achievement_store_overrides(
        _load_opt_json(opts, OPT_PLAYERS, {})
    )
    raw_rating_overrides = _load_opt_json(opts, OPT_RATING_OVERRIDES, {})
    utils.RATING_OVERRIDES = {
        _normalize_game_name(k): v for k, v in raw_rating_overrides.items()
    }
    raw_grid = _load_opt_json(opts, OPT_CUSTOM_GRID, {})
    utils.CUSTOM_GRID_MAP = {
        _normalize_game_name(k): safe_url(v) for k, v in raw_grid.items() if safe_url(v)
    }
    raw_hero = _load_opt_json(opts, OPT_CUSTOM_HERO, {})
    utils.CUSTOM_HERO_MAP = {
        _normalize_game_name(k): safe_url(v) for k, v in raw_hero.items() if safe_url(v)
    }
    raw_logo = _load_opt_json(opts, OPT_CUSTOM_LOGO, {})
    utils.CUSTOM_LOGO_MAP = {
        _normalize_game_name(k): safe_url(v) for k, v in raw_logo.items() if safe_url(v)
    }
    raw_icon = _load_opt_json(opts, OPT_CUSTOM_ICON, {})
    utils.CUSTOM_ICON_MAP = {
        _normalize_game_name(k): safe_url(v) for k, v in raw_icon.items() if safe_url(v)
    }
    raw_colors = _load_opt_json(opts, OPT_CUSTOM_COLORS, {})
    utils.GAME_COLOR_OVERRIDES = {
        _normalize_game_name(k): v.strip()
        for k, v in raw_colors.items()
        if re.fullmatch(
            # "#" is optional -- notifier._hex_to_int already accepts a
            # color with or without it (it does its own .lstrip("#")).
            r"#?(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})",
            v.strip(),
        )
    }
    raw_cleanups = _load_opt_json(opts, OPT_TITLE_CLEANUPS, [])
    utils.TITLE_CLEANUPS = raw_cleanups
    utils.compile_title_cleanups()
    utils.set_steamgriddb_api_key(
        hass, config_entry.data.get(CONF_STEAMGRIDDB_API_KEY, "")
    )
    utils.USE_LOCAL_CACHE = opts.get(OPT_USE_CACHE, DEFAULT_USE_CACHE)
    utils.ENABLE_NATIVE_RATINGS = opts.get(
        OPT_ENABLE_NATIVE_RATINGS, DEFAULT_ENABLE_NATIVE_RATINGS
    )
    utils.ENABLE_ACHIEVEMENT_TRACKING = opts.get(
        OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
    )
    utils.STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE = (
        config_entry.data.get(CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE, "") or None
    )
    utils.PSN_NPSSO_OVERRIDE = (
        config_entry.data.get(CONF_PSN_NPSSO_OVERRIDE, "") or None
    )
    utils.ACHIEVEMENT_RECHECK_SECONDS = max(
        MIN_ACHIEVEMENT_RECHECK_SECONDS,
        opts.get(OPT_ACHIEVEMENT_RECHECK_SECONDS, DEFAULT_ACHIEVEMENT_RECHECK_SECONDS),
    )

    # --- HARDWARE SAFETY NET ---
    # Detect Raspberry Pi hardware to prevent SD card I/O lockups during color extraction
    is_pi = await utils.is_raspberry_pi(hass)

    dynamic_color_default = False if is_pi else DEFAULT_EXTRACT_COLOR
    # Color extraction samples pixels from a locally-cached image file, so it
    # can never actually do anything with local caching off -- the stored
    # preference itself is left alone (config_flow.py preserves it across
    # toggling caching on/off) so it comes back once caching is re-enabled,
    # but the *effective* runtime flag (and the color_extraction_enabled
    # attribute derived from it) must reflect what can actually happen now.
    utils.ENABLE_VIBRANT_COLOR = utils.USE_LOCAL_CACHE and opts.get(
        OPT_EXTRACT_COLOR, dynamic_color_default
    )

    utils.CACHE_MAX_FILES = opts.get(OPT_CACHE_MAX_FILES, DEFAULT_CACHE_MAX_FILES)
    utils.CACHE_MAX_DAYS = opts.get(OPT_CACHE_MAX_DAYS, DEFAULT_CACHE_MAX_DAYS)
    global_exclusions = _load_opt_json(opts, OPT_GLOBAL_EXCLUSIONS, [])
    players = _load_opt_json(opts, OPT_PLAYERS, {})
    # Shrinks each player's Steam library-scan budget as more Steam-tracked
    # players are configured, so the AGGREGATE burst against the shared
    # Steam rate limiter (see utils._get_rate_limiter) stays roughly
    # constant regardless of household size -- see const.py for the full
    # rationale.
    total_steam_players = sum(
        1
        for p in players.values()
        if p.get("steam")
        and p.get(
            "enable_library_scan_steam",
            p.get(
                "enable_library_scan",
                opts.get(OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN),
            ),
        )
    )
    steam_scan_budget = max(
        MIN_STEAM_SCAN_BUDGET_PER_PLAYER,
        TARGET_AGGREGATE_STEAM_SCAN_BUDGET // max(1, total_steam_players),
    )
    # Every player with a configured Steam source, regardless of scan/
    # tracking toggles -- unlike total_steam_players above, this is about
    # whether Steam's per-account achievement-data restriction can actually
    # cross-contaminate anyone's data, not about API call budgeting. With
    # only one Steam account in the whole household there's nothing else to
    # cross-contaminate with, so an unprovable/legacy credential resolution
    # stays safe to trust (see utils.resolve_steam_credentials's
    # is_confirmed_owner docstring).
    distinct_steam_accounts = len(
        {p.get("steam") for p in players.values() if p.get("steam")}
    )
    multi_steam_account_household = distinct_steam_accounts > 1

    from .const import OPT_ENABLE_PARENTAL

    if opts.get(OPT_ENABLE_PARENTAL, False):
        parental_rules = _load_opt_json(opts, OPT_PARENTAL, {})
    else:
        parental_rules = {}

    avatar_dir = hass.config.path("www/gaming_status")
    try:
        available_avatars = await hass.async_add_executor_job(os.listdir, avatar_dir)
    except FileNotFoundError:
        available_avatars = []

    ents = []
    registry = er.async_get(hass)

    # --- UNIQUE ID MIGRATION (Self-Healing Duplicates Fix) ---
    for player_name, player_data in players.items():
        safe_owner = safe_owner_slug(player_name)
        for platform in PLAYER_PLATFORMS:
            source_entity_id = platform_source(player_data, platform)
            if source_entity_id:
                old_unique_id = f"gaming_status_{source_entity_id}_tracker_v6"
                new_unique_id = (
                    f"gaming_status_{safe_owner}_{source_entity_id}_tracker_v6"
                )

                old_ent_id = registry.async_get_entity_id(
                    "sensor", DOMAIN, old_unique_id
                )
                new_ent_id = registry.async_get_entity_id(
                    "sensor", DOMAIN, new_unique_id
                )

                if old_ent_id:
                    # If HA created a "_2" ghost during the bad boot, kill it
                    if new_ent_id and old_ent_id != new_ent_id:
                        registry.async_remove(new_ent_id)
                    # Safely migrate the original entity to the new unique ID format
                    try:
                        registry.async_update_entity(
                            old_ent_id, new_unique_id=new_unique_id
                        )
                    except Exception:
                        pass

    # --- PC SENSOR UNIQUE ID SANITIZATION MIGRATION ---
    # PCGamingSensor formerly used an unsanitized safe_owner (only spaces replaced),
    # so player names with &, -, etc. produced invalid unique IDs. Migrate them now.
    for player_name in players.keys():
        old_safe = player_name.lower().replace(" ", "_")
        new_safe = safe_owner_slug(player_name)
        if old_safe == new_safe:
            continue
        old_uid = f"gaming_status_{old_safe}_pc_v2"
        new_uid = f"gaming_status_{new_safe}_pc_v2"
        old_eid = registry.async_get_entity_id("sensor", DOMAIN, old_uid)
        if old_eid:
            ghost = registry.async_get_entity_id("sensor", DOMAIN, new_uid)
            if ghost and ghost != old_eid:
                registry.async_remove(ghost)
            try:
                registry.async_update_entity(
                    old_eid,
                    new_unique_id=new_uid,
                    new_entity_id=f"sensor.gaming_status_{new_safe}_pc",
                )
            except Exception:
                pass

    # --- SAFE_OWNER_SLUG SANITIZATION MIGRATION (invalid entity_id fix) ---
    # safe_owner_slug() previously could produce a slug with adjacent/
    # leading/trailing underscores for a player name with adjacent
    # punctuation (e.g. "Test (Gamertag)" -> "test__gamertag_") -- an
    # invalid Home Assistant entity_id that HA silently re-slugifies at
    # registration today, but has announced it will stop doing (HA
    # 2027.2.0). Neither migration block above catches this: the first
    # migrates an even older, pre-safe_owner_slug format; the second only
    # covers PCGamingSensor. This one covers every remaining entity type
    # plus the two persisted Store files whose filenames also embed the
    # slug, using the exact same "detect old, clear a ghost, rename"
    # shape as the PC block above.
    def _migrate_uid(domain, old_uid, new_uid, new_entity_id):
        old_eid = registry.async_get_entity_id(domain, DOMAIN, old_uid)
        if not old_eid:
            return
        ghost = registry.async_get_entity_id(domain, DOMAIN, new_uid)
        if ghost and ghost != old_eid:
            registry.async_remove(ghost)
        try:
            registry.async_update_entity(
                old_eid, new_unique_id=new_uid, new_entity_id=new_entity_id
            )
        except Exception:
            pass

    async def _migrate_store_file(old_key, new_key):
        # Deliberately conservative: copies the data forward but never
        # deletes the old file, so a subtly-wrong migration can never
        # lose history -- an orphaned few-KB file left behind is a
        # non-issue.
        old_store = Store(hass, 1, old_key)
        old_data = await old_store.async_load()
        if old_data is None:
            return
        new_store = Store(hass, 1, new_key)
        if await new_store.async_load() is not None:
            return
        await new_store.async_save(old_data)

    for player_name, player_data in players.items():
        old_safe = _raw_owner_slug(player_name)
        new_safe = safe_owner_slug(player_name)
        if old_safe == new_safe:
            continue

        for platform in PLAYER_PLATFORMS:
            source_entity_id = platform_source(player_data, platform)
            if not source_entity_id:
                continue
            _migrate_uid(
                "sensor",
                f"gaming_status_{old_safe}_{source_entity_id}_tracker_v6",
                f"gaming_status_{new_safe}_{source_entity_id}_tracker_v6",
                f"sensor.gaming_status_{new_safe}_{platform}",
            )
            await _migrate_store_file(
                f"gaming_status.{old_safe}_{platform}_history",
                f"gaming_status.{new_safe}_{platform}_history",
            )

        _migrate_uid(
            "sensor",
            f"gaming_status_{old_safe}_master_v6",
            f"gaming_status_{new_safe}_master_v6",
            f"sensor.gaming_status_{new_safe}_master",
        )
        _migrate_uid(
            "sensor",
            f"gaming_status_{old_safe}_pc_v2",
            f"gaming_status_{new_safe}_pc_v2",
            f"sensor.gaming_status_{new_safe}_pc",
        )
        for suffix in ("library_summary", "library_last_synced"):
            _migrate_uid(
                "sensor",
                f"gaming_status_{old_safe}_{suffix}",
                f"gaming_status_{new_safe}_{suffix}",
                f"sensor.gaming_status_{new_safe}_{suffix}",
            )
        for platform in ("steam", "xbox", "playstation", "epic", "ubisoft", "gog"):
            _migrate_uid(
                "sensor",
                f"gaming_status_{old_safe}_library_{platform}",
                f"gaming_status_{new_safe}_library_{platform}",
                f"sensor.gaming_status_{new_safe}_library_{platform}",
            )
        _migrate_uid(
            "button",
            f"gaming_status_{old_safe}_library_refresh",
            f"gaming_status_{new_safe}_library_refresh",
            f"button.gaming_status_{new_safe}_library_refresh",
        )
        await _migrate_store_file(
            f"gaming_status_library_{old_safe}",
            f"gaming_status_library_{new_safe}",
        )

    # --- STEAM NON-OWNER ACHIEVEMENT CLEANUP MIGRATION ---
    # Steam's GetPlayerAchievements only reliably returns real data for the
    # API key's own account (see utils.resolve_steam_credentials's
    # is_confirmed_owner docstring) -- for a confirmed non-owner (a
    # family-shared friend tracked as a separate player, in a household
    # with 2+ distinct Steam accounts configured), any already-persisted
    # achievements_earned/percent value may be poisoned by a since-fixed
    # credential-resolution edge case that could have resolved that
    # player's entity to a DIFFERENT account's real steamid. Runs every
    # reload (idempotent, cheap no-op for the overwhelming majority of
    # players -- same convention as the three migration blocks above), and
    # deliberately wipes rather than tries to selectively preserve
    # entries, since nothing distinguishes a legitimate value from a
    # poisoned one after the fact.
    if multi_steam_account_household:
        from .library_scan import _aggregate as _library_aggregate

        for player_name, player_data in players.items():
            steam_entity_id = player_data.get("steam")
            if not steam_entity_id:
                continue
            _, _, is_confirmed_owner = utils.resolve_steam_credentials(
                hass, steam_entity_id
            )
            if is_confirmed_owner is not False:
                continue
            safe_owner = safe_owner_slug(player_name)

            # Library-scan Store: null every Steam game's earned/percent,
            # then re-run the same pure aggregation the coordinator itself
            # uses so the pre-computed summary/total fields (which the
            # coordinator won't otherwise recompute until its next full
            # scan, possibly hours away) are consistent immediately too,
            # rather than only the individual game entries.
            library_store = Store(hass, 1, f"gaming_status_library_{safe_owner}")
            library_stored = await library_store.async_load()
            library_data = (
                (library_stored or {}).get("data") if library_stored else None
            )
            if library_data:
                steam_games = (
                    library_data.get("platforms", {}).get("steam", {}) or {}
                ).get("games", [])
                changed = False
                for g in steam_games:
                    if (
                        g.get("achievements_earned") is not None
                        or g.get("percent") is not None
                    ):
                        g["achievements_earned"] = None
                        g["percent"] = None
                        changed = True
                if changed:
                    raw_by_platform = {
                        platform: {"games": platform_data.get("games", [])}
                        for platform, platform_data in library_data.get(
                            "platforms", {}
                        ).items()
                    }
                    library_stored["data"] = _library_aggregate(raw_by_platform)
                    await library_store.async_save(library_stored)

            # Real-time per-platform Store: no marker distinguishes a
            # legitimate entry from a poisoned one, and a confirmed
            # non-owner has never had any legitimate real-time achievement
            # data to begin with (the restriction has always applied) --
            # so a full reset, not a selective one, per the user's own
            # confirmed choice.
            realtime_store = Store(hass, 1, f"gaming_status.{safe_owner}_steam_history")
            realtime_stored = await realtime_store.async_load()
            if realtime_stored and (
                realtime_stored.get("recent_achievements")
                or realtime_stored.get("cached_achievements_earned") is not None
                or realtime_stored.get("cached_achievements_total") is not None
            ):
                realtime_stored["recent_achievements"] = []
                realtime_stored["cached_achievements_earned"] = None
                realtime_stored["cached_achievements_total"] = None
                await realtime_store.async_save(realtime_stored)

    # --- AUTOMATIC LEGACY SENSOR PURGE (DATABASE & RAM GHOSTS) ---

    # Step 1: Registry Purge by Legacy Unique ID
    legacy_tags = (
        "_tracker_v5",
        "_master_v5",
        "_chart_v161",
        "_pc_status_v1",
        "global_players_online_count_v1",
        "_chart_v6",
        "_chart_v7",
    )
    for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if entity.unique_id.endswith(legacy_tags) or entity.unique_id in legacy_tags:
            try:
                registry.async_remove(entity.entity_id)
            except Exception:
                pass

    # Step 2: Hard RAM & Registry Purge by Exact Legacy Name
    # Other integrations can own these names too: an Xbox account named "Bob
    # PC" is sensor.bob_pc_status. Every version of Gaming Status registered
    # its entities, so one that isn't in the registry as ours isn't ours.
    legacy_entity_ids = ["sensor.players_online", "binary_sensor.anyone_gaming"]
    for player_name in players.keys():
        safe_owner = safe_owner_slug(player_name)
        legacy_entity_ids.extend(
            [
                f"sensor.{safe_owner}_gaming_status",
                f"sensor.{safe_owner}_daily_gaming_hours_chart",
                f"sensor.{safe_owner}_pc_status",
                f"sensor.{safe_owner}_steam",
                f"sensor.{safe_owner}_xbox",
                f"sensor.{safe_owner}_playstation",
                f"sensor.{safe_owner}_discord",
                f"sensor.{safe_owner}_custom",
                f"sensor.gaming_status_{safe_owner}_chart",
                f"sensor.gaming_status_{safe_owner}_chart_2",
            ]
        )

    for entity_id in legacy_entity_ids:
        # Kill the Database Ghost
        reg_entry = registry.async_get(entity_id)
        if reg_entry:
            if reg_entry.platform != DOMAIN:
                continue
            try:
                registry.async_remove(entity_id)
            except Exception:
                pass

        # Kill the RAM Ghost (Prevents writing back to core.restore_state)
        # With no registry entry, only a leftover "restored" placeholder goes:
        # anything else is live, such as a YAML sensor without a unique ID.
        state = hass.states.get(entity_id)
        if state and (reg_entry or state.attributes.get(ATTR_RESTORED)):
            try:
                hass.states.async_remove(entity_id)
                _LOGGER.warning("Permanently flushed legacy RAM ghost: %s", entity_id)
            except Exception:
                pass

    # --- BACKGROUND ENTITY MIGRATION ---
    for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if entity.domain == "sensor" and not entity.entity_id.startswith(
            "sensor.gaming_status_"
        ):
            new_id = entity.entity_id.replace("sensor.", "sensor.gaming_status_")

            # Map legacy suffix exceptions to the new clean standard using precise slicing
            if entity.entity_id.endswith("_gaming_status"):
                new_id = (
                    new_id[:-14] + "_master"
                )  # -14 removes exactly "_gaming_status"
            elif entity.entity_id == "sensor.players_online":
                new_id = "sensor.gaming_status_players_online"

            if not registry.async_get(new_id):
                try:
                    registry.async_update_entity(entity.entity_id, new_entity_id=new_id)
                except ValueError:
                    pass

    from .const import (
        DEFAULT_ENABLED_PLATFORMS,
        DEFAULT_REMOVE_DISABLED_SENSORS,
        OPT_ENABLED_PLATFORMS,
        OPT_REMOVE_DISABLED_SENSORS,
    )

    enabled_platforms = opts.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS)
    remove_disabled = opts.get(
        OPT_REMOVE_DISABLED_SENSORS, DEFAULT_REMOVE_DISABLED_SENSORS
    )

    # --- PRE-FLIGHT REGISTRY RECONCILIATION ---
    # Prevents _N suffix duplicates by ensuring the registry matches what we're about to create.
    # This happens when a unique_id drifts (source entity renamed, player name edited, etc.):
    # HA can't give the new entity the old entity_id, so it appends _2.
    def _apply_source_correction(source_id, platform):
        if platform == "playstation":
            for s in ["_online_status", "_onlinestatus"]:
                if source_id.endswith(s):
                    try:
                        old_entry = registry.async_get(source_id)
                        if old_entry and old_entry.device_id:
                            for d in er.async_entries_for_device(
                                registry, old_entry.device_id
                            ):
                                if (
                                    d.domain == "sensor"
                                    and getattr(d, "translation_key", None)
                                    == "now_playing"
                                ):
                                    return d.entity_id
                    except Exception:
                        pass
                    return source_id[: -len(s)] + "_now_playing"
        elif platform == "xbox":
            for s in ["_now_playing", "_last_online"]:
                if s in source_id:
                    try:
                        wrong_entry = registry.async_get(source_id)
                        if wrong_entry and wrong_entry.device_id:
                            for d in er.async_entries_for_device(
                                registry, wrong_entry.device_id
                            ):
                                if (
                                    d.domain == "sensor"
                                    and getattr(d, "translation_key", None) == "status"
                                ):
                                    return d.entity_id
                    except Exception:
                        pass
                    return source_id.replace(s, "_status")
        return source_id

    desired_uid_map = {}
    for player_name, player_data in players.items():
        safe_owner = safe_owner_slug(player_name)
        for platform in enabled_platforms:
            raw_source = platform_source(player_data, platform)
            if raw_source:
                corrected = _apply_source_correction(raw_source, platform)
                desired_uid_map[f"sensor.gaming_status_{safe_owner}_{platform}"] = (
                    f"gaming_status_{safe_owner}_{corrected}_tracker_v6"
                )
        desired_uid_map[f"sensor.gaming_status_{safe_owner}_master"] = (
            f"gaming_status_{safe_owner}_master_v6"
        )
        desired_uid_map[f"sensor.gaming_status_{safe_owner}_pc"] = (
            f"gaming_status_{safe_owner}_pc_v2"
        )
    desired_uid_map["sensor.gaming_status_players_online"] = (
        "gaming_status_players_online_count_v2"
    )

    for desired_eid, expected_uid in desired_uid_map.items():
        base_entry = registry.async_get(desired_eid)
        uid_entry_eid = registry.async_get_entity_id("sensor", DOMAIN, expected_uid)

        if uid_entry_eid and uid_entry_eid != desired_eid:
            # Correct unique_id is stranded on a _N entity_id (the ghost from the bad boot).
            # Remove the stale base entry first, then rename the ghost to the desired name.
            if base_entry:
                try:
                    registry.async_remove(desired_eid)
                    base_entry = None
                except Exception:
                    pass
            if not base_entry:
                try:
                    registry.async_update_entity(
                        uid_entry_eid, new_entity_id=desired_eid
                    )
                    _LOGGER.warning(
                        "Gaming Status: Renamed ghost sensor %s → %s",
                        uid_entry_eid,
                        desired_eid,
                    )
                except Exception:
                    pass
        elif base_entry and base_entry.unique_id != expected_uid:
            # Base entity_id exists but holds the wrong/old unique_id; update it in-place.
            try:
                registry.async_update_entity(desired_eid, new_unique_id=expected_uid)
            except Exception:
                try:
                    registry.async_remove(desired_eid)
                except Exception:
                    pass

    xbox_ghost_sources = {}
    for p_name, p_data in players.items():
        _LOGGER.debug(
            "Gaming Status: [ghost-debug] player=%r suppresses_xbox_sensors=%r platforms=%r",
            p_name,
            p_data.get("suppresses_xbox_sensors"),
            {plat: p_data.get(plat) for plat in PLAYER_PLATFORMS},
        )
        p_safe_owner = safe_owner_slug(p_name)
        for xbox_entity_id in p_data.get("suppresses_xbox_sensors", []):
            sources = xbox_ghost_sources.setdefault(xbox_entity_id, [])
            for plat in PLAYER_PLATFORMS:
                if plat not in enabled_platforms:
                    continue
                # Xbox is deliberately included as a possible source here (not
                # just Steam/PlayStation/PC): the most common way this player's
                # activity ghosts onto someone else's Xbox sensor in the first
                # place is a shared-PC Xbox app misattributing THIS player's own
                # real Xbox session too, not only their non-Xbox platforms.
                # The ghost check needs Gaming Status's OWN derived sensor (which
                # publishes a sanitized `current_game` attribute), not the raw
                # source entity configured here -- raw platform integrations
                # (e.g. the official Steam sensor) have no such attribute and
                # completely different state semantics, so comparing against
                # them can never match.
                if p_data.get(plat):
                    sources.append(f"sensor.gaming_status_{p_safe_owner}_{plat}")
    _LOGGER.debug(
        "Gaming Status: [ghost-debug] xbox_ghost_sources = %r", xbox_ghost_sources
    )

    # Snapshot of every key these dicts hold before this pass repopulates
    # them -- diffed against the post-loop contents below so a renamed
    # player or a platform whose source entity changed doesn't leave its
    # old sensor/coordinator object (and everything it holds: cached
    # history, achievements, etc.) referenced, and thus alive, for the rest
    # of this HA process's lifetime. A still-configured, unchanged player
    # is unaffected -- the loop below overwrites their existing keys in
    # place with a freshly-constructed instance either way.
    stale_platform_sensor_keys = set(
        hass.data.get(DOMAIN, {}).get("platform_sensors", {})
    )
    stale_master_sensor_keys = set(hass.data.get(DOMAIN, {}).get("master_sensors", {}))
    stale_library_coordinator_keys = set(
        hass.data.get(DOMAIN, {}).get("library_coordinators", {})
    )

    for player_name, player_data in players.items():
        exclude_games = player_data.get("exclude_games", [])
        clear_achievements_requested = player_data.get("clear_achievements", False)
        # Per-player, per-platform override of the two global toggles above
        # -- defaults to the player's own old flat (all-platforms-combined)
        # value if ever set, else the current global value, so an existing
        # install sees zero behavior change until a specific platform is
        # deliberately opted out. Kept as one dict per feature (steam/xbox/
        # playstation keys) so a player can disable just the one platform
        # giving them trouble without affecting their others.
        player_achievement_tracking_by_platform = {
            p: utils.ENABLE_ACHIEVEMENT_TRACKING
            and player_data.get(
                f"enable_achievement_tracking_{p}",
                player_data.get(
                    "enable_achievement_tracking", utils.ENABLE_ACHIEVEMENT_TRACKING
                ),
            )
            for p in ("steam", "xbox", "playstation", "epic", "ubisoft", "gog")
        }
        player_library_scan_by_platform = {
            p: player_data.get(
                f"enable_library_scan_{p}",
                player_data.get(
                    "enable_library_scan",
                    opts.get(OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN),
                ),
            )
            for p in ("steam", "xbox", "playstation", "epic", "ubisoft", "gog")
        }
        # Epic isn't a platform slot: it needs the player's Epic account ID
        # (used only while Epic is checked under Platforms to Track), and its
        # live achievements ride on the Agent (gsa) sensor.
        epic_account_id = (
            player_data.get(PLAYER_EPIC_ACCOUNT_ID)
            if "epic" in enabled_platforms
            else None
        )
        if not epic_account_id:
            player_achievement_tracking_by_platform["epic"] = False
            player_library_scan_by_platform["epic"] = False
        # Ubisoft has no sensor either: its data comes from the player's
        # Gaming Status Agent, which pushes it over MQTT.
        # The player's Agent sensor -- or, with several computers, the list
        # of them; the scan uses whichever one advertises a Ubisoft topic
        # (only the Windows Agent does). One sensor stays a plain string, as
        # it's compared with the scope stored with the last scan.
        gsa_entity_ids = (
            gsa_sources(player_data.get("gsa"))
            if "ubisoft" in enabled_platforms and "gsa" in enabled_platforms
            else []
        )
        ubisoft_source = (
            gsa_entity_ids[0] if len(gsa_entity_ids) == 1 else gsa_entity_ids or None
        )
        if not ubisoft_source:
            player_achievement_tracking_by_platform["ubisoft"] = False
            player_library_scan_by_platform["ubisoft"] = False
        # GOG works like Epic: the player's GOG username, used only while
        # GOG is checked under Platforms to Track.
        gog_username = (
            player_data.get(PLAYER_GOG_USERNAME) if "gog" in enabled_platforms else None
        )
        if not gog_username:
            player_achievement_tracking_by_platform["gog"] = False
            player_library_scan_by_platform["gog"] = False
        # Fallback value for platforms with no per-platform achievement
        # concept at all (gsa/playnite/discord) -- mirrors the old flat
        # value's own fallback chain, just without a platform key to look
        # up.
        player_achievement_tracking_fallback = utils.ENABLE_ACHIEVEMENT_TRACKING and (
            player_data.get(
                "enable_achievement_tracking", utils.ENABLE_ACHIEVEMENT_TRACKING
            )
        )
        rules = parental_rules.get(player_name, {})
        safe_owner = safe_owner_slug(player_name)
        device_info = player_device_info(
            player_name,
            safe_owner,
            [p for p in enabled_platforms if player_data.get(p)],
        )

        # --- ORPHANED SENSOR GARBAGE COLLECTION ---
        if remove_disabled:
            for platform in PLAYER_PLATFORMS:
                if platform not in enabled_platforms:
                    target_id = f"sensor.gaming_status_{safe_owner}_{platform}"
                    if registry.async_get(target_id):
                        registry.async_remove(target_id)

        pc_platforms_present = []
        # Real entity id -> platform key, so the PC sensor needn't parse the
        # platform back out of an id Home Assistant may have suffixed ("_2").
        pc_platform_keys = {}
        library_platform_sources = {}
        resolved_platform_entities = {}

        for platform in enabled_platforms:
            entity_id = player_data.get(platform)
            if entity_id:
                ghosted_by = (
                    xbox_ghost_sources.get(entity_id, []) if platform == "xbox" else []
                )
                if platform == "xbox":
                    _LOGGER.debug(
                        "Gaming Status: [ghost-debug] %s ghosted_by=%r",
                        entity_id,
                        ghosted_by,
                    )
                ps3_entity_id = (
                    player_data.get("ps3") if platform == "playstation" else None
                )
                epic_for_sensor = (
                    epic_account_id
                    if platform == "gsa"
                    and player_achievement_tracking_by_platform["epic"]
                    else None
                )
                gog_for_sensor = (
                    gog_username
                    if platform == "gsa"
                    and player_achievement_tracking_by_platform["gog"]
                    else None
                )
                # The Agent sensor's native achievement sources are Epic and
                # GOG, so its own toggle is on when either one's is (each is
                # only queried while its own toggle is on, via the account
                # passed below).
                if platform == "gsa" and (epic_account_id or gog_username):
                    tracking_enabled = bool(
                        (
                            epic_account_id
                            and player_achievement_tracking_by_platform["epic"]
                        )
                        or (
                            gog_username
                            and player_achievement_tracking_by_platform["gog"]
                        )
                    )
                else:
                    tracking_enabled = player_achievement_tracking_by_platform.get(
                        platform, player_achievement_tracking_fallback
                    )
                sensor_entity = PersistentStatusSensor(
                    hass,
                    entity_id,
                    platform,
                    player_name,
                    ghosted_by,
                    exclude_games,
                    active_settings,
                    global_exclusions,
                    available_avatars,
                    ps3_entity_id=ps3_entity_id,
                    device_info=device_info,
                    clear_achievements_requested=clear_achievements_requested,
                    config_entry=config_entry,
                    achievement_tracking_enabled=tracking_enabled,
                    multi_steam_account_household=multi_steam_account_household,
                    epic_account_id=epic_for_sensor,
                    ubisoft_tracking_enabled=(
                        platform == "gsa"
                        and player_achievement_tracking_by_platform["ubisoft"]
                    ),
                    gog_username=gog_for_sensor,
                    pc_over_xbox=bool(player_data.get(PLAYER_PC_OVER_XBOX)),
                )
                ents.append(sensor_entity)
                # Resolve the real, already-registered entity_id via the
                # entity registry rather than trusting sensor_entity's own
                # guessed entity_id -- HA silently re-slugifies a guess
                # containing adjacent/leading/trailing underscores (e.g.
                # from a player name with punctuation) at first
                # registration, so the guess can permanently diverge from
                # what's actually registered. Falls back to the guess only
                # for a brand-new sensor not yet registered anywhere.
                real_entity_id = resolve_registered_entity_id(
                    hass, sensor_entity._attr_unique_id, sensor_entity.entity_id
                )
                hass.data.setdefault(DOMAIN, {}).setdefault("platform_sensors", {})[
                    real_entity_id
                ] = sensor_entity
                resolved_platform_entities[platform] = real_entity_id

                # Register PC platforms in strict hierarchy order for the Sub-Master
                if platform in ["playnite", "gsa", "custom", "steam", "discord"]:
                    pc_platforms_present.append(real_entity_id)
                    pc_platform_keys[real_entity_id] = platform

                if platform in (
                    "steam",
                    "xbox",
                    "playstation",
                ) and player_library_scan_by_platform.get(platform):
                    library_platform_sources[platform] = entity_id

        # Epic's library comes from the player's public profile, not a
        # sensor -- its "source" is the account ID itself, so changing the
        # account triggers a rescan through the coordinator's scope check.
        if player_library_scan_by_platform["epic"]:
            library_platform_sources["epic"] = epic_account_id
        if player_library_scan_by_platform["ubisoft"]:
            library_platform_sources["ubisoft"] = ubisoft_source
        if player_library_scan_by_platform["gog"]:
            library_platform_sources["gog"] = gog_username

        # Spawn PC Sub-Master if any PC platforms exist
        if pc_platforms_present:
            # Sort the entities to ensure strict Double-Dip Priority: Playnite -> Gaming Status Agent -> Custom -> Steam -> Discord
            priority_order = {
                "playnite": 0,
                "gsa": 1,
                "custom": 2,
                "steam": 3,
                "discord": 4,
            }
            pc_platforms_present.sort(
                key=lambda x: priority_order.get(pc_platform_keys.get(x), 99)
            )
            ents.append(
                PCGamingSensor(
                    hass,
                    player_name,
                    pc_platforms_present,
                    active_settings["SAME_GAME_PREFIX_WORDS"],
                    active_settings["MASTER_HANDOFF_GRACE_SECONDS"],
                    device_info=device_info,
                    achievement_tracking_enabled=any(
                        player_achievement_tracking_by_platform.values()
                    ),
                    pc_platform_keys=pc_platform_keys,
                )
            )
        else:
            # Garbage Collection: Destroy orphaned PC sensor if all PC platforms are removed
            target_id = f"sensor.gaming_status_{safe_owner}_pc_status"
            if registry.async_get(target_id):
                registry.async_remove(target_id)

        master_sensor = MasterGamingSensor(
            hass,
            player_name,
            resolved_platform_entities,
            rules,
            active_settings["SAME_GAME_PREFIX_WORDS"],
            active_settings["MASTER_HANDOFF_GRACE_SECONDS"],
            device_info=device_info,
            achievement_tracking_enabled=any(
                player_achievement_tracking_by_platform.values()
            ),
        )
        ents.append(master_sensor)
        hass.data.setdefault(DOMAIN, {}).setdefault("master_sensors", {})[
            master_sensor.entity_id
        ] = master_sensor

        # --- FULL LIBRARY SCAN (opt-in, nested under achievement tracking) ---
        # Only created when the player already has at least one steam/xbox/
        # playstation PersistentStatusSensor -- no separate platform-picker
        # UI needed, since Gaming Status already knows what's tracked.
        if (
            opts.get(
                OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
            )
            and opts.get(OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN)
            and library_platform_sources
        ):
            scan_interval_hours = opts.get(
                OPT_LIBRARY_SCAN_INTERVAL_HOURS, DEFAULT_LIBRARY_SCAN_INTERVAL_HOURS
            )
            coordinator = LibraryScanCoordinator(
                hass,
                player_name,
                library_platform_sources,
                scan_interval_hours,
                excluded_games=list(global_exclusions) + list(exclude_games),
                steam_scan_budget=steam_scan_budget,
                multi_steam_account_household=multi_steam_account_household,
            )
            await coordinator.async_load_stored()
            # Stops its resume timer and any in-flight backfill on reload.
            config_entry.async_on_unload(coordinator.async_shutdown)
            hass.data.setdefault(DOMAIN, {}).setdefault("library_coordinators", {})[
                safe_owner
            ] = coordinator

            ents.append(
                TrophyLibrarySummarySensor(
                    coordinator, player_name, safe_owner, device_info
                )
            )
            ents.append(
                TrophyLibraryLastSyncedSensor(
                    coordinator, player_name, safe_owner, device_info
                )
            )
            for platform in library_platform_sources:
                ents.append(
                    TrophyLibraryPlatformSensor(
                        coordinator, player_name, safe_owner, platform, device_info
                    )
                )
            # A platform whose library scan was turned off for this player
            # (while others stay on) isn't recreated above -- remove its
            # leftover registry entry rather than leaving it "unavailable".
            for platform in ("steam", "xbox", "playstation", "epic", "ubisoft", "gog"):
                if platform in library_platform_sources:
                    continue
                target_id = f"sensor.gaming_status_{safe_owner}_library_{platform}"
                if registry.async_get(target_id):
                    registry.async_remove(target_id)

            # Non-blocking -- a full scan can take a while (esp. a large
            # never-before-seen Steam library), and must never delay HA
            # startup/platform setup. The coordinator's own restored data
            # (async_load_stored above) already covers the gap until this
            # completes. async_schedule_or_refresh (not async_refresh)
            # skips the actual rescan if the restored data is still fresh --
            # otherwise ANY options save would force a brand-new full scan
            # on top of one that just ran, since saving Advanced Settings
            # reloads the whole config entry. A background task: Home
            # Assistant's startup waits for ordinary tasks to finish (and
            # warns that something is blocking it), and this one is also
            # cancelled if the entry unloads mid-scan.
            config_entry.async_create_background_task(
                hass,
                coordinator.async_schedule_or_refresh(),
                f"{DOMAIN}_library_scan_{safe_owner}",
            )
        else:
            for platform in ("steam", "xbox", "playstation", "epic", "ubisoft", "gog"):
                target_id = f"sensor.gaming_status_{safe_owner}_library_{platform}"
                if registry.async_get(target_id):
                    registry.async_remove(target_id)
            for suffix in ("library_summary", "library_last_synced"):
                summary_id = f"sensor.gaming_status_{safe_owner}_{suffix}"
                if registry.async_get(summary_id):
                    registry.async_remove(summary_id)
            refresh_button_id = f"button.gaming_status_{safe_owner}_library_refresh"
            if registry.async_get(refresh_button_id):
                registry.async_remove(refresh_button_id)

    domain_data = hass.data.get(DOMAIN, {})
    for stale_key in stale_platform_sensor_keys - set(
        domain_data.get("platform_sensors", {})
    ):
        domain_data.get("platform_sensors", {}).pop(stale_key, None)
    for stale_key in stale_master_sensor_keys - set(
        domain_data.get("master_sensors", {})
    ):
        domain_data.get("master_sensors", {}).pop(stale_key, None)
    for stale_key in stale_library_coordinator_keys - set(
        domain_data.get("library_coordinators", {})
    ):
        domain_data.get("library_coordinators", {}).pop(stale_key, None)

    ents.append(GlobalOnlineCountSensor(hass, players))
    # Ubisoft feeds are shared MQTT subscriptions; drop them on unload/reload.
    config_entry.async_on_unload(lambda: ubisoft_feed.async_stop_all(hass))
    async_add_entities(ents)


def _load_opt_json(options, key, fallback):
    raw = options.get(key)
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback
