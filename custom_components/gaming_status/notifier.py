"""Gaming Status notifier — session alerts, weekly report, parental controls."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time as dt_time, timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.network import get_url
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import discord_webhook, messages, public_page
from .const import (
    CURFEW_END_HOUR,
    DEFAULT_ENABLE_ACHIEVEMENT_TRACKING,
    DEFAULT_PLAY_TOGETHER_NOTIFICATIONS,
    DEFAULT_SAME_GAME_PREFIX_WORDS,
    DISCORD_ENDPOINT_TYPES,
    DOMAIN,
    ENDPOINT_TYPE_DISCORD,
    ENDPOINT_TYPE_DISCORD_WEBHOOK,
    ENDPOINT_TYPE_MOBILE_APP,
    ENDPOINT_TYPE_SMS,
    EP_EDIT_SESSION_MESSAGES,
    EP_EDIT_TIMESTAMP,
    EP_WEBHOOK_AVATAR_URL,
    EP_WEBHOOK_URL,
    EP_WEBHOOK_USERNAME,
    EVENT_ACHIEVEMENT_UNLOCKED,
    EVENT_CURFEW_EXCEEDED,
    EVENT_RATING_EXCEEDED,
    EVENT_SCREEN_TIME_EXCEEDED,
    EVENT_SCREEN_TIME_WARNING,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    EVENT_SESSION_SWITCHED,
    OPT_DISCORD_COLORS,
    OPT_ENABLE_ACHIEVEMENT_TRACKING,
    OPT_ENDPOINTS,
    OPT_GLOBAL_EXCLUSIONS,
    OPT_NOTIFY_ARTWORK,
    OPT_NOTIFY_LINK_PUBLIC_PAGE,
    OPT_PARENTAL,
    OPT_PLAY_RECAP,
    OPT_PLAY_TOGETHER_NOTIFICATIONS,
    OPT_PLAYERS,
    OPT_SAME_GAME_PREFIX_WORDS,
    OPT_WEEKLY_REPORT,
    SAME_GAME_HANDOFF_WINDOW_SECONDS,
    WEBHOOK_MESSAGE_MAX_AGE_DAYS,
    WEBHOOK_RATE_LIMIT_CAPACITY,
    WEBHOOK_RATE_LIMIT_PER_SECOND,
)
from .device import (
    async_fire_player_event,
    async_get_player_device,
    platform_source,
    resolve_master_entity_id,
    resolve_pc_entity_id,
    resolve_platform_entity_id,
    safe_owner_slug,
)
from .play_archive import get_archive
from .play_together import PlayTogether
from .rate_limiter import RateLimiter
from .screen_time import daily_limit, notification_buttons
from .utils import _elapsed_seconds

_LOGGER = logging.getLogger(__name__)

# OPT_NOTIFY_ARTWORK attribute name -> utils.ASSET_URL_CACHE asset key.
_ART_ATTR_TO_ASSET = {
    "game_cover_art": "grid",
    "game_hero_art": "hero",
    "game_logo_art": "logo",
    "game_icon_art": "icon",
}


def _active_curfew_start(now_dt, rule):
    """When the curfew in force at now_dt began, or None if none is.

    A curfew runs from its time until CURFEW_END_HOUR (06:00) the next
    morning, under the rule -- weekday or weekend -- of the evening it
    started, so playing after midnight still counts as past curfew. A time
    before 06:00 is an after-midnight curfew for that night (00:30 means
    00:30-06:00, not all day). Raises ValueError for a malformed time."""
    for days_back in (1, 0):
        night = (now_dt - timedelta(days=days_back)).date()
        curfew_time = (
            rule.get("weekend", "23:00")
            if night.weekday() >= 5
            else rule.get("weekday", "22:00")
        )
        # [:2] tolerates both "HH:MM" (legacy free-text entries) and
        # "HH:MM:SS" (Home Assistant's TimeSelector widget).
        hour, minute = (int(p) for p in str(curfew_time).split(":")[:2])
        start_day = night if hour >= CURFEW_END_HOUR else night + timedelta(days=1)
        start = datetime.combine(start_day, dt_time(hour, minute), tzinfo=now_dt.tzinfo)
        end = datetime.combine(
            night + timedelta(days=1), dt_time(CURFEW_END_HOUR), tzinfo=now_dt.tzinfo
        )
        if start <= now_dt < end:
            return start
    return None


# A recap missed because Home Assistant was off is sent at the same time on a
# later day, up to this day of the month.
_RECAP_LAST_DAY = 7
# Discord rejects an embed whose description is longer than 4,096 characters.
_RECAP_MAX_CHARS = 3900


def _parse_report_time(value) -> tuple[int, int]:
    """(hour, minute) of a report's send time. [:2] takes both "HH:MM"
    (legacy free-text entries) and "HH:MM:SS" (the TimeSelector widget)."""
    try:
        hour, minute = (int(part) for part in str(value).split(":")[:2])
    except ValueError:
        return 9, 0
    return hour, minute


def _recap_period(kind: str, today: date, so_far: bool) -> tuple[date, date, str]:
    """(first day, day after the last, title) of the month or year that just
    ended, or of the current one so far."""
    yearly = kind == "yearly"
    current = today.replace(month=1, day=1) if yearly else today.replace(day=1)
    if so_far:
        first, end = current, today + timedelta(days=1)
    else:
        last = current - timedelta(days=1)
        first = last.replace(month=1, day=1) if yearly else last.replace(day=1)
        end = current
    if yearly:
        title = f"{first.year} Gaming Wrapped"
    else:
        title = f"{first.strftime('%B %Y')} Gaming Recap"
    return first, end, f"🎮 {title}{' (So Far)' if so_far else ''}"


# How long parental alerts are remembered while nothing checks the rules, such
# as during a reload. Longer means Gaming Status was turned off, and a new day's
# alerts mustn't be mistaken for the old one's.
PARENTAL_ALERTS_KEPT = timedelta(minutes=10)


def webhook_messages_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Where the edit-in-place mode keeps the IDs of "started playing"
    webhook messages, so a session that ends after a restart or reload can
    still edit its message."""
    return Store(hass, 1, f"gaming_status.{entry_id}_webhook_messages")


def _load_json(raw, fallback):
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


class GamingNotifier:
    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = config_entry
        self._unsub_listener = None
        self._unsub_weekly = None
        self._unsub_recap = None
        self._unsub_parental = None
        self._unsub_achievements = None
        self._play_together: PlayTogether | None = None
        self._startup_time: datetime | None = None
        # {kind: first day of the last period sent}, also kept in the archive.
        self._recaps_sent: dict[str, str] = {}
        self._parental_alerts = self._recall_parental_alerts()
        self._triggered_parental_events: dict = self._parental_alerts["sent"]
        # Same keys/values as _triggered_parental_events, but for the bus
        # events -- tracked separately because that dict only advances when
        # a notification actually sends (so failures retry), which would
        # otherwise re-fire the event every minute for a rule with no
        # destinations.
        self._parental_event_marks: dict = self._parental_alerts["events"]

        # Edit-in-place Discord webhook messages still waiting for their
        # session to end: {ep_id: {player: {game_key: {"id", "game", "at"}}}}.
        # Keyed per game (not just per player) so a session that ends while
        # the next game has already started edits its own message.
        self._webhook_store = webhook_messages_store(hass, config_entry.entry_id)
        self._webhook_messages: dict[str, dict[str, dict[str, dict]]] = {}
        self._webhook_messages_dirty = False
        # One limiter per webhook ID -- Discord's limit is per webhook.
        self._webhook_limiters: dict[str, RateLimiter] = {}

        # Instant O(1) lookup map (entity_id -> player_name)
        # Built once at startup since entities require a full system reload to change
        initial_players = _load_json(self._entry.options.get(OPT_PLAYERS), {})
        self._entity_player_map = {
            resolve_master_entity_id(self.hass, p): p for p in initial_players
        }

    # ------------------------------------------------------------------
    # Dynamic Properties (The Ultimate Gatekeeper)
    # ------------------------------------------------------------------

    @property
    def _enable_notifications(self) -> bool:
        from .const import OPT_ENABLE_NOTIFICATIONS

        return self._entry.options.get(OPT_ENABLE_NOTIFICATIONS, False)

    @property
    def _enable_parental(self) -> bool:
        from .const import OPT_ENABLE_PARENTAL

        return self._entry.options.get(OPT_ENABLE_PARENTAL, False)

    def _memoized_json_option(self, cache_attr: str, option_key: str, fallback):
        """Parse an options-stored JSON blob once per distinct raw value,
        instead of on every property access -- an options change already
        forces a full integration reload, so a cached value can never go
        stale between reloads."""
        raw = self._entry.options.get(option_key)
        cached = getattr(self, cache_attr, None)
        if cached is not None and cached[0] == raw:
            return cached[1]
        value = _load_json(raw, fallback)
        setattr(self, cache_attr, (raw, value))
        return value

    @property
    def _cached_players(self) -> dict:
        return self._memoized_json_option("_players_cache", OPT_PLAYERS, {})

    @property
    def _cached_endpoints(self) -> dict:
        return self._memoized_json_option("_endpoints_cache", OPT_ENDPOINTS, {})

    @property
    def _cached_weekly(self) -> dict:
        return self._memoized_json_option("_weekly_cache", OPT_WEEKLY_REPORT, {})

    @property
    def _cached_recap(self) -> dict:
        return self._memoized_json_option("_recap_cache", OPT_PLAY_RECAP, {})

    @property
    def _cached_parental(self) -> dict:
        return self._memoized_json_option("_parental_cache", OPT_PARENTAL, {})

    @property
    def _cached_discord_colors(self) -> dict:
        return self._memoized_json_option(
            "_discord_colors_cache", OPT_DISCORD_COLORS, {}
        )

    @property
    def _cached_notify_artwork(self) -> str:
        return self._entry.options.get(OPT_NOTIFY_ARTWORK, "game_cover_art")

    @property
    def _cached_exclusions(self) -> list:
        raw = self._entry.options.get(OPT_GLOBAL_EXCLUSIONS)
        cached = getattr(self, "_exclusions_cache", None)
        if cached is not None and cached[0] == raw:
            return cached[1]
        value = [x.strip().lower() for x in _load_json(raw, [])]
        self._exclusions_cache = (raw, value)
        return value

    def _players(self) -> dict:
        return self._cached_players

    def _endpoints(self) -> dict:
        return self._cached_endpoints

    def _weekly_report(self) -> dict:
        return self._cached_weekly

    def _parental(self) -> dict:
        return self._cached_parental

    # ------------------------------------------------------------------
    # Friends' players (shared through Gaming Status Server)
    # ------------------------------------------------------------------

    def _shared_players(self) -> dict:
        """Friends' players here, by master sensor (see shared_players.py),
        except any named like a household player."""
        from .shared_players import get_shared

        shared = get_shared(self.hass)
        if shared is None:
            return {}
        own = self._cached_players
        return {e: i for e, i in shared.players().items() if i["name"] not in own}

    def _shared_info(self, player: str | None) -> dict | None:
        if not player or player in self._cached_players:
            return None
        for info in self._shared_players().values():
            if info["name"] == player:
                return info
        return None

    def _spoken(self, player: str) -> str:
        """The name a notification uses: a friend's player by their own name
        ("Sam"), or with their friend's ("Sam (Alex)") if Include Friend's
        Name is on for them. Household players as they are."""
        info = self._shared_info(player)
        if info is None:
            return player
        from .shared_players import INCLUDE_FRIEND_NAME

        if self._player_config(player).get(INCLUDE_FRIEND_NAME):
            return player
        return info.get("player") or player

    def _player_for(self, entity_id: str) -> str | None:
        player = self._entity_player_map.get(entity_id)
        if player:
            return player
        info = self._shared_players().get(entity_id)
        return info["name"] if info else None

    def _player_config(self, player: str | None) -> dict:
        """A player's notification settings: a household player's own, or
        those chosen for a friend's player under Friends' Players."""
        if not player:
            return {}
        if player in self._cached_players:
            return self._cached_players[player]
        info = self._shared_info(player)
        if info is None:
            return {}
        from .shared_players import get_shared

        shared = get_shared(self.hass)
        return shared.settings(info["key"]) if shared else {}

    def _master_for(self, player: str) -> str:
        if player not in self._cached_players:
            for entity_id, info in self._shared_players().items():
                if info["name"] == player:
                    return entity_id
        return resolve_master_entity_id(self.hass, player)

    def _device_id_for(self, player: str) -> str | None:
        info = self._shared_info(player)
        if info is not None:
            from .shared_players import get_shared

            shared = get_shared(self.hass)
            return shared.device_id(info["identifier"]) if shared else None
        device = async_get_player_device(self.hass, player)
        return device.id if device else None

    async def _on_master_change(self, event) -> None:
        # None: friends' players came or went; nothing to notify.
        if event is not None:
            await self._handle_state_change(event)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        self._startup_time = dt_util.now()

        await self._async_load_webhook_messages()

        from .shared_players import async_track_masters

        # Friends' players (shared through Gaming Status Server) are watched
        # too, as they come and go.
        self._unsub_listener = async_track_masters(
            self.hass, list(self._entity_player_map), self._on_master_change
        )

        report = self._cached_weekly
        run_day = int(report.get("day", 0))
        target_hour, target_minute = _parse_report_time(report.get("time", "09:00"))

        self._run_day = run_day
        self._unsub_weekly = async_track_time_change(
            self.hass,
            self._trigger_weekly_report,
            hour=target_hour,
            minute=target_minute,
            second=0,
        )

        recap_hour, recap_minute = _parse_report_time(
            self._cached_recap.get("time", "09:00")
        )
        self._unsub_recap = async_track_time_change(
            self.hass,
            self._trigger_recaps,
            hour=recap_hour,
            minute=recap_minute,
            second=0,
        )

        # On the clock, since a reload would start an interval over.
        self._unsub_parental = async_track_time_change(
            self.hass, self._check_parental_controls, second=0
        )

        # sensor.py already fires this event (age-gated to recent unlocks,
        # so backfills don't flood) -- notifications ride on it rather than
        # adding a second unlock-detection path.
        self._unsub_achievements = self.hass.bus.async_listen(
            EVENT_ACHIEVEMENT_UNLOCKED, self._handle_achievement_unlocked
        )

        self._play_together = PlayTogether(
            self.hass,
            self._entity_player_map,
            self._player_for,
            lambda game: game.strip().lower() in self._cached_exclusions,
            self._handle_play_together,
        )
        self._play_together.async_start()

    async def async_stop(self) -> None:
        if self._unsub_listener:
            self._unsub_listener()
        if self._unsub_weekly:
            self._unsub_weekly()
        if self._unsub_recap:
            self._unsub_recap()
        if self._unsub_parental:
            self._unsub_parental()
        if self._unsub_achievements:
            self._unsub_achievements()
        if self._play_together:
            self._play_together.async_stop()
        for task in {
            *getattr(self, "_pending_end_tasks", {}).values(),
            *getattr(self, "_end_tasks", ()),
        }:
            task.cancel()
        if self._webhook_messages_dirty:
            # Write now instead of leaving it to the pending delayed save,
            # so an options reload can't race it with the next load.
            try:
                await self._webhook_store.async_save(self._webhook_store_data())
                self._webhook_messages_dirty = False
            except Exception:
                _LOGGER.debug(
                    "Gaming Status: could not save webhook message IDs",
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # Discord webhook message tracking (opt-in edit-in-place mode)
    # ------------------------------------------------------------------

    def _webhook_edit_enabled(self, ep_id: str) -> bool:
        dest = self._cached_endpoints.get(ep_id) or {}
        return dest.get("type") == ENDPOINT_TYPE_DISCORD_WEBHOOK and bool(
            dest.get(EP_EDIT_SESSION_MESSAGES)
        )

    def _webhook_store_data(self) -> dict:
        return {"messages": self._webhook_messages}

    def _schedule_webhook_save(self) -> None:
        self._webhook_messages_dirty = True
        self._webhook_store.async_delay_save(self._webhook_store_data, 5.0)

    def _prune_webhook_messages(self) -> bool:
        """Drop malformed or too-old records, and records for endpoints that
        no longer exist or no longer edit. Returns True if anything changed."""
        cutoff = dt_util.utcnow() - timedelta(days=WEBHOOK_MESSAGE_MAX_AGE_DAYS)
        kept: dict[str, dict[str, dict[str, dict]]] = {}
        for ep_id, players in self._webhook_messages.items():
            if not isinstance(players, dict) or not self._webhook_edit_enabled(ep_id):
                continue
            for player, games in players.items():
                if not isinstance(games, dict):
                    continue
                for game_key, record in games.items():
                    if not isinstance(record, dict):
                        continue
                    if not str(record.get("id", "")).isdigit():
                        continue
                    at = dt_util.parse_datetime(str(record.get("at", "")))
                    if at is None or at < cutoff:
                        continue
                    kept.setdefault(ep_id, {}).setdefault(player, {})[game_key] = record
        changed = kept != self._webhook_messages
        self._webhook_messages = kept
        return changed

    async def _async_load_webhook_messages(self) -> None:
        try:
            stored = await self._webhook_store.async_load()
        except Exception:
            _LOGGER.debug(
                "Gaming Status: could not load webhook message IDs", exc_info=True
            )
            stored = None
        messages_data = stored.get("messages") if isinstance(stored, dict) else None
        self._webhook_messages = (
            messages_data if isinstance(messages_data, dict) else {}
        )
        if self._prune_webhook_messages():
            self._schedule_webhook_save()

    def _find_webhook_message_key(
        self, ep_id: str, player: str, game: str
    ) -> str | None:
        """The tracked message for this player's session of this game. An
        exact (case-insensitive) title match first, then the same fuzzy
        same-game match the cross-platform handoff uses -- a handoff keeps
        one session going even when the new platform titles it slightly
        differently."""
        games = self._webhook_messages.get(ep_id, {}).get(player, {})
        if not games:
            return None
        game_key = game.lower().strip()
        if game_key in games:
            return game_key
        from .utils import _is_same_base_game

        prefix_words = self._entry.options.get(
            OPT_SAME_GAME_PREFIX_WORDS, DEFAULT_SAME_GAME_PREFIX_WORDS
        )
        for key in games:
            if _is_same_base_game(key, game_key, prefix_words):
                return key
        return None

    def _pop_webhook_message(self, ep_id: str, player: str, game: str) -> str | None:
        key = self._find_webhook_message_key(ep_id, player, game)
        if key is None:
            return None
        players = self._webhook_messages[ep_id]
        record = players[player].pop(key)
        if not players[player]:
            players.pop(player)
        if not players:
            self._webhook_messages.pop(ep_id)
        self._schedule_webhook_save()
        return str(record.get("id", ""))

    def _remember_webhook_message(
        self, ep_id: str, player: str, game: str, message_id: str
    ) -> None:
        self._webhook_messages.setdefault(ep_id, {}).setdefault(player, {})[
            game.lower().strip()
        ] = {
            "id": message_id,
            "game": game,
            "at": dt_util.utcnow().isoformat(),
        }
        # Cheap (a handful of records) and keeps a start-only destination's
        # never-edited records from piling up between restarts.
        self._prune_webhook_messages()
        self._schedule_webhook_save()

    def _rekey_webhook_messages(
        self, player: str, old_game: str, new_game: str
    ) -> None:
        """Move this player's tracked message(s) for old_game to new_game,
        for a switch that continues the same session (launcher -> game)."""
        changed = False
        for ep_id in list(self._webhook_messages):
            key = self._find_webhook_message_key(ep_id, player, old_game)
            if key is None:
                continue
            games = self._webhook_messages[ep_id][player]
            record = games.pop(key)
            record["game"] = new_game
            games[new_game.lower().strip()] = record
            changed = True
        if changed:
            self._schedule_webhook_save()

    def _webhook_limiter(self, url: str) -> RateLimiter:
        key = discord_webhook.webhook_id(url) or "unknown"
        limiter = self._webhook_limiters.get(key)
        if limiter is None:
            limiter = RateLimiter(
                WEBHOOK_RATE_LIMIT_CAPACITY,
                WEBHOOK_RATE_LIMIT_PER_SECOND,
                name="discord_webhook",
            )
            self._webhook_limiters[key] = limiter
        return limiter

    async def _send_webhook(
        self,
        ep_id: str,
        dest: dict,
        embed: dict,
        event_type: str,
        session_player: str | None,
        session_game: str | None,
    ) -> bool:
        """Send one embed to a Discord Webhook endpoint.

        With edit-in-place on, a session "start" is posted with wait=true so
        its message ID can be kept, and the matching "stop" edits that
        message instead of posting a new one. A stop with nothing to edit,
        or whose edit fails (e.g. the message was deleted), posts normally."""
        url = str(dest.get(EP_WEBHOOK_URL, "")).strip()
        if not discord_webhook.is_valid_webhook_url(url):
            _LOGGER.warning(
                "Gaming Status: notification skipped, endpoint '%s' has no "
                "valid Discord webhook URL",
                ep_id,
            )
            return False

        tracking = (
            event_type in ("start", "stop")
            and bool(session_player)
            and bool(session_game)
            and self._webhook_edit_enabled(ep_id)
        )
        if tracking and dest.get(EP_EDIT_TIMESTAMP):
            # Shown at the bottom of the embed and refreshed by the edit, so
            # a finished session shows when it ended.
            embed = {**embed, "timestamp": dt_util.utcnow().isoformat()}
        payload = discord_webhook.build_payload(
            embed,
            str(dest.get(EP_WEBHOOK_USERNAME, "")).strip() or None,
            str(dest.get(EP_WEBHOOK_AVATAR_URL, "")).strip() or None,
        )
        session = async_get_clientsession(self.hass)
        limiter = self._webhook_limiter(url)

        if tracking and event_type == "stop":
            message_id = self._pop_webhook_message(
                ep_id, str(session_player), str(session_game)
            )
            if message_id:
                edited = await discord_webhook.edit_message(
                    session, url, message_id, payload, limiter=limiter
                )
                if edited.ok:
                    return True
                if not edited.not_found:
                    _LOGGER.warning(
                        "Gaming Status: could not edit Discord webhook message "
                        "for endpoint '%s' (HTTP %s), posting a new one",
                        ep_id,
                        edited.status,
                    )

        posted = await discord_webhook.post_message(
            session,
            url,
            payload,
            wait=tracking and event_type == "start",
            limiter=limiter,
        )
        if not posted.ok:
            _LOGGER.warning(
                "Gaming Status: notification failed for endpoint '%s' "
                "(Discord webhook, HTTP %s)",
                ep_id,
                posted.status,
            )
            return False
        if tracking and event_type == "start" and posted.message_id:
            self._remember_webhook_message(
                ep_id, str(session_player), str(session_game), posted.message_id
            )
        return True

    # ------------------------------------------------------------------
    # Generic Notification Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _hex_to_int(hex_color: str, fallback: int) -> int:
        """Convert a hex string like '#FF5500' or 'FF5500' to a Discord integer."""
        try:
            return int(hex_color.lstrip("#"), 16)
        except (ValueError, AttributeError):
            return fallback

    def _resolve_discord_color(
        self,
        event_type: str,
        state_obj,
        game_color_override: str = None,
        platform_override: str = None,
    ) -> int:
        """Return the Discord embed color integer for this endpoint and event type."""
        DEFAULT_START = 65280  # green
        DEFAULT_STOP = 16711680  # red
        DEFAULT_INFO = 3447003  # blue
        DEFAULT_WEEKLY = 15844367  # gold
        DEFAULT_ACHIEVEMENT = 10181046  # purple, #9B59B6

        PLATFORM_COLORS = {
            "steam": 175599,  # rgb(2, 173, 239)
            "xbox": 752656,  # rgb(11, 124, 16)
            "playstation": 12423,  # rgb(0, 48, 135)
            "nintendo": 15073298,  # rgb(230, 0, 18)
            "custom": 6566500,  # rgb(100, 50, 100)
        }

        default_for_type = (
            DEFAULT_START
            if event_type == "start"
            else DEFAULT_STOP
            if event_type == "stop"
            else DEFAULT_WEEKLY
            if event_type == "weekly"
            else DEFAULT_ACHIEVEMENT
            if event_type == "achievement"
            else DEFAULT_INFO
        )

        colors_config = self._cached_discord_colors
        mode = colors_config.get("mode", "default")

        if mode == "platform" and (state_obj or platform_override):
            # Achievement notifications have no state_obj -- the unlock
            # event carries its own platform name instead.
            active_platform = str(
                platform_override
                or state_obj.attributes.get("active_platform", "")
                or ""
            ).lower()
            for key in PLATFORM_COLORS:
                if key in active_platform:
                    return PLATFORM_COLORS[key]
            return default_for_type

        if mode == "game":
            # For event types with no single natural state_obj (e.g. the
            # weekly report, which aggregates multiple players) callers can
            # pass an already-resolved color directly instead.
            hex_color = game_color_override or (
                state_obj.attributes.get("game_dominant_color", "") if state_obj else ""
            )
            if hex_color:
                return self._hex_to_int(hex_color, default_for_type)

        if mode == "custom":
            if event_type == "achievement":
                return self._hex_to_int(
                    colors_config.get("color_achievement", ""), DEFAULT_ACHIEVEMENT
                )
            if event_type == "start":
                return self._hex_to_int(
                    colors_config.get("color_start", ""), DEFAULT_START
                )
            if event_type == "stop":
                return self._hex_to_int(
                    colors_config.get("color_end", ""), DEFAULT_STOP
                )
            if event_type == "weekly":
                return self._hex_to_int(
                    colors_config.get("color_weekly", ""), DEFAULT_WEEKLY
                )
            return self._hex_to_int(
                colors_config.get("color_parental", ""), DEFAULT_INFO
            )

        return default_for_type

    def _build_discord_embed(
        self,
        message: str,
        image_url: str | None,
        game_title: str | None,
        event_type: str,
        state_obj,
        game_color: str | None,
        embed_description: str | None,
        image_as_thumbnail: bool,
        platform: str | None,
        link_url: str | None = None,
    ) -> dict:
        """The embed both Discord endpoint types send (bot and webhook).
        link_url makes the embed title a link (Discord ignores it without
        a title)."""
        # Discord API strictly rejects relative local paths. If domain appending failed, strip the image to save the notification!
        if image_url and not image_url.startswith("http"):
            image_url = None

        color = self._resolve_discord_color(
            event_type,
            state_obj,
            game_color_override=game_color,
            platform_override=platform,
        )
        embed: dict = {"color": color}

        # Placing text in "description" puts it INSIDE the colored bar.
        # (Embed titles don't render Markdown links -- only embed["url"]
        # makes one a link -- so only the description needs escaping.)
        if event_type == "info":
            embed["title"] = "Gaming Status"
            embed["description"] = discord_webhook.escape_masked_links(message)
        else:
            if game_title:
                embed["title"] = game_title
            embed["description"] = discord_webhook.escape_masked_links(
                embed_description or message
            )

        if image_url:
            embed["thumbnail" if image_as_thumbnail else "image"] = {"url": image_url}
        if link_url and embed.get("title"):
            embed["url"] = link_url
        return embed

    async def _send_to_endpoint(
        self,
        ep_id: str,
        message: str,
        image_url: str = None,
        game_title: str = None,
        event_type: str = "info",
        state_obj=None,
        game_color: str = None,
        embed_description: str = None,
        image_as_thumbnail: bool = False,
        platform: str = None,
        session_player: str | None = None,
        session_game: str | None = None,
        link_url: str | None = None,
        buttons: list[dict[str, str]] | None = None,
    ) -> bool:
        """Dispatch a notification to a configured endpoint.

        embed_description replaces `message` as a Discord embed's text when
        given (e.g. Markdown-bolded achievement name). image_as_thumbnail
        puts the image in the embed's small thumbnail slot instead of the
        full-width image slot (suits square achievement icons). platform
        feeds the Discord "platform" color mode when there's no state_obj.
        session_player/session_game identify a session start or stop, for
        Discord Webhook endpoints that edit their messages in place.
        link_url (the public page) opens on tap for Mobile App and makes
        the Discord embed title a link; SMS ignores it. buttons are shown by
        Mobile App only."""
        dest = self._cached_endpoints.get(ep_id)
        if not dest:
            _LOGGER.warning("Gaming Status: endpoint '%s' not found in config", ep_id)
            return False

        if dest.get("type") == ENDPOINT_TYPE_DISCORD_WEBHOOK:
            # Posted directly to Discord, not through a notify.* service.
            embed = self._build_discord_embed(
                message,
                image_url,
                game_title,
                event_type,
                state_obj,
                game_color,
                embed_description,
                image_as_thumbnail,
                platform,
                link_url,
            )
            return await self._send_webhook(
                ep_id, dest, embed, event_type, session_player, session_game
            )

        service_str = dest.get("service", "")
        if not service_str or "." not in service_str:
            service_str = dest.get("notifier", "")
            if not service_str or "." not in service_str:
                _LOGGER.warning(
                    "Gaming Status: endpoint '%s' has no valid service configured",
                    ep_id,
                )
                return False

        domain, service = service_str.split(".", 1)

        # Every other notification type this integration's config UI offers
        # (Mobile App/Discord/SMS) maps to a notify.* service -- restricting
        # to that domain means a stray/malicious endpoint config can never
        # target an unrelated, more sensitive HA service.
        if domain != "notify":
            _LOGGER.warning(
                "Gaming Status: notification skipped, endpoint '%s' targets "
                "non-notify domain %r",
                ep_id,
                domain,
            )
            return False

        if not self.hass.services.has_service(domain, service):
            _LOGGER.warning(
                "Gaming Status: notification skipped, service %s.%s not found",
                domain,
                service,
            )
            return False

        target_id = dest.get("target_id", "").strip()
        ep_type = dest.get("type", ENDPOINT_TYPE_MOBILE_APP)

        service_data: dict = {}

        if target_id and target_id.lower() != "n/a":
            if ep_type == ENDPOINT_TYPE_DISCORD:
                service_data["target"] = [target_id]
            else:
                service_data["target"] = target_id

        if ep_type == ENDPOINT_TYPE_DISCORD:
            service_data["message"] = ""
            service_data["data"] = {
                "embed": self._build_discord_embed(
                    message,
                    image_url,
                    game_title,
                    event_type,
                    state_obj,
                    game_color,
                    embed_description,
                    image_as_thumbnail,
                    platform,
                    link_url,
                )
            }

        else:  # Standard Mobile App / SMS
            service_data["message"] = message

            if event_type == "achievement":
                if ep_type == ENDPOINT_TYPE_SMS:
                    # Many SMS notifiers drop the title, so carry the
                    # headline in the body instead of losing it.
                    service_data["message"] = (
                        f"{game_title}\n{message}" if game_title else message
                    )
                else:
                    service_data["title"] = game_title or "Gaming Status"
            elif event_type in ("start", "together"):
                service_data["title"] = game_title or "Gaming Status"
            elif event_type == "stop":
                service_data["title"] = (
                    f"Finished {game_title}" if game_title else "Gaming Session Ended"
                )
            elif event_type == "parental":
                service_data["title"] = game_title or "Parental Controls"
            elif event_type == "weekly":
                service_data["title"] = game_title or "Weekly Gaming Report"
            else:
                service_data["title"] = "Gaming Status"

            if image_url and ep_type != ENDPOINT_TYPE_SMS:
                service_data["data"] = {"image": image_url}

            if link_url and ep_type == ENDPOINT_TYPE_MOBILE_APP:
                # "url" is the iOS tap action, "clickAction" Android's.
                service_data.setdefault("data", {}).update(
                    {"url": link_url, "clickAction": link_url}
                )

            if buttons and ep_type == ENDPOINT_TYPE_MOBILE_APP:
                service_data.setdefault("data", {})["actions"] = buttons

        try:
            await self.hass.services.async_call(domain, service, service_data)
            return True
        except Exception as exc:
            _LOGGER.warning(
                "Gaming Status: notification failed for endpoint '%s': %s", ep_id, exc
            )
            return False

    # ------------------------------------------------------------------
    # Cover art resolution
    # ------------------------------------------------------------------

    async def _external_base_url(self) -> str | None:
        """Home Assistant's external base URL (no trailing "/"), or None
        unless it's https and doesn't resolve to a private address -- so
        anything built on it works from outside the home network."""
        try:
            import ipaddress
            import socket
            from urllib.parse import urlparse

            base_url = get_url(self.hass, prefer_external=True)
            host = urlparse(base_url).hostname or ""

            try:
                resolved_ip = await self.hass.async_add_executor_job(
                    socket.gethostbyname, host
                )
                is_local = ipaddress.ip_address(resolved_ip).is_private
            except Exception:
                is_local = host.endswith((".local", ".lan", ".internal"))

            if not base_url.startswith("https://") or is_local:
                return None

            return base_url.rstrip("/")
        except Exception:
            return None

    async def _public_page_link(self, player: str | None) -> str | None:
        """The public page link for a player's notification, or None.

        Only when the opt-in is on, the page is being served and the player
        is shown on it -- read from the entry's live options at send time,
        since the per-player public switch saves without a reload. The base
        is the configured Public page URL, else HA's external https URL."""
        entry = self._entry
        if not player or not entry.options.get(OPT_NOTIFY_LINK_PUBLIC_PAGE, False):
            return None
        if not public_page.page_enabled(entry):
            return None
        if player not in public_page.public_players(entry):
            return None
        base = public_page.public_page_base(entry) or await self._external_base_url()
        if not base:
            _LOGGER.debug(
                "Gaming Status: no public page link for %s (no external "
                "https URL or Public page URL set)",
                player,
            )
            return None
        return public_page.with_key(f"{base}{public_page.PUBLIC_PAGE_URL}", entry)

    async def _make_external_url(
        self, image_url: str | None, game_name: str
    ) -> str | None:
        """Convert a local HA path into a public URL, or fallback to the remote SteamGridDB cache."""
        if not image_url or not image_url.startswith("/"):
            return image_url

        try:
            base_url = await self._external_base_url()
            if not base_url:
                raise ValueError("No external domain available")

            return f"{base_url}{image_url}"

        except Exception:
            try:
                from .utils import get_cached_remote_url

                target_type = (
                    "hero"
                    if "hero" in self._cached_notify_artwork
                    else "logo"
                    if "logo" in self._cached_notify_artwork
                    else "grid"
                )
                remote_url = get_cached_remote_url(game_name, target_type)
                return remote_url or image_url
            except Exception:
                return image_url

    async def _resolve_cover_art(
        self,
        player_name: str,
        user_config: dict,
        old_state,
        is_switch: bool,
    ) -> str | None:
        """Wait for the user's preferred artwork to be available on the active platform sensor."""
        if self._cached_notify_artwork == "none":
            return None

        old_url = (
            old_state.attributes.get(self._cached_notify_artwork) if old_state else None
        )

        # Check Master, Sub-Master, and all active platforms (including Discord) for artwork
        shared = self._shared_info(player_name)
        platform_entity_ids = [
            self._master_for(player_name),
            *(
                shared["sensors"]
                if shared
                else [resolve_pc_entity_id(self.hass, player_name)]
            ),
        ]
        for platform in (
            ()
            if shared
            else (
                "steam",
                "xbox",
                "playstation",
                "nintendo",
                "gsa",
                "custom",
                "discord",
            )
        ):
            source_entity_id = platform_source(user_config, platform)
            if source_entity_id:
                platform_entity_ids.append(
                    resolve_platform_entity_id(
                        self.hass, player_name, platform, source_entity_id
                    )
                )

        def _read_cover() -> str | None:
            """Return the preferred artwork URL found across platform sensors."""
            for pid in platform_entity_ids:
                pstate = self.hass.states.get(pid)
                if not pstate:
                    continue

                if str(pstate.state).lower() in (
                    "offline",
                    "unavailable",
                    "unknown",
                    "idle",
                ):
                    continue

                # Grab the preferred art style
                url = pstate.attributes.get(self._cached_notify_artwork)

                # Resilient fallback if the preferred art is missing for this specific game
                if not url:
                    url = pstate.attributes.get(
                        "game_cover_art"
                    ) or pstate.attributes.get("cached_game_cover")

                if not url:
                    continue

                if is_switch and url == old_url:
                    continue
                return url
            return None

        url = _read_cover()
        if url:
            return url

        _LOGGER.debug(
            "Gaming Status: artwork not yet ready for %s, waiting up to 30s",
            player_name,
        )
        for _ in range(15):
            await asyncio.sleep(2)
            url = _read_cover()
            if url:
                return url

        _LOGGER.debug(
            "Gaming Status: artwork did not arrive in time for %s, sending without image",
            player_name,
        )
        return None

    # ------------------------------------------------------------------
    # State change handler
    # ------------------------------------------------------------------

    async def _wait_for_enriched_state(self, entity_id, expected_game):
        """Poll up to 15s (every 3s) for artwork/color to populate after a
        transition, so a notification doesn't fire off the early,
        pre-enrichment state write a sensor publishes immediately on
        detecting a new game (before the slower artwork/color pipeline
        runs). Returns the refreshed state once real artwork (and color,
        if Discord's color mode is "game") has appeared, or None if the
        game closed/went offline/excluded/changed to a different game
        during the wait, in which case the caller should abort the
        notification."""
        refreshed_state = None
        expected_clean = expected_game.lower().strip()
        for _ in range(5):
            await asyncio.sleep(3)
            temp_state = self.hass.states.get(entity_id)
            if temp_state and temp_state.state.lower() not in (
                ["offline", "unknown", "unavailable"] + self._cached_exclusions
            ):
                current_clean = " ".join(str(temp_state.state).split()).lower().strip()
                if current_clean != expected_clean:
                    from .utils import _is_same_base_game

                    prefix_words = self._entry.options.get(
                        OPT_SAME_GAME_PREFIX_WORDS, DEFAULT_SAME_GAME_PREFIX_WORDS
                    )
                    if not _is_same_base_game(
                        expected_clean, current_clean, prefix_words
                    ):
                        return None  # Player switched to a different game during the wait, abort notification
                    # Same base game, just a punctuation/formatting self-
                    # correction (e.g. a colon appearing/disappearing as the
                    # platform's own presence data settles a moment after
                    # the initial detection) -- accept it and keep polling
                    # instead of treating a cosmetic correction as a real
                    # game switch.
                    expected_clean = current_clean

                refreshed_state = temp_state

                # If the API successfully populated custom art (not just the fallback Akamai link), stop waiting!
                art_check = refreshed_state.attributes.get(
                    "game_hero_art"
                ) or refreshed_state.attributes.get("game_cover_art")
                color_check = refreshed_state.attributes.get("game_dominant_color")

                from .utils import url_host_matches

                if art_check and not url_host_matches(art_check, "akamaihd.net"):
                    # If Discord is set to Game Color, wait an extra tick for the extraction algorithm to finish!
                    if (
                        self._cached_discord_colors.get("mode") == "game"
                        and not color_check
                    ):
                        continue
                    break
            else:
                return None  # The game was closed instantly, abort notification
        return refreshed_state

    def _fire_session_event(
        self,
        event_type,
        player,
        entity_id,
        state_obj,
        game,
        duration_minutes=None,
        previous_game=None,
    ) -> None:
        """Fires gaming_status_session_started/_switched/_ended on the HA
        event bus, one event per change (a game switch is a single
        "switched" event, not an ended+started pair) -- clean automation
        triggers that already have this handler's flicker,
        launcher-cooldown and cross-platform handoff filtering applied,
        unlike a raw state trigger on the master sensor. Fired whether or
        not notifications are enabled."""
        data = {
            "player": player,
            "game": game,
            "platform": state_obj.attributes.get("active_platform"),
            "entity_id": entity_id,
            "device_id": self._device_id_for(player),
            "game_cover_art": state_obj.attributes.get("game_cover_art"),
            # None when color extraction is off (or hasn't run for this game).
            "game_color": state_obj.attributes.get("game_dominant_color"),
        }
        if event_type == EVENT_SESSION_SWITCHED:
            data["previous_game"] = previous_game
        if event_type in (EVENT_SESSION_ENDED, EVENT_SESSION_SWITCHED):
            # For a switch, how long the previous game was played.
            data["duration_minutes"] = duration_minutes
        data["message"] = messages.event_message(event_type, data)
        self.hass.bus.async_fire(event_type, data)

    async def _handle_state_change(self, event) -> None:
        if self._startup_time and dt_util.now() - self._startup_time < timedelta(
            seconds=30
        ):
            return

        entity_id = event.data.get("entity_id", "")
        target_player = self._player_for(entity_id)
        if not target_player:
            return

        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if not old_state or not new_state:
            return
        # Attribute-only writes (the master's ~30s play-time tick) can't be a
        # start, switch or end -- all three need the state itself to change.
        if old_state.state == new_state.state:
            return

        for s in (old_state.state, new_state.state):
            if s in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return

        old_game = " ".join(str(old_state.state).split())
        new_game = " ".join(str(new_state.state).split())

        ignored = [STATE_UNAVAILABLE, STATE_UNKNOWN, "offline"]
        user_config = self._player_config(target_player)

        old_clean = old_game.lower().strip()
        new_clean = new_game.lower().strip()
        old_off = (
            old_clean in (["offline"] + ignored) or old_clean in self._cached_exclusions
        )
        new_off = (
            new_clean in (["offline"] + ignored) or new_clean in self._cached_exclusions
        )

        is_start = old_off and not new_off
        # Use old_clean != new_clean to prevent case-sensitivity triggers
        is_switch = not old_off and not new_off and old_clean != new_clean
        is_end = not old_off and new_off

        now = dt_util.now()
        if not hasattr(self, "_last_start_time"):
            self._last_start_time = {}
        if not hasattr(self, "_pending_end_tasks"):
            self._pending_end_tasks = {}
        if not hasattr(self, "_recent_end"):
            self._recent_end = {}
        if not hasattr(self, "_end_tasks"):
            # Every pending "ended" task, including one a newer end for the
            # same player replaced in _pending_end_tasks, so async_stop can
            # cancel them all.
            self._end_tasks = set()

        if is_start:
            # SAME-GAME HANDOFF: a recent "finished playing" for this player
            # (still pending, or already sent) for what's fuzzy-matched as
            # the same game restarting within the handoff window means this
            # is one continuous session that briefly changed which platform
            # was reporting it (e.g. a platform integration outage), not a
            # real stop+restart -- cancel the pending "finished" notification
            # if it hasn't gone out yet, and suppress this "started" one
            # either way.
            handoff = self._recent_end.get(target_player)
            if (
                handoff
                and _elapsed_seconds(handoff["at"], now)
                < SAME_GAME_HANDOFF_WINDOW_SECONDS
            ):
                from .utils import _is_same_base_game

                prefix_words = self._entry.options.get(
                    OPT_SAME_GAME_PREFIX_WORDS, DEFAULT_SAME_GAME_PREFIX_WORDS
                )
                if _is_same_base_game(handoff["game"], new_clean, prefix_words):
                    task = self._pending_end_tasks.pop(target_player, None)
                    if task:
                        task.cancel()
                    self._recent_end.pop(target_player, None)
                    return

            last_start = self._last_start_time.get(target_player)
            # COOLDOWN: If a session just started less than 90 seconds ago, block the duplicate bounce!
            if last_start and _elapsed_seconds(last_start, now) < 90:
                return

            self._last_start_time[target_player] = now

            # SMART POLLING DELAY: Give the API up to 15 seconds to fetch artwork, checking every 3 seconds
            refreshed_state = await self._wait_for_enriched_state(entity_id, new_game)
            if refreshed_state is None:
                return  # The game was closed instantly, abort notification
            new_state = refreshed_state
            new_game = " ".join(str(new_state.state).split())

        elif is_switch:
            last_start = self._last_start_time.get(target_player)
            # If a game launcher transitioned to the real game within 90 seconds, suppress the switch alert
            if last_start and _elapsed_seconds(last_start, now) < 90:
                # The "started" message already sent stays this session's
                # message, so an edit-in-place webhook record moves to the
                # game now running: its stop then edits that message instead
                # of leaving it saying "started playing" forever.
                self._rekey_webhook_messages(target_player, old_game, new_game)
                return

            # Same wait as is_start: the new game's own state write happens
            # immediately on detection, before artwork/color extraction runs,
            # so acting on it right away would always fall back to the
            # default embed color instead of the real game's color.
            refreshed_state = await self._wait_for_enriched_state(entity_id, new_game)
            if refreshed_state is None:
                return
            new_state = refreshed_state
            new_game = " ".join(str(new_state.state).split())

        if not (is_start or is_switch or is_end):
            return

        start_dests = user_config.get("notify_start_destinations", [])
        end_dests = user_config.get("notify_end_destinations", [])

        duration_str = None
        total_minutes = None
        if is_switch or is_end:
            start_time_str = old_state.attributes.get("play_start_time")
            if start_time_str:
                try:
                    start_dt = datetime.fromisoformat(
                        start_time_str.replace("Z", "+00:00")
                    )

                    # TRUE END TIME CALCULATION: Default to now, but override if a session cleanly ended
                    end_dt = (
                        datetime.now(start_dt.tzinfo)
                        if start_dt.tzinfo
                        else datetime.now()
                    )

                    if is_end:
                        last_online_str = old_state.attributes.get(
                            "last_online_valid_timestamp"
                        )
                        if last_online_str:
                            temp_end = datetime.fromisoformat(
                                last_online_str.replace("Z", "+00:00")
                            )
                            if not temp_end.tzinfo:
                                temp_end = temp_end.replace(tzinfo=start_dt.tzinfo)
                            # Only apply if it doesn't result in a negative time glitch
                            if temp_end > start_dt:
                                end_dt = temp_end

                    total_minutes = int(_elapsed_seconds(start_dt, end_dt) / 60)
                    if total_minutes > 0:
                        hours, minutes = total_minutes // 60, total_minutes % 60
                        duration_str = (
                            f"{hours}h {minutes}m" if hours > 0 else f"{minutes}m"
                        )
                except (ValueError, TypeError, AttributeError):
                    pass

        if is_switch:
            self._fire_session_event(
                EVENT_SESSION_SWITCHED,
                target_player,
                entity_id,
                new_state,
                new_game,
                total_minutes,
                previous_game=old_game,
            )
        elif is_start:
            self._fire_session_event(
                EVENT_SESSION_STARTED, target_player, entity_id, new_state, new_game
            )

        if not self._enable_notifications:
            if is_end:
                # Still held for the handoff window so the ended event is
                # skipped for a same-game platform handoff.
                self._recent_end[target_player] = {"game": old_clean, "at": now}
                self._track_end_task(
                    target_player,
                    self.hass.async_create_task(
                        self._send_delayed_end(
                            target_player,
                            entity_id,
                            old_state,
                            old_game,
                            duration_str,
                            total_minutes,
                            [],
                        )
                    ),
                )
            return

        if is_start or is_switch:
            if is_switch:
                msg = messages.notify_switched(
                    self._spoken(target_player), duration_str
                )
                display_title = messages.notify_switch_title(old_game, new_game)
            else:
                msg = messages.notify_started(self._spoken(target_player))
                display_title = new_game

            raw_url = await self._resolve_cover_art(
                target_player, user_config, old_state, is_switch
            )
            image_url = await self._make_external_url(raw_url, new_game)
            link_url = await self._public_page_link(target_player)

            # Edit-in-place webhook endpoints still holding the previous
            # game's message close it out on a switch (edited into its
            # "finished" form) and post a fresh "started" message for the
            # new game, instead of the single "switched" message.
            close_out = (
                {
                    ep_id
                    for ep_id in start_dests
                    if self._find_webhook_message_key(ep_id, target_player, old_game)
                    is not None
                }
                if is_switch
                else set()
            )
            old_image_url = (
                await self._end_image_url(old_state, old_game) if close_out else None
            )

            async def _send_start(ep_id: str) -> bool:
                if ep_id in close_out:
                    await self._send_to_endpoint(
                        ep_id,
                        message=messages.notify_ended(
                            self._spoken(target_player), duration_str
                        ),
                        image_url=old_image_url,
                        game_title=old_game,
                        event_type="stop",
                        state_obj=old_state,
                        session_player=target_player,
                        session_game=old_game,
                        link_url=link_url,
                    )
                    return await self._send_to_endpoint(
                        ep_id,
                        message=messages.notify_started(self._spoken(target_player)),
                        image_url=image_url,
                        game_title=new_game,
                        event_type="start",
                        state_obj=new_state,
                        session_player=target_player,
                        session_game=new_game,
                        link_url=link_url,
                    )
                return await self._send_to_endpoint(
                    ep_id,
                    message=msg,
                    image_url=image_url,
                    game_title=display_title,
                    event_type="start",
                    state_obj=new_state,
                    session_player=target_player,
                    session_game=new_game,
                    link_url=link_url,
                )

            await asyncio.gather(*(_send_start(ep_id) for ep_id in start_dests))

        elif is_end:
            # Held for SAME_GAME_HANDOFF_WINDOW_SECONDS instead of sent
            # immediately -- a same-game restart on another platform within
            # that window (handled in the is_start branch above) cancels
            # this and suppresses the notification entirely, instead of
            # sending a "finished"/"started" pair for one continuous session.
            self._recent_end[target_player] = {"game": old_clean, "at": now}
            task = self.hass.async_create_task(
                self._send_delayed_end(
                    target_player,
                    entity_id,
                    old_state,
                    old_game,
                    duration_str,
                    total_minutes,
                    end_dests,
                )
            )
            self._track_end_task(target_player, task)

    def _track_end_task(self, target_player, task) -> None:
        self._pending_end_tasks[target_player] = task
        self._end_tasks.add(task)
        task.add_done_callback(self._end_tasks.discard)

    async def _send_delayed_end(
        self,
        target_player,
        entity_id,
        old_state,
        old_game,
        duration_str,
        total_minutes,
        end_dests,
    ):
        try:
            await asyncio.sleep(SAME_GAME_HANDOFF_WINDOW_SECONDS)
        except asyncio.CancelledError:
            return
        # Only clear the handoff bookkeeping if it's still ours: when another
        # session for this player ended during our wait, both entries now
        # belong to that newer end, and clearing them would break its
        # same-game handoff check.
        if self._pending_end_tasks.get(target_player) is asyncio.current_task():
            self._pending_end_tasks.pop(target_player, None)
            self._recent_end.pop(target_player, None)

        self._fire_session_event(
            EVENT_SESSION_ENDED,
            target_player,
            entity_id,
            old_state,
            old_game,
            total_minutes,
        )
        if not end_dests:
            return

        msg = messages.notify_ended(self._spoken(target_player), duration_str)
        image_url = await self._end_image_url(old_state, old_game)
        link_url = await self._public_page_link(target_player)

        # Pass the OLD state so the color is fully preserved!
        await asyncio.gather(
            *(
                self._send_to_endpoint(
                    ep_id,
                    message=msg,
                    image_url=image_url,
                    game_title=old_game,
                    event_type="stop",
                    state_obj=old_state,
                    session_player=target_player,
                    session_game=old_game,
                    link_url=link_url,
                )
                for ep_id in end_dests
            )
        )

    async def _end_image_url(self, old_state, old_game) -> str | None:
        """Artwork for a "finished playing" notification, from the state
        the game was played in."""
        if self._cached_notify_artwork == "none":
            raw_url = None
        else:
            raw_url = old_state.attributes.get(self._cached_notify_artwork)
            if not raw_url:
                raw_url = old_state.attributes.get(
                    "game_cover_art"
                ) or old_state.attributes.get("cached_game_cover")

        return await self._make_external_url(raw_url, old_game)

    # ------------------------------------------------------------------
    # Achievement / trophy unlocks
    # ------------------------------------------------------------------

    def _resolve_game_art_fallback(self, player: str, game: str) -> str | None:
        """Game artwork to show when an unlock has no icon of its own --
        the master sensor's art if it's still on that game, otherwise
        whatever the artwork cache holds for it. Honors the Notification
        Artwork setting, including "none"."""
        preferred = self._cached_notify_artwork
        if preferred == "none" or not game:
            return None

        from .utils import _normalize_game_name, get_cached_remote_url

        master_state = self.hass.states.get(self._master_for(player))
        if master_state and _normalize_game_name(
            master_state.state
        ) == _normalize_game_name(game):
            url = (
                master_state.attributes.get(preferred)
                or master_state.attributes.get("game_cover_art")
                or master_state.attributes.get("cached_game_cover")
            )
            if url:
                return url

        for asset_type in dict.fromkeys(
            (_ART_ATTR_TO_ASSET.get(preferred, "grid"), "grid")
        ):
            url = get_cached_remote_url(game, asset_type, require_remote_host=False)
            if url:
                return url
        return None

    async def _handle_play_together(self, data: dict) -> None:
        """Sends the Playing Together notification, if it's on, everywhere
        that was chosen for anyone in the group. A method that several of
        them use gets it once."""
        if not self._enable_notifications or not self._entry.options.get(
            OPT_PLAY_TOGETHER_NOTIFICATIONS, DEFAULT_PLAY_TOGETHER_NOTIFICATIONS
        ):
            return
        dests = dict.fromkeys(
            ep_id
            for player in data["players"]
            for ep_id in self._player_config(player).get(
                "notify_together_destinations", []
            )
            if ep_id in self._cached_endpoints
        )
        if not dests:
            return
        game = data["game"]
        image_url = None
        if self._cached_notify_artwork != "none":
            image_url = await self._make_external_url(data["game_cover_art"], game)
        message = messages.notify_playing_together(
            [self._spoken(player) for player in data["players"]]
        )
        await asyncio.gather(
            *(
                self._send_to_endpoint(
                    ep_id,
                    # Many SMS notifiers drop the title, which has the game.
                    f"{message} {game}" if self._is_sms(ep_id) else message,
                    image_url=image_url,
                    game_title=game,
                    event_type="together",
                    game_color=data["game_color"],
                )
                for ep_id in dests
            )
        )

    def _is_sms(self, ep_id: str) -> bool:
        endpoint = self._cached_endpoints.get(ep_id) or {}
        return endpoint.get("type") == ENDPOINT_TYPE_SMS

    async def _handle_achievement_unlocked(self, event) -> None:
        """Sends one notification per unlock to the player's chosen
        Achievement/Trophy Notification destinations."""
        if not self._enable_notifications:
            return
        data = event.data
        # A friend's player's unlocks are tracked by the friend, so this
        # household's tracking setting doesn't apply to them.
        if not data.get("shared_from") and not self._entry.options.get(
            OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
        ):
            return

        player = data.get("player")
        name = data.get("achievement")
        if not player or not name:
            return
        dests = self._player_config(player).get("notify_achievement_destinations", [])
        if not dests:
            return

        game = data.get("game")
        platform = data.get("platform")
        description = data.get("description")
        title = messages.notify_achievement_title(self._spoken(player), game, platform)
        detail = messages.notify_achievement_detail(name, description)
        description = (description or "").strip()
        embed_detail = f"**{name}** - {description}" if description else f"**{name}**"

        image_url = data.get("icon_url")
        is_icon = bool(image_url)
        if not image_url:
            image_url = self._resolve_game_art_fallback(player, game)
        image_url = await self._make_external_url(image_url, game)
        link_url = await self._public_page_link(player)

        await asyncio.gather(
            *(
                self._send_to_endpoint(
                    ep_id,
                    message=detail,
                    image_url=image_url,
                    game_title=title,
                    event_type="achievement",
                    game_color=data.get("game_color"),
                    embed_description=embed_detail,
                    image_as_thumbnail=is_icon,
                    platform=platform,
                    link_url=link_url,
                )
                for ep_id in dests
            )
        )

    # ------------------------------------------------------------------
    # Parental controls
    # ------------------------------------------------------------------

    def _recall_parental_alerts(self) -> dict:
        """The parental alerts already sent, kept outside the notifier because
        a reload makes a new one, which would send them all again. A player
        whose rules have changed since starts over."""
        alerts = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            "parental_alerts", {"sent": {}, "events": {}, "rules": {}, "checked": None}
        )
        rules = self._cached_parental if self._enable_parental else {}
        checked = alerts["checked"]
        forgotten = checked is None or dt_util.utcnow() - checked > PARENTAL_ALERTS_KEPT
        for player in {*rules, *alerts["rules"]}:
            if forgotten or rules.get(player) != alerts["rules"].get(player):
                for rule in ("screen_time", "screen_time_warning", "curfew", "rating"):
                    key = f"{safe_owner_slug(player)}_{rule}"
                    alerts["sent"].pop(key, None)
                    alerts["events"].pop(key, None)
        alerts["rules"] = rules
        return alerts

    async def _check_parental_controls(self, now) -> None:
        if not self._enable_parental or not self._cached_parental:
            return
        # While the sensors are loading, the day's total is only part of it.
        if self._entry.state is not ConfigEntryState.LOADED:
            return

        now_dt = dt_util.now()
        self._parental_alerts["rules"] = self._cached_parental
        self._parental_alerts["checked"] = dt_util.utcnow()

        for player_name, rules in self._cached_parental.items():
            master_entity = resolve_master_entity_id(self.hass, player_name)
            master_state = self.hass.states.get(master_entity)
            if not master_state or master_state.state in (
                STATE_UNAVAILABLE,
                STATE_UNKNOWN,
            ):
                continue

            safe_player = safe_owner_slug(player_name)

            user_config = self._cached_players.get(player_name, {})
            fallback_dests = list(
                set(
                    user_config.get("notify_start_destinations", [])
                    + user_config.get("notify_end_destinations", [])
                )
            )

            is_playing = master_state.state.lower() not in (
                "offline",
                "unavailable",
                "unknown",
            )

            # --- SCREEN TIME LIMIT ---
            st_rule = rules.get("screen_time", {})
            if st_rule.get("enabled"):
                st_key = f"{safe_player}_screen_time"
                st_repeat = int(st_rule.get("repeat", 0))

                limit = daily_limit(self.hass, player_name, st_rule)

                try:
                    raw_hours = master_state.attributes.get("total_daily_hours", 0)
                    if raw_hours is None:
                        raw_hours = 0
                    today_minutes = int(float(raw_hours) * 60)
                except (ValueError, TypeError):
                    continue

                # Warning: once per day, warning_minutes before the limit.
                warn_key = f"{st_key}_warning"
                try:
                    warning_minutes = int(st_rule.get("warning_minutes") or 0)
                except (ValueError, TypeError):
                    warning_minutes = 0
                if warning_minutes > 0 and today_minutes < limit - warning_minutes:
                    self._parental_event_marks.pop(warn_key, None)
                elif (
                    warning_minutes > 0
                    and is_playing
                    and today_minutes < limit
                    and warn_key not in self._parental_event_marks
                ):
                    self._parental_event_marks[warn_key] = True
                    async_fire_player_event(
                        self.hass,
                        EVENT_SCREEN_TIME_WARNING,
                        player_name,
                        {
                            "game": master_state.state,
                            "limit_minutes": limit,
                            "minutes_played": today_minutes,
                            "minutes_left": limit - today_minutes,
                        },
                    )

                if today_minutes >= limit:
                    if is_playing:
                        overage = max(0, today_minutes - limit)
                        last_event_overage = self._parental_event_marks.get(st_key)
                        if last_event_overage is None or (
                            st_repeat > 0
                            and (overage - last_event_overage) >= st_repeat
                        ):
                            self._parental_event_marks[st_key] = overage
                            async_fire_player_event(
                                self.hass,
                                EVENT_SCREEN_TIME_EXCEEDED,
                                player_name,
                                {
                                    "game": master_state.state,
                                    "limit_minutes": limit,
                                    "minutes_played": today_minutes,
                                    "minutes_over": overage,
                                },
                            )
                        last_notified_overage = self._triggered_parental_events.get(
                            st_key
                        )

                        should_notify = False
                        if last_notified_overage is None or (
                            st_repeat > 0
                            and (overage - last_notified_overage) >= st_repeat
                        ):
                            should_notify = True

                        if should_notify:
                            msg = messages.notify_screen_time(
                                player_name, limit, overage, today_minutes
                            )

                            current_game = master_state.state if is_playing else None
                            parental_image = None
                            if current_game and self._cached_notify_artwork != "none":
                                raw_url = master_state.attributes.get(
                                    self._cached_notify_artwork
                                )
                                if not raw_url:
                                    raw_url = master_state.attributes.get(
                                        "game_cover_art"
                                    ) or master_state.attributes.get(
                                        "cached_game_cover"
                                    )
                                parental_image = await self._make_external_url(
                                    raw_url, current_game
                                )

                            action = st_rule.get("action", "none")
                            if not action or action == "none":
                                action = fallback_dests

                            if await self._fire_parental_action(
                                player_name,
                                action,
                                msg,
                                game_title=current_game,
                                image_url=parental_image,
                                state_obj=master_state,
                                buttons=(
                                    notification_buttons(player_name)
                                    if st_rule.get("extra_buttons")
                                    else None
                                ),
                            ):
                                self._triggered_parental_events[st_key] = overage
                else:
                    self._triggered_parental_events.pop(st_key, None)
                    self._parental_event_marks.pop(st_key, None)

            # --- CURFEW ---
            cf_rule = rules.get("curfew", {})
            if cf_rule.get("enabled"):
                cf_key = f"{safe_player}_curfew"
                cf_repeat = int(cf_rule.get("repeat", 0))
                try:
                    # Start of the curfew in force (it lasts until 06:00,
                    # so it carries past midnight), or None.
                    curfew_dt = _active_curfew_start(now_dt, cf_rule)

                    if curfew_dt is not None:
                        last_event = self._parental_event_marks.get(cf_key)
                        if is_playing and (
                            last_event is None
                            or (
                                cf_repeat > 0
                                and _elapsed_seconds(last_event, now_dt)
                                >= (cf_repeat * 60)
                            )
                        ):
                            self._parental_event_marks[cf_key] = now_dt
                            async_fire_player_event(
                                self.hass,
                                EVENT_CURFEW_EXCEEDED,
                                player_name,
                                {
                                    "game": master_state.state,
                                    "curfew": curfew_dt.strftime("%H:%M"),
                                    "minutes_over": int(
                                        _elapsed_seconds(curfew_dt, now_dt) / 60
                                    ),
                                },
                            )
                        last_fired = self._triggered_parental_events.get(cf_key)

                        if is_playing and (
                            last_fired is None
                            or (
                                cf_repeat > 0
                                and _elapsed_seconds(last_fired, now_dt)
                                >= (cf_repeat * 60)
                            )
                        ):
                            overage_minutes = int(
                                _elapsed_seconds(curfew_dt, now_dt) / 60
                            )
                            # Reuse the already-parsed curfew_dt rather than
                            # re-parsing curfew_time with a strict format
                            # that "HH:MM:SS" input wouldn't match.
                            pretty_time = curfew_dt.strftime("%I:%M %p").lstrip("0")
                            msg = messages.notify_curfew(
                                player_name, pretty_time, overage_minutes
                            )

                            current_game = master_state.state if is_playing else None
                            parental_image = None
                            if current_game and self._cached_notify_artwork != "none":
                                raw_url = master_state.attributes.get(
                                    self._cached_notify_artwork
                                )
                                if not raw_url:
                                    raw_url = master_state.attributes.get(
                                        "game_cover_art"
                                    ) or master_state.attributes.get(
                                        "cached_game_cover"
                                    )
                                parental_image = await self._make_external_url(
                                    raw_url, current_game
                                )

                            action = cf_rule.get("action", "none")
                            if not action or action == "none":
                                action = fallback_dests

                            if await self._fire_parental_action(
                                player_name,
                                action,
                                msg,
                                game_title=current_game,
                                image_url=parental_image,
                                state_obj=master_state,
                            ):
                                self._triggered_parental_events[cf_key] = now_dt

                    else:
                        self._triggered_parental_events.pop(cf_key, None)
                        self._parental_event_marks.pop(cf_key, None)

                except (ValueError, AttributeError):
                    pass

            # --- CONTENT RATING ---
            # Deduped per-game (not time-based like screen_time/curfew) so that
            # switching directly from one over-the-limit game to another always
            # notifies - a repeat cooldown could otherwise mask a newly started
            # violating game if a prior one already fired today.
            rt_rule = rules.get("ratings", {})
            if rt_rule.get("enabled"):
                rt_key = f"{safe_player}_rating"
                rating_exceeded = master_state.attributes.get("rating_exceeded", False)

                if is_playing and rating_exceeded:
                    current_game = master_state.state
                    if self._parental_event_marks.get(rt_key) != current_game:
                        self._parental_event_marks[rt_key] = current_game
                        content_rating = (
                            master_state.attributes.get("game_content_rating") or {}
                        )
                        async_fire_player_event(
                            self.hass,
                            EVENT_RATING_EXCEEDED,
                            player_name,
                            {
                                "game": current_game,
                                "age_floor": content_rating.get("age_floor"),
                                "esrb": content_rating.get("esrb"),
                                "pegi": content_rating.get("pegi"),
                                "max_age_floor": rt_rule.get("max_age_floor"),
                                "game_cover_art": master_state.attributes.get(
                                    "game_cover_art"
                                ),
                            },
                        )
                    last_notified_game = self._triggered_parental_events.get(rt_key)

                    if last_notified_game != current_game:
                        age_floor = (
                            master_state.attributes.get("game_content_rating") or {}
                        ).get("age_floor")
                        msg = messages.notify_rating(
                            player_name, current_game, age_floor
                        )

                        parental_image = None
                        if self._cached_notify_artwork != "none":
                            raw_url = master_state.attributes.get(
                                self._cached_notify_artwork
                            )
                            if not raw_url:
                                raw_url = master_state.attributes.get(
                                    "game_cover_art"
                                ) or master_state.attributes.get("cached_game_cover")
                            parental_image = await self._make_external_url(
                                raw_url, current_game
                            )

                        action = rt_rule.get("action", "none")
                        if not action or action == "none":
                            action = fallback_dests

                        if await self._fire_parental_action(
                            player_name,
                            action,
                            msg,
                            game_title=current_game,
                            image_url=parental_image,
                            state_obj=master_state,
                        ):
                            self._triggered_parental_events[rt_key] = current_game
                else:
                    self._triggered_parental_events.pop(rt_key, None)
                    self._parental_event_marks.pop(rt_key, None)

    async def _fire_parental_action(
        self,
        player_name: str,
        action_data,
        message: str,
        game_title: str = None,
        image_url: str = None,
        state_obj=None,
        buttons: list[dict[str, str]] | None = None,
    ) -> bool:
        if not action_data or action_data == "none":
            return False

        targets = action_data if isinstance(action_data, list) else [action_data]
        any_succeeded = False

        for target in targets:
            if not isinstance(target, str):
                continue
            target = target.strip()
            if not target or target == "none":
                continue

            if target.startswith("endpoint_"):
                sent = await self._send_to_endpoint(
                    target.replace("endpoint_", "", 1),
                    message,
                    image_url=image_url,
                    game_title=game_title,
                    event_type="parental",
                    state_obj=state_obj,
                    buttons=buttons,
                )
            elif target in self._cached_endpoints:
                sent = await self._send_to_endpoint(
                    target,
                    message,
                    image_url=image_url,
                    game_title=game_title,
                    event_type="parental",
                    state_obj=state_obj,
                    buttons=buttons,
                )
            elif "." in target:
                domain, service = target.split(".", 1)
                if domain == "notify" and self.hass.services.has_service(
                    domain, service
                ):
                    try:
                        await self.hass.services.async_call(
                            domain, service, {"message": message}
                        )
                        sent = True
                    except Exception as exc:
                        _LOGGER.warning(
                            "Gaming Status: parental action failed: %s", exc
                        )
                        sent = False
                else:
                    _LOGGER.warning(
                        "Gaming Status: parental action skipped, service %s.%s not found",
                        domain,
                        service,
                    )
                    sent = False
            else:
                sent = False

            if sent:
                any_succeeded = True

        return any_succeeded

    # ------------------------------------------------------------------
    # Weekly report
    # ------------------------------------------------------------------

    async def _trigger_weekly_report(self, now) -> None:
        if (
            not self._enable_notifications
            or now.weekday() != self._run_day
            or not self._cached_weekly.get("enabled")
        ):
            return
        await self._send_weekly_report()

    async def async_send_weekly_report_now(self) -> None:
        """Manual, on-demand send -- e.g. from the "Send Weekly Report Now"
        button (button.py). Deliberately bypasses the day-of-week check and
        the weekly report's own "enabled" toggle (so it can be used to
        preview the report's exact current formatting/destinations before
        committing to a schedule), matching this codebase's existing
        convention that a deliberate manual request always forces the real
        action (see LibraryScanRefreshButton). Still respects the global
        notifications master switch -- a manual test send shouldn't bypass
        that safety switch."""
        if not self._enable_notifications:
            return
        await self._send_weekly_report()

    async def _send_weekly_report(self) -> None:
        """Shared body for both the scheduled and manual send paths --
        everything after the "should this run at all" gating, which
        differs between the two callers above."""
        assigned = self._cached_weekly.get("destinations", [])

        if self._cached_weekly.get("style") == "rich":
            await self._trigger_weekly_report_rich(assigned)
            return

        lines = [f"**Weekly Gaming Report** — {dt_util.now().strftime('%B %d, %Y')}"]
        for player_name in self._cached_players:
            state = self.hass.states.get(
                resolve_master_entity_id(self.hass, player_name)
            )
            if state:
                attrs = state.attributes
                lines.append(
                    f"\n**{player_name}**: {attrs.get('total_weekly_hours_last_week', attrs.get('total_weekly_hours', 0))}h total — Last game: {attrs.get('last_played_game', 'Unknown')}"
                )
        message = "\n".join(lines)
        for ep_id in assigned:
            await self._send_to_endpoint(ep_id, message, event_type="info")

    async def _trigger_weekly_report_rich(self, assigned) -> None:
        """Leaderboard-style weekly report: players ranked by last week's
        hours, each shown with their top game(s) -- a real Discord embed
        (with artwork) for Discord destinations, and a sorted plain-text
        version for everything else. Opt-in via style: rich (see
        async_step_weekly_report) -- the default 'simple' style above is
        completely untouched by this method."""
        from .utils import _format_time

        title = "🏆 Weekly Gaming Report"
        selected_players = self._cached_weekly.get("players", [])
        include_zero_hours = self._cached_weekly.get("include_zero_hours", False)
        include_images = self._cached_weekly.get("include_images", True)
        show_top_game = self._cached_weekly.get("show_top_game", True)
        # Clamped defensively even though the config-flow NumberSelector
        # already enforces 1-5 -- a stale/hand-edited options value should
        # degrade to something sane rather than produce an empty or
        # absurdly long games list.
        top_games_count = max(
            1, min(5, int(self._cached_weekly.get("top_games_count", 1) or 1))
        )
        show_rank_numbers = self._cached_weekly.get("show_rank_numbers", True)
        show_total_summary = self._cached_weekly.get("show_total_summary", True)

        players_stats = []
        for player_name in self._cached_players:
            if selected_players and player_name not in selected_players:
                continue
            state = self.hass.states.get(
                resolve_master_entity_id(self.hass, player_name)
            )
            if not state:
                continue
            attrs = state.attributes
            hours = float(
                attrs.get(
                    "total_weekly_hours_last_week", attrs.get("total_weekly_hours", 0)
                )
                or 0
            )
            if hours <= 0 and not include_zero_hours:
                continue
            # raw_calendar_breakdown_last_week is the exact same completed-
            # week window as total_weekly_hours_last_week above (both
            # Sunday-anchored, both snapshotted at the same week-rollover
            # moment) -- unlike the rolling 7-day breakdown this used to
            # read, which could include a slice of the CURRENT week too,
            # making the per-game list disagree with the header total.
            # Always gathered (regardless of show_top_game) since the
            # top-ranked player's #1 game also drives the embed
            # artwork/color below.
            last_week_breakdown = attrs.get("raw_calendar_breakdown_last_week") or {}
            top_games = list(last_week_breakdown.items())[:top_games_count]
            if not top_games:
                top_games = [(attrs.get("last_played_game") or "Unknown", None)]
            players_stats.append(
                {"name": player_name, "hours": hours, "top_games": top_games}
            )

        players_stats.sort(key=lambda p: p["hours"], reverse=True)

        if not players_stats:
            message = "No gaming activity this week."
            for ep_id in assigned:
                await self._send_to_endpoint(
                    ep_id, message, game_title=title, event_type="weekly"
                )
            return

        # Shared per-player block builder so the Discord and plain-text
        # formats stay consistent by construction -- same fields shown or
        # hidden in both, only the header's bold markdown differs. Each
        # block is itself multi-line when show_top_game is on: a header
        # line, then one indented "- Game (time)" line per top game.
        def _player_block(i, p, bold_name):
            name_part = f"{i + 1}. {p['name']}" if show_rank_numbers else p["name"]
            header = f"{name_part} ({_format_time(p['hours'] * 3600)})"
            if bold_name:
                header = f"**{header}**"
            lines = [header]
            if show_top_game:
                for game_name, game_hours in p["top_games"]:
                    if game_hours is not None:
                        lines.append(
                            f"   - {game_name} ({_format_time(game_hours * 3600)})"
                        )
                    else:
                        lines.append(f"   - {game_name}")
            return "\n".join(lines)

        # A blank line between players reads much better once each one can
        # span multiple lines -- but stay tight (today's exact spacing)
        # when top games aren't shown, since every block is then just one
        # line again.
        block_separator = "\n\n" if show_top_game else "\n"
        discord_message = block_separator.join(
            _player_block(i, p, bold_name=True) for i, p in enumerate(players_stats)
        )
        plain_message = block_separator.join(
            _player_block(i, p, bold_name=False) for i, p in enumerate(players_stats)
        )

        if show_total_summary:
            total_hours = sum(p["hours"] for p in players_stats)
            player_word = "player" if len(players_stats) == 1 else "players"
            total_line = (
                f"Total: {_format_time(total_hours * 3600)} across "
                f"{len(players_stats)} {player_word}"
            )
            discord_message += f"\n\n{total_line}"
            plain_message += f"\n{total_line}"

        image_url, game_color = await self._report_artwork(
            players_stats[0]["name"],
            players_stats[0]["top_games"][0][0],
            include_images,
        )

        for ep_id in assigned:
            ep_type = self._cached_endpoints.get(ep_id, {}).get("type")
            message = (
                discord_message if ep_type in DISCORD_ENDPOINT_TYPES else plain_message
            )
            await self._send_to_endpoint(
                ep_id,
                message,
                image_url=image_url,
                game_title=title,
                event_type="weekly",
                game_color=game_color,
            )

    async def _report_artwork(
        self, player: str, game: str, include_image: bool
    ) -> tuple[str | None, str | None]:
        """(image URL, dominant color) of a report's top game."""
        from .library_scan import _dominant_color_for
        from .utils import fetch_game_assets

        image_url = None
        if include_image:
            # Fetched rather than only read from the cache: a report's top
            # game isn't necessarily one being played now, so its artwork may
            # never have been fetched. fetch_game_assets checks the cache first.
            assets = await fetch_game_assets(self.hass, game)
            raw_image_url = assets.get("hero") or assets.get("grid")
            if raw_image_url:
                image_url = await self._make_external_url(raw_image_url, game)
            _LOGGER.debug(
                "Gaming Status: report image for top game '%s': %r", game, image_url
            )

        # Only used when Discord Notification Colors is set to "Game Color".
        # None when color extraction is off, which gives the default color.
        platform_sensors = self.hass.data.get(DOMAIN, {}).get("platform_sensors", {})
        for sensor_obj in platform_sensors.values():
            if getattr(sensor_obj, "_owner_name", None) == player:
                color = _dominant_color_for(sensor_obj, game)
                if color:
                    return image_url, color
        return image_url, None

    # ------------------------------------------------------------------
    # Monthly and yearly recaps (from the long-term play history)
    # ------------------------------------------------------------------

    async def _trigger_recaps(self, now) -> None:
        """Runs daily. Sends each enabled recap once, early in the month."""
        archive = get_archive(self.hass)
        if (
            archive is None
            or not self._enable_notifications
            or now.day > _RECAP_LAST_DAY
        ):
            return
        for kind in ("monthly", "yearly"):
            if not self._cached_recap.get(kind) or (
                kind == "yearly" and now.month != 1
            ):
                continue
            first, _end, _title = _recap_period(kind, now.date(), so_far=False)
            key = f"recap_{kind}_sent"
            if first.isoformat() in (
                self._recaps_sent.get(kind),
                await archive.async_get_meta(key),
            ):
                continue
            if await self._send_recap(kind, now.date(), so_far=False):
                self._recaps_sent[kind] = first.isoformat()
                await archive.async_set_meta(key, first.isoformat())

    async def async_send_recap_now(self, kind: str) -> None:
        """The recap buttons (button.py): this month or year so far. Like the
        weekly report's button, it still respects the notifications switch."""
        if self._enable_notifications:
            await self._send_recap(kind, dt_util.now().date(), so_far=True)

    async def _send_recap(self, kind: str, today: date, so_far: bool) -> bool:
        """True once at least one destination has it."""
        archive = get_archive(self.hass)
        destinations = self._cached_recap.get("destinations", [])
        if archive is None or not destinations:
            return False
        first, end, title = _recap_period(kind, today, so_far)
        since = dt_util.start_of_local_day(first)
        until = dt_util.start_of_local_day(end)

        selected = self._cached_recap.get("players", [])
        players = {
            safe_owner_slug(name): name
            for name in self._cached_players
            if not selected or name in selected
        }
        summaries = await archive.async_summaries(players, since, until)
        if summaries is None:
            return False
        ranked = sorted(
            summaries.items(), key=lambda item: item[1]["total_seconds"], reverse=True
        )

        # A period that began before the history did is only partly covered.
        note = None
        started = await archive.async_get_meta("started")
        if started:
            started_dt = dt_util.as_local(dt_util.utc_from_timestamp(float(started)))
            if not ranked and started_dt >= until:
                return False  # Nothing could have been saved for this period.
            if started_dt > since:
                note = (
                    "Play history started on "
                    f"{started_dt.strftime('%B')} {started_dt.day}, {started_dt.year}, "
                    "so earlier play may be missing."
                )

        image_url = game_color = None
        if ranked and ranked[0][1]["games"]:
            image_url, game_color = await self._report_artwork(
                players[ranked[0][0]],
                ranked[0][1]["games"][0][0],
                self._cached_recap.get("include_images", True),
            )

        sent = False
        for ep_id in destinations:
            bold = (
                self._cached_endpoints.get(ep_id, {}).get("type")
                in DISCORD_ENDPOINT_TYPES
            )
            blocks = [
                self._recap_block(players[slug], summary, bold)
                for slug, summary in ranked
            ]
            sent |= await self._send_to_endpoint(
                ep_id,
                self._recap_message(blocks, note),
                image_url=image_url,
                game_title=title,
                event_type="weekly",
                game_color=game_color,
            )
        return sent

    @staticmethod
    def _recap_message(blocks: list[str], note: str | None) -> str:
        """The players' blocks, leaving out the last ones if they don't fit."""
        tail = f"\n\n{note}" if note else ""
        if not blocks:
            return f"No gaming activity recorded.{tail}"
        kept: list[str] = []
        length = len(tail)
        for block in blocks:
            if kept and length + len(block) > _RECAP_MAX_CHARS:
                break
            kept.append(block)
            length += len(block) + 2
        left_out = len(blocks) - len(kept)
        if left_out:
            kept.append(f"…and {left_out} more player{'s' if left_out != 1 else ''}")
        return "\n\n".join(kept) + tail

    def _recap_block(self, name: str, summary: dict, bold: bool) -> str:
        """One player's part of a recap."""
        from .utils import _format_time

        def _day(value: date) -> str:
            return f"{value.strftime('%B')} {value.day}"

        count = summary["game_count"]
        header = (
            f"{name}: {_format_time(summary['total_seconds'])} "
            f"in {count} game{'s' if count != 1 else ''}"
        )
        lines = [f"**{header}**" if bold else header]
        top = max(1, min(5, int(self._cached_recap.get("top_games_count", 3) or 3)))
        lines += [
            f"   - {game} ({_format_time(seconds)})"
            for game, seconds in summary["games"][:top]
        ]
        if longest := summary["longest_session"]:
            when = dt_util.as_local(dt_util.utc_from_timestamp(longest["start_ts"]))
            lines.append(
                f"Longest session: {longest['game']}, "
                f"{_format_time(longest['seconds'])} on {_day(when.date())}"
            )
        if summary["busiest_day"]:
            day, seconds = summary["busiest_day"]
            lines.append(
                f"Busiest day: {_day(date.fromisoformat(day))} "
                f"({_format_time(seconds)})"
            )
        if summary["top_platform"]:
            label, seconds = summary["top_platform"]
            lines.append(f"Most played on: {label} ({_format_time(seconds)})")
        if summary["achievements"]:
            lines.append(f"Achievements and trophies: {summary['achievements']:,}")
        return "\n".join(lines)
