"""Full game-library scan subsystem -- opt-in, nested under
OPT_ENABLE_ACHIEVEMENT_TRACKING (see const.py): every game a player has
ever played, not just the one currently running. Unlike the rest of Gaming
Status (which predates DataUpdateCoordinator and uses ad hoc event-driven
updates), this is a genuine "poll on a long interval, many entities read
one shared result" shape, so it uses HA's idiomatic tool for exactly that.

One LibraryScanCoordinator per player, covering every platform (steam/xbox/
playstation) that player already has a PersistentStatusSensor for -- reuses
the exact same credential-resolution helpers (utils.resolve_*) as the
current-game-only enrichment, so no separate credential setup is needed.

Xbox's title-history call and PSN's full trophy-titles list each already
return every title's achievement/gamerscore SUMMARY (counts) in one/a
handful of bulk requests -- no per-title lookup needed for that. Only
Steam genuinely needs one call per owned game for even the summary
(Steam's Web API has no bulk equivalent); the per-appid schema is cached
forever afterward (see utils.STEAM_SCHEMA_CACHE), but the achievement
counts themselves are never cached, so a full scan is still one real
network call per owned game -- see the Steam budget/rotation note below
for why that's no longer done in one uninterrupted burst.

Getting real per-achievement UNLOCK DETAIL (name/timestamp, not just
counts) for recent_achievements IS a genuine per-title cost for Xbox/PSN,
though -- so this module has multi-cycle backfill/budgeting machinery for
that too, just shaped differently. A free, already-fetched per-title "last
activity" timestamp (Xbox: title_history.last_time_played; PSN:
lastUpdatedDateTime, confirmed to specifically track "last trophy earned")
lets a normal scan cheaply detect which titles changed since last time and
only pay for a detail call on those (see the _activity_cursor diff logic
in _scan_xbox/_scan_psn). Separately, a paced, budgeted backfill pass
(async_run_backfill_pass, driven by an independent timer in __init__.py,
decoupled from this coordinator's own scan interval) walks through titles
never yet resolved a few at a time, so a large existing library doesn't
get flooded with per-title calls in one burst just to seed real
historical data.

Steam has no equivalent free delta signal to know which games changed --
its achievement endpoint has to be called to find out. Instead of hitting
every owned game every scan (a burst of potentially hundreds of
authenticated calls in under a minute -- exactly the kind of traffic
pattern that can get a Steam Web API key throttled, which matters doubly
here since this integration reuses the same key as HA's own steam_online
integration by default), _scan_steam refreshes a rotating, budget-capped
slice of the owned-games list each cycle (see TARGET_AGGREGATE_STEAM_SCAN_
BUDGET in const.py) -- every game still gets refreshed eventually, just
spread across multiple scan cycles instead of one burst.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import ubisoft_feed, utils
from .const import (
    ACHIEVEMENT_STORE_LABELS,
    DOMAIN,
    EPIC_LIBRARY_DETAIL_BUDGET,
    GOG_LIBRARY_DETAIL_BUDGET,
    GSA_ATTR_UBISOFT_TOPIC,
    LIBRARY_BACKFILL_MAX_ATTEMPTS,
    LIBRARY_ONLY_PLATFORM_CONFIG,
    LIBRARY_PLATFORM_SCAN_STALL_TIMEOUT_SECONDS,
    PLATFORM_CONFIG,
    PSN_LIBRARY_BACKFILL_BUDGET_PER_CYCLE,
    TARGET_AGGREGATE_STEAM_SCAN_BUDGET,
    XBOX_LIBRARY_ART_BACKFILL_BUDGET_PER_CYCLE,
    XBOX_LIBRARY_BACKFILL_BUDGET_PER_CYCLE,
)
from .device import find_platform_sensor, gsa_sources, safe_owner_slug
from .utils import _elapsed_seconds, _normalize_game_name, _safe_parse_datetime

_LOGGER = logging.getLogger(__name__)

_STORAGE_VERSION = 1
# Achievement/art backfill passes (every 15 minutes, for days on a large
# library) and Ubisoft-only refreshes change the library a little at a time,
# so their saves are batched: at most one per this many seconds. A finished
# full scan still saves straight away, and a batched save is written out on
# unload/reload and when Home Assistant stops.
_DEFERRED_SAVE_SECONDS = 3600
_TIER_KEYS = ("bronze", "silver", "gold", "platinum")

# A "SteamGridDB has no art for this title" result is cached too, but isn't
# trusted forever -- SGDB's catalog grows over time, so it's re-checked
# after this many seconds instead of repeating the full search+fetch on
# every single scan (the previous behavior) or sticking forever.
ART_NOT_FOUND_RECHECK_SECONDS = 86400  # 24 hours
# A resolved-art entry not used by any scan for this long (a game sold,
# hidden, excluded or renamed) is dropped when the library is saved, so the
# persisted cache can't grow forever. Every scan looks up each listed game,
# which refreshes its entry, so games still in the library are never dropped.
ART_CACHE_KEEP_SECONDS = 90 * 86400
# hass.data key: [count] of library scans currently running, all players.
_SCANS_RUNNING_KEY = "gaming_status_library_scans_running"

# The stall timer (an asyncio.Timeout) of the platform scan running in the
# current task -- see _scan_platform_safely. A context variable rather than
# an attribute because a player's platforms scan concurrently, each in its
# own gather() task with its own copy of the context, so each one sees only
# its own timer. None outside a scan (backfill passes, current-game art).
_platform_scan_timer: contextvars.ContextVar[asyncio.Timeout | None] = (
    contextvars.ContextVar("gaming_status_platform_scan_timer", default=None)
)


def _note_scan_progress():
    """Push the current platform scan's stall deadline back -- it just
    finished another game. Every platform's per-game loop goes through
    _async_art_for once per game, which calls this, so a scan only trips
    the timer when a single game (its achievement fetches and artwork
    included) or the platform's up-front list fetch stops moving."""
    timer = _platform_scan_timer.get()
    if timer is not None and not timer.expired():
        timer.reschedule(
            asyncio.get_running_loop().time()
            + LIBRARY_PLATFORM_SCAN_STALL_TIMEOUT_SECONDS
        )


# Console disambiguation for PSN titles that exist as separate entries per
# console generation (e.g. a PS3 disc version and a separate PS4 remaster
# of the same game, sharing no other distinguishing text in their name) --
# there's no way to tell which is which from the title alone. Surfaced as
# its own "console" field on each game entry (see _scan_psn), deliberately
# never appended to `name`/`title` -- that would get silently truncated
# away in exactly the narrow-column contexts where it matters most, and
# would also require the plain name used for art lookup/matching to
# diverge from the displayed title.
#
# PSN's trophyTitlePlatform values (PS3/PS4/PS5/PSVITA) are well-
# documented (see the PSN Trophy API v2 reference already linked in this
# module) and confirmed stable.
#
# No Xbox equivalent -- see the comment in _scan_xbox where `console` is
# set to None for why title.devices isn't fit for this same purpose there.
_PSN_PLATFORM_LABELS = {
    "ps3": "PS3",
    "ps4": "PS4",
    "ps5": "PS5",
    "psvita": "VITA",
    "pspc": "PC",
}


# How many scans it takes to look up every total again, for a Steam account
# that isn't the API key's own.
_STEAM_TOTALS_SCANS = 14


def _steam_hours(game):
    return round((game.get("playtime_forever") or 0) / 60, 1)


def _percent(earned, total):
    # total == 0 covers both "this title genuinely has no achievements" and
    # any remaining bad-data case -- either way 0.0% is the honest display
    # value; returning None here used to surface as the literal string
    # "None%" in dashboards.
    if not total:
        return 0.0
    return round(100 * earned / total, 1)


def _target_sensor(hass, owner_name, platform):
    """Resolves the live PersistentStatusSensor entity for one player's
    platform -- the same hass.data[DOMAIN]["platform_sensors"] lookup
    __init__.py's rename_game/delete_game services already use. Lets
    library-scan-discovered achievements feed into the exact same
    recent_achievements history/Store the real-time tracker maintains,
    rather than needing a separate one. Returns None if that sensor
    doesn't exist (e.g. mid-reload) -- callers must handle that."""
    return find_platform_sensor(hass, owner_name, platform)


def _dominant_color_for(sensor_obj, game_name):
    """Best-effort read of a sensor's own persisted per-game color cache --
    no new local-download/extraction pipeline is added to this module just
    for library-scan-discovered unlocks; a title never actually played
    through this integration's own current-game tracking simply has no
    entry yet, and the frontend already renders that gracefully."""
    entry = sensor_obj._color_history_cache.get(game_name)
    if isinstance(entry, dict):
        return entry.get("color")
    return None


class LibraryScanCoordinator(DataUpdateCoordinator):
    """One per player. `platform_sources` is {"steam"|"xbox"|"playstation":
    source_entity_id} for whichever platforms that player already has a
    PersistentStatusSensor for -- passed in directly from
    sensor.py's async_setup_entry, since that's exactly where these are
    already known, rather than re-deriving them via another entity-registry
    scan."""

    def __init__(
        self,
        hass,
        owner_name,
        platform_sources,
        scan_interval_hours,
        excluded_games=None,
        steam_scan_budget=None,
        multi_steam_account_household=False,
    ):
        safe_owner = safe_owner_slug(owner_name)
        super().__init__(
            hass,
            _LOGGER,
            name=f"gaming_status_library_{safe_owner}",
            update_interval=timedelta(hours=scan_interval_hours),
        )
        self._owner_name = owner_name
        self.owner_name = owner_name  # public -- read by button.py's entity naming
        self._platform_sources = platform_sources
        # Same global + per-player exclusion lists PersistentStatusSensor
        # already applies to "currently playing" tracking -- normalized the
        # same way (_normalize_game_name) so a title excluded there is
        # excluded here too, regardless of punctuation/casing differences.
        self._excluded_normalized = {
            _normalize_game_name(g) for g in (excluded_games or [])
        }
        # Per-cycle cap on how many owned Steam games get a live achievement
        # refresh in one _scan_steam pass -- see const.py's
        # TARGET_AGGREGATE_STEAM_SCAN_BUDGET for the full rationale. Falls
        # back to the un-scaled target if the caller doesn't pass one (e.g.
        # a future direct instantiation outside async_setup_entry).
        self._steam_scan_budget = (
            steam_scan_budget or TARGET_AGGREGATE_STEAM_SCAN_BUDGET
        )
        # Only when 2+ distinct Steam accounts are configured across the
        # whole household does Steam's per-account achievement-data
        # restriction (see utils.resolve_steam_credentials's
        # is_confirmed_owner) actually risk showing one player's real data
        # under another's profile -- with a single Steam account there's
        # nothing else to cross-contaminate with, so an unprovable/legacy
        # credential resolution is safe to just trust, same as before this
        # fix existed.
        self._multi_steam_account_household = multi_steam_account_household
        # Round-robin position into the owned-games list for the NEXT
        # _scan_steam pass -- persisted (see async_load_stored/
        # _async_update_data) so a restart resumes where it left off
        # instead of always favoring whichever games sort first.
        self._steam_scan_offset = 0
        self._store = Store(
            hass, _STORAGE_VERSION, f"gaming_status_library_{safe_owner}"
        )
        # {normalized_title: {"grid":.., "hero":.., "logo":.., "icon":..}} --
        # resolved SteamGridDB URLs rarely change, so persisting this means
        # repeat scans skip the search+asset lookup entirely for games
        # already resolved (only new/never-seen titles cost anything).
        self._art_cache = {}
        # Set by _async_art_for; read by _backfill_art to stop a batch early.
        self._last_art_transient = False
        # {normalized_title: asyncio.Event} -- SteamGridDB lookups in flight.
        # Platforms scan concurrently, so a title owned on two of them can
        # be looked up by both at once; the second waits for the first's
        # result instead of repeating the same calls.
        # Every player's scan shares it, for the same reason.
        self._art_inflight = hass.data.setdefault(DOMAIN, {}).setdefault(
            "library_art_inflight", {}
        )
        # {"xbox"|"playstation": {title_id: iso_timestamp}} -- per-title
        # "last known activity" cursor for delta detection (see _scan_xbox/
        # _scan_psn). Steam has no equivalent timestamp signal -- its
        # budget-capped round-robin (_steam_scan_offset above) is a
        # different, simpler mechanism for the same underlying problem
        # (bounding how much work one scan does).
        self._activity_cursor = {"xbox": {}, "playstation": {}}
        # {"xbox"|"playstation": {title_id: True}} -- which titles have
        # ever had their real per-achievement/trophy unlock DETAIL
        # successfully resolved for THIS player. Deliberately per-player
        # (not shared across players the way Trophy Hub's achievement-total
        # cache is), since this tracks per-player unlock HISTORY, not a
        # game-intrinsic fact like an achievement's total count.
        self._backfill_done = {"xbox": {}, "playstation": {}}
        # {"xbox"|"playstation": {title_id: failure_count}} -- consecutive
        # failed detail-fetch attempts for a title still in _backfill_done.
        # Cleared the moment a title actually resolves; a title that never
        # resolves reaches LIBRARY_BACKFILL_MAX_ATTEMPTS and gets given up
        # on (see _backfill_platform) instead of retrying forever.
        self._backfill_attempts = {"xbox": {}, "playstation": {}}
        # {platform: source_entity_id} that produced the PERSISTED scan
        # result, as opposed to _platform_sources (what's configured right
        # now). async_schedule_or_refresh compares the two to notice that
        # this player's scan scope changed since that data was captured --
        # None means the stored file predates this being recorded, which
        # that method handles with its own fallback.
        self._stored_platform_sources = None
        # Pending "resume the schedule" timer from async_schedule_or_refresh,
        # and whether this coordinator has been shut down (an options reload
        # replaces it) -- see async_shutdown.
        self._unsub_resume = None
        self._shut_down = False
        # Ubisoft data is pushed by Gaming Status Agent (see ubisoft_feed.py);
        # a new message rebuilds just the Ubisoft part of the library.
        self._ubisoft_base = None
        self._unsub_ubisoft = None
        # Set while the Agent sensor hasn't advertised a Ubisoft topic yet
        # (e.g. Home Assistant started before the Agent): watches that sensor
        # so the library fills in as soon as it does, not at the next scan.
        self._unsub_ubisoft_source = None
        # A Ubisoft-only refresh in progress, and whether another push came
        # in meanwhile (then it runs once more, rather than overlapping).
        self._ubisoft_refreshing = False
        self._ubisoft_refresh_again = False
        # Set when the full scan in progress (if any) finishes, so a
        # Ubisoft push during the first scan waits for it instead of
        # starting a second full scan alongside it.
        self._full_scan_done: asyncio.Event | None = None
        # See _DEFERRED_SAVE_SECONDS.
        self._last_saved = 0.0
        self._save_pending = False

    async def async_shutdown(self):
        """Stops this coordinator's own timer and any in-flight backfill
        pass. After an options reload a new coordinator owns the same
        storage file, so this one must stop calling APIs and saving."""
        self._shut_down = True
        if self._unsub_ubisoft is not None:
            self._unsub_ubisoft()
            self._unsub_ubisoft = None
        if self._unsub_ubisoft_source is not None:
            self._unsub_ubisoft_source()
            self._unsub_ubisoft_source = None
        if self._unsub_resume is not None:
            self._unsub_resume()
            self._unsub_resume = None
        # After a reload the new coordinator loads this same file, so a
        # batched save must be written now, not left to fire later over it.
        if self._save_pending and self.data:
            await self._async_save(self.data)
        await super().async_shutdown()

    def _store_payload(self, data):
        """The complete persisted shape, defined in exactly one place.

        Both writers (a finished scan in _async_update_data, and a
        backfill pass in async_run_backfill_pass) save the WHOLE dict
        rather than read-modify-writing it, so any field defined in only
        one of them would be silently wiped by the other the next time it
        ran -- the backfill timer fires every 15 minutes (see
        __init__.py's _library_backfill_tick), so that loss would be
        quick and invisible. Funnelling both through here makes that
        class of bug structurally impossible.

        The summary's "games" list is left out: it's every platform's
        "games" list joined in order (see _aggregate), so storing it too
        would write every game twice. async_load_stored rebuilds it."""
        if isinstance(data, dict) and isinstance(data.get("platforms"), dict):
            data = {key: value for key, value in data.items() if key != "games"}
        self._prune_art_cache()
        return {
            "data": data,
            "art_cache": self._art_cache,
            "activity_cursor": self._activity_cursor,
            "backfill_done": self._backfill_done,
            "backfill_attempts": self._backfill_attempts,
            "full_unlocks": True,
            "steam_scan_offset": self._steam_scan_offset,
            # Copied, not referenced -- keeps the persisted payload
            # independent of the live dict handed in at construction.
            "platform_sources": dict(self._platform_sources),
        }

    def _prune_art_cache(self):
        """Drops resolved-art entries no scan has used in ART_CACHE_KEEP_SECONDS."""
        cutoff = time.time() - ART_CACHE_KEEP_SECONDS
        stale = [
            key
            for key, entry in self._art_cache.items()
            if not isinstance(entry, dict) or entry.get("used_at", 0) < cutoff
        ]
        for key in stale:
            del self._art_cache[key]

    async def async_load_stored(self):
        """Restore the last scan's result + resolved-art cache immediately
        on startup, so a restart doesn't blank the sensors or force an
        immediate rescan across every tracked player at once."""
        stored = await self._store.async_load()
        if stored:
            self._stored_platform_sources = stored.get("platform_sources")
            self._art_cache = stored.get("art_cache") or {}
            # Entries saved before use was tracked count as used now, so they
            # get the full keep period rather than being dropped at once.
            now = int(time.time())
            for entry in self._art_cache.values():
                if isinstance(entry, dict):
                    entry.setdefault("used_at", now)
            self._activity_cursor = stored.get("activity_cursor") or {
                "xbox": {},
                "playstation": {},
            }
            self._backfill_done = stored.get("backfill_done") or {
                "xbox": {},
                "playstation": {},
            }
            self._backfill_attempts = stored.get("backfill_attempts") or {
                "xbox": {},
                "playstation": {},
            }
            if not stored.get("full_unlocks"):
                self._refetch_unlocks()
            self._steam_scan_offset = stored.get("steam_scan_offset") or 0
            self.data = _with_summary_games(stored.get("data"))

    def _refetch_unlocks(self):
        """Older versions kept only a game's 10 most recent unlocks, so read
        every game's details once more for the play history, at the usual
        pace. Steam's come around again by themselves."""
        self._backfill_done = {"xbox": {}, "playstation": {}}
        self._backfill_attempts = {"xbox": {}, "playstation": {}}
        self._activity_cursor["epic"] = {}
        for known in self._activity_cursor.get("gog", {}).values():
            # Its counts stay, since the library shows them until it's read.
            if isinstance(known, dict):
                known["percent"] = None

    async def _async_save(self, data):
        """Saves now, replacing any batched save still waiting."""
        self._save_pending = False
        self._last_saved = time.monotonic()
        await self._store.async_save(self._store_payload(data))

    @callback
    def _schedule_save(self):
        """Saves the current data soon -- at most once per
        _DEFERRED_SAVE_SECONDS -- for the small, frequent updates."""
        delay = _DEFERRED_SAVE_SECONDS - (time.monotonic() - self._last_saved)
        self._save_pending = True
        self._store.async_delay_save(self._deferred_payload, max(delay, 1.0))

    def _deferred_payload(self):
        self._save_pending = False
        self._last_saved = time.monotonic()
        return self._store_payload(self.data)

    async def async_schedule_or_refresh(self):
        """Call after async_load_stored(), instead of an unconditional
        async_refresh(). A full scan only actually fires here if the
        restored data is missing or already older than one full scan
        interval -- otherwise this just resumes the periodic schedule from
        wherever it should naturally be (based on the ORIGINAL last-scan
        time, not now), via a one-shot delayed callback.

        This matters because Gaming Status reloads its whole config entry
        on ANY options save (see __init__.py's _async_options_updated) --
        without this guard, editing something unrelated (a title override,
        a grace period) would force a brand-new full library scan on top of
        one that may have completed minutes ago, hammering Steam/Xbox/PSN
        for no reason every time settings get touched."""
        last_synced = _safe_parse_datetime((self.data or {}).get("last_synced"))
        remaining = 0.0
        if last_synced:
            elapsed = _elapsed_seconds(last_synced, dt_util.now())
            remaining = self.update_interval.total_seconds() - elapsed

        # The freshness check above is purely time-based, so on its own it
        # can't tell that this player is now tracking a DIFFERENT set of
        # platforms than the persisted result covers. Without this, newly
        # enabling a platform (or re-pointing one at a different source
        # entity) leaves that platform's library sensor empty until the
        # whole interval happens to elapse -- up to 12h by default, with
        # no indication anything is pending.
        #
        # Self-limiting by construction: a real scan always writes a
        # platforms entry for every configured platform, even one whose
        # own scan failed outright (see _scan_platform_safely/_aggregate),
        # so this can force at most one extra scan per actual scope
        # change and can never loop.
        # Checked unconditionally rather than only as a fallback: it's the
        # question that actually matters ("do we have data for everything
        # we're supposed to?"), it covers a Store file written before
        # platform_sources was recorded, and it closes a narrow race where
        # a backfill pass (which shares this file, on its own 15-minute
        # timer) persists the NEW scope while `data` is still the old
        # pre-rescan result -- which would otherwise look settled after a
        # restart and silently reinstate the very gap this guards against.
        scanned_platforms = set((self.data or {}).get("platforms") or {})
        scope_changed = set(self._platform_sources) != scanned_platforms
        if not scope_changed and self._stored_platform_sources is not None:
            # Same platforms, but one may have been re-pointed at a
            # different source entity (e.g. a profile deleted and
            # recreated) -- the data would then describe the wrong
            # account, which a key-only comparison can't see.
            scope_changed = self._stored_platform_sources != self._platform_sources

        if remaining <= 0 or scope_changed:
            if scope_changed and remaining > 0:
                _LOGGER.info(
                    "Gaming Status: library scan scope changed for %s (scanned %s, "
                    "now tracking %s) -- rescanning now instead of waiting out the "
                    "remaining %.0fs, so a newly-added platform isn't left without "
                    "data until the next scheduled scan.",
                    self._owner_name,
                    self._stored_platform_sources or sorted(scanned_platforms),
                    self._platform_sources,
                    remaining,
                )
            await self.async_refresh()
        else:
            _LOGGER.debug(
                "Gaming Status: library scan for %s already fresh (next due in %.0fs) -- "
                "resuming schedule instead of rescanning now.",
                self._owner_name,
                remaining,
            )
            self._unsub_resume = async_call_later(
                self.hass, remaining, self._handle_scheduled_refresh
            )

    async def _handle_scheduled_refresh(self, _now):
        self._unsub_resume = None
        await self.async_refresh()

    async def _async_update_data(self):
        # Counted hass-wide, not per coordinator: every player's scans and
        # art backfills share one SteamGridDB limiter, so one player's
        # backfill has to yield to ANY player's scan (see _backfill_art).
        running = self.hass.data.setdefault(_SCANS_RUNNING_KEY, [0])
        running[0] += 1
        done = self._full_scan_done = asyncio.Event()
        try:
            return await self._async_scan_all_platforms()
        finally:
            running[0] -= 1
            done.set()
            if self._full_scan_done is done:
                self._full_scan_done = None

    async def _async_scan_all_platforms(self):
        previous_platforms = (self.data or {}).get("platforms", {})
        # Each platform has its own API and rate limiter, so they scan
        # concurrently; results are keyed back in steam/xbox/playstation/
        # epic/ubisoft/gog order so _aggregate's output order is unchanged.
        scans = [
            (platform, scan_fn)
            for platform, scan_fn in (
                ("steam", self._scan_steam),
                ("xbox", self._scan_xbox),
                ("playstation", self._scan_psn),
                ("epic", self._scan_epic),
                ("ubisoft", self._scan_ubisoft),
                ("gog", self._scan_gog),
            )
            if platform in self._platform_sources
        ]
        results = await asyncio.gather(
            *(
                self._scan_platform_safely(
                    platform,
                    scan_fn,
                    self._platform_sources[platform],
                    previous_platforms,
                )
                for platform, scan_fn in scans
            )
        )
        raw_by_platform = {platform: raw for (platform, _), raw in zip(scans, results)}

        result = _aggregate(self._drop_store_overridden(raw_by_platform))
        await self._async_save(result)
        # This scan's scope is now what's persisted -- keeps the
        # scope-change check in async_schedule_or_refresh accurate without
        # needing to re-read the file.
        self._stored_platform_sources = dict(self._platform_sources)
        return result

    def _drop_store_overridden(self, raw_by_platform):
        """Remove each game with an Achievement Store Override from every
        other store's library list, so it is listed (and its achievements
        counted) once, under the store the player chose -- e.g. a GOG game
        that uses Epic Online Services is on the player's Epic profile too.
        Unchanged when no overrides are set."""
        if not utils.ACHIEVEMENT_STORE_OVERRIDES:
            return raw_by_platform
        result = {}
        for platform, raw in raw_by_platform.items():
            games = raw.get("games") or []
            if platform in ACHIEVEMENT_STORE_LABELS and games:
                kept = [
                    game
                    for game in games
                    if utils.achievement_store_override(
                        self._owner_name, game.get("title")
                    )
                    in (None, platform)
                ]
                if len(kept) != len(games):
                    result[platform] = {**raw, "games": kept}
                    continue
            result[platform] = raw
        return result

    async def _scan_platform_safely(
        self, platform, scan_fn, source_entity_id, previous_platforms
    ):
        """Wraps one platform's scan so a single platform's failure can
        never (a) crash the WHOLE coordinator update -- one
        LibraryScanCoordinator covers every platform for a given player, so
        an uncaught exception from just one of them would otherwise mark
        ALL of that player's library sensors "Unavailable" -- or (b) zero
        out that platform's own contribution to the totals just because its
        top-level bulk list fetch failed (e.g. a Xbox title-history
        ReadTimeout), as opposed to a single game/title within it, which the
        per-title loops inside _scan_steam/_scan_xbox/_scan_psn already
        protect. Falls back to this platform's own last-known-good games
        list on either failure mode -- the same "never regress on a fetch
        failure" principle already applied per-game, just one level up.

        Also stops a scan that has stopped making progress (see
        LIBRARY_PLATFORM_SCAN_STALL_TIMEOUT_SECONDS) and treats it the same
        way, so one stuck platform can't hold back the others' results."""
        timer = None
        token = None
        try:
            async with asyncio.timeout(
                LIBRARY_PLATFORM_SCAN_STALL_TIMEOUT_SECONDS
            ) as timer:
                token = _platform_scan_timer.set(timer)
                raw = await scan_fn(source_entity_id)
        except Exception as e:
            # expired() tells the stall timer apart from a TimeoutError
            # raised by something inside the scan itself.
            if isinstance(e, TimeoutError) and timer is not None and timer.expired():
                stall_minutes = round(LIBRARY_PLATFORM_SCAN_STALL_TIMEOUT_SECONDS / 60)
                _LOGGER.warning(
                    "Gaming Status: %s library scan for %s made no progress for %d "
                    "minutes -- stopped it and kept last known data",
                    platform,
                    self._owner_name,
                    stall_minutes,
                )
                raw = {
                    "games": [],
                    "error": f"Scan stopped after {stall_minutes} minutes without progress",
                }
            else:
                _LOGGER.warning(
                    "Gaming Status: %s library scan crashed for %s -- keeping last known data: %s: %s",
                    platform,
                    self._owner_name,
                    type(e).__name__,
                    e,
                )
                raw = {"games": [], "error": f"{type(e).__name__}: {e}"}
        finally:
            # A Ubisoft-only refresh calls this directly, outside a gather()
            # task, so the timer must not outlive the call in that context.
            if token is not None:
                _platform_scan_timer.reset(token)

        if not raw.get("games") and raw.get("error"):
            previous_games = previous_platforms.get(platform, {}).get("games")
            if previous_games:
                _LOGGER.debug(
                    "Gaming Status: %s library scan failed for %s (%s) -- falling back to last "
                    "known %d games instead of zeroing this platform's totals for this cycle",
                    platform,
                    self._owner_name,
                    raw["error"],
                    len(previous_games),
                )
                previous = previous_platforms.get(platform, {})
                raw = {
                    **raw,
                    "games": previous_games,
                    "account_id": previous.get("account_id"),
                }
                if previous.get("owned_game_count") is not None:
                    raw.setdefault("owned_game_count", previous["owned_game_count"])
                if previous.get("gamertag") and not raw.get("gamertag"):
                    raw["gamertag"] = previous["gamertag"]

        return raw

    def _fresh_cached_art(self, cache_key, overridden_now):
        """The cached SGDB-derived art for cache_key, or None if there's no
        entry, a previously-overridden type has since been un-overridden,
        or it's a stale "nothing found" result due a recheck."""
        cached = self._art_cache.get(cache_key)
        if not (
            isinstance(cached, dict)
            and "art" in cached
            and not (set(cached.get("overridden", [])) - overridden_now)
        ):
            return None
        checked_at = cached.get("checked_at")
        if checked_at is not None and (
            time.time() - checked_at > ART_NOT_FOUND_RECHECK_SECONDS
        ):
            return None
        cached["used_at"] = int(time.time())
        return dict(cached["art"])

    def _known_art(self, cache_key, overridden_now):
        """_fresh_cached_art, or what another player's scan found for a game
        they both own."""
        art = self._fresh_cached_art(cache_key, overridden_now)
        if art is not None:
            return art
        coordinators = self.hass.data.get(DOMAIN, {}).get("library_coordinators", {})
        for other in list(coordinators.values()):
            entry = other._art_cache.get(cache_key) if other is not self else None
            if not isinstance(entry, dict) or "art" not in entry:
                continue
            mine = self._art_cache.get(cache_key)
            self._art_cache[cache_key] = {**entry, "art": dict(entry["art"])}
            art = self._fresh_cached_art(cache_key, overridden_now)
            if art is not None:
                return art
            # Theirs is no use either.
            if mine is None:
                del self._art_cache[cache_key]
            else:
                self._art_cache[cache_key] = mine
        return None

    def _art_needs_lookup(self, title):
        """True if `title` has no trustworthy SteamGridDB result cached yet
        -- i.e. _async_art_for would currently be showing a platform-native
        stand-in (or nothing) for it. Cheap, no I/O."""
        if not title:
            return False
        cache_key = _normalize_game_name(title)
        overridden_now = {
            t
            for t, m in (
                ("grid", utils.CUSTOM_GRID_MAP),
                ("hero", utils.CUSTOM_HERO_MAP),
                ("logo", utils.CUSTOM_LOGO_MAP),
                ("icon", utils.CUSTOM_ICON_MAP),
            )
            if cache_key in m
        }
        if len(overridden_now) == 4:
            return False
        return self._known_art(cache_key, overridden_now) is None

    async def _async_art_for(self, title, native_grid=None):
        """External-URL-only SteamGridDB lookup (see
        utils.fetch_game_grid_urls_remote) -- never downloaded/cached
        locally, unlike the current-game sensors' artwork. The SteamGridDB-
        sourced portion is persisted here by resolved title so a 12h+ rescan
        doesn't repeat the search for games already resolved. A manual
        CUSTOM_GRID/HERO/LOGO/ICON_MAP override is always re-applied fresh
        on top of the cached (or freshly-fetched) result below -- a cheap
        in-memory dict lookup, no local download either way -- so a newly-
        added or changed override takes effect on the very next scan
        without needing to bypass this cache for the OTHER, non-overridden
        asset types too. If an override is later removed, the asset
        type(s) it used to cover are treated as a cache miss (real
        SteamGridDB art for them was never fetched while overridden), so
        they get a real chance to resolve from SteamGridDB again instead of
        sticking at None forever. Not gated on STEAMGRIDDB_API_KEY here --
        a library scanned entirely through manual overrides, with no
        SteamGridDB key configured at all, is a valid setup
        fetch_game_grid_urls_remote already handles on its own."""
        if not title:
            return {"grid": None, "hero": None, "logo": None, "icon": None}
        cache_key = _normalize_game_name(title)
        override_maps = {
            "grid": utils.CUSTOM_GRID_MAP,
            "hero": utils.CUSTOM_HERO_MAP,
            "logo": utils.CUSTOM_LOGO_MAP,
            "icon": utils.CUSTOM_ICON_MAP,
        }
        overridden_now = {t for t, m in override_maps.items() if cache_key in m}

        art = self._known_art(cache_key, overridden_now)
        inflight = self._art_inflight.get(cache_key)
        if art is None and inflight is not None:
            await inflight.wait()
            art = self._known_art(cache_key, overridden_now)
        self._last_art_transient = False

        if art is None and native_grid:
            # The platform already handed us a cover (Xbox title-history's
            # displayImage) -- show it now instead of a SteamGridDB lookup.
            # At 5 SGDB calls per title on a 2/sec limiter, a ~4000-title
            # Game Pass-heavy library otherwise spent ~2.8h of every scan on
            # art alone. Nothing is cached here, so the title stays pending
            # for _backfill_art, which swaps in SteamGridDB's art (preferred
            # -- consistent sizing) a budgeted batch per backfill tick.
            art = {"grid": native_grid, "hero": None, "logo": None, "icon": None}

        if art is None:
            done = asyncio.Event()
            self._art_inflight[cache_key] = done
            try:
                art, transient = await utils.fetch_game_grid_urls_remote(
                    self.hass, title
                )
            finally:
                done.set()
                if self._art_inflight.get(cache_key) is done:
                    del self._art_inflight[cache_key]
            sgdb_only = {
                asset_type: (None if asset_type in overridden_now else value)
                for asset_type, value in art.items()
            }
            entry = {
                "art": sgdb_only,
                "overridden": sorted(overridden_now),
                "used_at": int(time.time()),
            }
            if not any(sgdb_only.values()):
                entry["checked_at"] = time.time()
            # A transient failure (429, timeout) caches nothing at all --
            # not even partial results -- so the next scan retries this
            # title instead of treating it as artless for 24h.
            if not transient:
                self._art_cache[cache_key] = entry
            self._last_art_transient = transient

        # SteamGridDB confirmed it has no cover -- keep the platform's own
        # rather than showing none.
        if native_grid and not art.get("grid"):
            art["grid"] = native_grid

        for asset_type, override_map in override_maps.items():
            if cache_key in override_map:
                art[asset_type] = override_map[cache_key]

        _note_scan_progress()
        return art

    async def _scan_steam(self, source_entity_id):
        api_key, steamid64, is_confirmed_owner = utils.resolve_steam_credentials(
            self.hass, source_entity_id
        )
        if not api_key or not steamid64:
            return {"games": [], "error": "not_configured"}
        # Steam's GetPlayerAchievements only reliably returns real data for
        # the API key's own account -- for any OTHER confirmed account, that
        # restriction is PERMANENT (every fetch, forever), not transient, so
        # this player's games must never show a real-looking earned count/
        # percent (whether fresh or carried forward from a stale/poisoned
        # value) -- see utils.resolve_steam_credentials's is_confirmed_owner
        # docstring for the full tri-state rationale, and the module-level
        # gate on _multi_steam_account_household in __init__.
        treat_as_restricted = (
            self._multi_steam_account_household and is_confirmed_owner is False
        )

        owned_games, fetch_error = await utils.fetch_steam_owned_games(
            self.hass, api_key, steamid64
        )
        games = []
        target_sensor = _target_sensor(self.hass, self._owner_name, "steam")
        # Keyed by appid (str) -- lets a per-game fetch failure below fall
        # back to the last successfully-scanned value instead of silently
        # zeroing a game out of the total. A whole-list fetch failure is
        # already visible via `error` above; a single game's fetch failing
        # partway through this loop (Steam has no bulk achievement endpoint,
        # so this is one call per owned game, every scan -- a real target
        # for transient rate-limiting under repeated rescans) previously had
        # no fallback and no visibility at all: it just silently contributed
        # 0/0 to that scan's total, corrupting the aggregate with nothing
        # showing up in platform_errors to explain it.
        previous_steam = (self.data or {}).get("platforms", {}).get("steam", {})
        previous_games = {g.get("id"): g for g in previous_steam.get("games", [])}
        # The stored games must belong to the account being scanned now.
        # Older versions could resolve a tracked friend to the API key
        # owner's own steamid, saving the owner's games into the friend's
        # library, and the carry-forward below then kept them forever.
        # Libraries saved before the account was recorded have no id, so
        # they're rebuilt once too: games missing from this account's list
        # aren't carried forward, while games still in it keep their last
        # counts until the rotation refreshes them. Only on a successful
        # fetch: a failed one keeps the old games (and old id) as before.
        account_id = str(steamid64)
        carry_forward = True
        if previous_steam.get("account_id") != account_id:
            if fetch_error:
                account_id = previous_steam.get("account_id")
            else:
                if previous_games:
                    _LOGGER.info(
                        "Gaming Status: rebuilding %s's Steam library from "
                        "Steam account %s; stored games not in it (of %d) "
                        "are dropped",
                        self._owner_name,
                        steamid64,
                        len(previous_games),
                    )
                carry_forward = False
        # Tracked regardless of exclusion, so an excluded game is never
        # carried forward by the "missing title" fallback below.
        seen_ids = set()

        # Only a rotating, budget-capped slice of the owned-games list gets
        # a live achievement fetch this cycle -- everything else falls back
        # to its last known counts below, exactly like a failed fetch would.
        # Every game still gets refreshed eventually, just spread across
        # multiple scan cycles instead of one burst (see const.py's
        # TARGET_AGGREGATE_STEAM_SCAN_BUDGET for the full rationale).
        budget = self._steam_scan_budget
        # Games with more playtime than at the last scan, latest first: the
        # ones whose achievements are likely to have changed.
        played = sorted(
            (
                g
                for g in owned_games
                if (known := previous_games.get(str(g.get("appid")))) is not None
                and _steam_hours(g) != known.get("playtime_hours")
            ),
            key=lambda g: g.get("rtime_last_played") or 0,
            reverse=True,
        )
        if treat_as_restricted:
            # Only totals are asked for, and those rarely change.
            budget = -(-len(owned_games) // _STEAM_TOTALS_SCANS)
        else:
            played = played[: budget // 2]
            budget -= len(played)
        due_appids = {str(g.get("appid")) for g in played}
        # Sorted by appid for a stable rotation order -- GetOwnedGames isn't
        # guaranteed to return the same order every call, and an unstable
        # order would let some games drift in and out of the "due" slice
        # unevenly instead of every game getting a fair, predictable turn.
        rotation_order = sorted(owned_games, key=lambda g: str(g.get("appid") or ""))
        # Past the ones already picked, so they don't use up its turns.
        for _ in rotation_order:
            if budget <= 0:
                break
            self._steam_scan_offset %= len(rotation_order)
            turn = str(rotation_order[self._steam_scan_offset].get("appid"))
            self._steam_scan_offset += 1
            if turn not in due_appids:
                due_appids.add(turn)
                budget -= 1

        for game in owned_games:
            appid = game.get("appid")
            name = game.get("name")
            if appid:
                seen_ids.add(str(appid))
            if (
                not appid
                or not name
                or _normalize_game_name(name) in self._excluded_normalized
            ):
                continue
            # Apply the user's Title Overrides + display cleanup here, same
            # as the real-time "currently playing" pipeline already does
            # (sensor.py's _unified_update) -- otherwise a game discovered
            # via the library scan (as opposed to actually being played
            # right now) shows its raw, un-overridden platform title in
            # recent_achievements and the Library sensor's games list.
            name = utils._format_game_name_for_display(name)
            previous = previous_games.get(str(appid))
            known_total = previous.get("achievements_total") if previous else None
            if (
                treat_as_restricted
                and known_total is not None
                and str(appid) not in due_appids
            ):
                # Never the previous earned count: it may be another
                # account's (see above).
                result = {"earned": None, "total": known_total}
            elif treat_as_restricted:
                # Never calls GetPlayerAchievements at all (skip_earned).
                result = await utils.fetch_steam_achievements(
                    self.hass, steamid64, api_key, appid, skip_earned=True
                )
            elif str(appid) in due_appids:
                result = await utils.fetch_steam_achievements(
                    self.hass, steamid64, api_key, appid
                )
            else:
                result = None
            if result is not None:
                earned = result.get("earned")
                total = result.get("total", 0)
                # Steam's own analog to Xbox's last-played timestamp / PSN's
                # last-trophy-earned timestamp -- lets the Near Completion
                # card's "exclude games not played in X months" filter work
                # for Steam too, instead of leaving every Steam game exempt
                # from it (see gaming-status-cards.js's use of _activity_ts).
                # Falls back to the last known value rather than clearing it
                # when this game has never had an achievement earned yet.
                activity_ts = result.get("last_achievement_at") or (
                    previous.get("_activity_ts") if previous else None
                )
            elif treat_as_restricted:
                # A restricted game should only reach here on a genuine
                # fetch failure (e.g. a transient schema-lookup error) --
                # never fall back to a real-looking 0, carry forward
                # whatever's already there (already None for a confirmed
                # non-owner, per this same logic on every prior cycle, or
                # None for a brand-new never-scanned game).
                earned = previous.get("achievements_earned") if previous else None
                total = previous.get("achievements_total") if previous else None
                activity_ts = previous.get("_activity_ts") if previous else None
            else:
                # Either not due for a live refresh this cycle (budget), or
                # the fetch genuinely failed -- either way, keep this game's
                # last known counts rather than reporting 0/0 for it. Only a
                # brand-new, never-successfully-scanned game has nothing to
                # fall back to, in which case 0/0 is the best available
                # answer.
                earned = previous.get("achievements_earned", 0) if previous else 0
                total = previous.get("achievements_total", 0) if previous else 0
                activity_ts = previous.get("_activity_ts") if previous else None
                if str(appid) in due_appids:
                    _LOGGER.debug(
                        "Gaming Status: Steam achievement fetch failed for %s (appid %s) -- "
                        "keeping last known count (%s/%s) instead of zeroing it",
                        name,
                        appid,
                        earned,
                        total,
                    )
            art = await self._async_art_for(name)
            # Steam's per-game achievement call already returns
            # recent_unlocks at zero extra cost (unlike Xbox/PSN) -- feed
            # it straight into the real-time sensor's own accumulating
            # recent_achievements history, so a Steam achievement earned on
            # a game that isn't currently being played still shows up, with
            # no delta/backfill machinery needed for this platform at all.
            if target_sensor is not None and result and result.get("recent_unlocks"):
                target_sensor._ingest_recent_unlocks(
                    result["recent_unlocks"],
                    history=result.get("all_unlocks"),
                    game_name=name,
                    platform_label=PLATFORM_CONFIG.get("steam", {}).get(
                        "name_suffix", "Steam"
                    ),
                    hero_art_url=art.get("hero"),
                    game_dominant_color=_dominant_color_for(target_sensor, name),
                )
            games.append(
                {
                    "title": name,
                    "platform": "steam",
                    "id": str(appid),
                    "achievements_earned": earned,
                    "achievements_total": total,
                    # None (not 0.0%) whenever earned itself is unknown --
                    # _percent would otherwise either crash on None or need
                    # its own null-handling; this keeps that helper's
                    # contract simple for every other caller.
                    "percent": _percent(earned, total) if earned is not None else None,
                    # playtime_forever is already part of the GetOwnedGames
                    # response fetch_steam_owned_games returns -- no extra call.
                    "playtime_hours": _steam_hours(game),
                    "game_cover_art": art.get("grid"),
                    "game_hero_art": art.get("hero"),
                    "game_logo_art": art.get("logo"),
                    "game_icon_art": art.get("icon"),
                    "_activity_ts": activity_ts,
                }
            )

        # Carry forward any previously-tracked game simply ABSENT from this
        # scan's owned-games list entirely (not just present with a lower
        # count, which the per-game fallback above already handles) -- a
        # large enough response can come back incomplete without tripping
        # any error at all, and a game tracked last cycle doesn't actually
        # vanish from someone's real Steam library. Carrying it forward
        # unchanged is strictly safer than letting its contribution to the
        # total quietly disappear.
        if carry_forward:
            for prev_id, prev_game in previous_games.items():
                if prev_id not in seen_ids:
                    games.append(prev_game)

        return {"games": games, "error": fetch_error, "account_id": account_id}

    async def _scan_xbox(self, source_entity_id):
        entry, session, xuid = await utils.resolve_xbox_entry_and_session(
            self.hass, source_entity_id
        )
        if not entry or not session or not xuid:
            return {"games": [], "error": "not_configured"}

        titles, fetch_error = await utils.fetch_xbox_title_history(
            self.hass, entry, session, xuid
        )
        games = []
        target_sensor = _target_sensor(self.hass, self._owner_name, "xbox")
        xbox_cursor = self._activity_cursor.setdefault("xbox", {})
        xbox_done = self._backfill_done.setdefault("xbox", {})
        # Keyed by title_id (str) -- used below only to carry forward a
        # title that's entirely ABSENT from this scan's results (see the
        # "carry forward" loop at the end of this method). Deliberately NOT
        # used to floor individual titles' earned/total counts against
        # their previous values -- see the comment further down where
        # `earned`/`total` are finalized for why that specific protection
        # was removed (it could permanently lock in a one-time bad HIGH
        # reading with no way to self-correct).
        previous_games = {
            g.get("id"): g
            for g in (self.data or {})
            .get("platforms", {})
            .get("xbox", {})
            .get("games", [])
        }
        # Tracked regardless of exclusion, so an excluded title is never
        # carried forward by the "missing title" fallback below.
        seen_ids = set()
        dumped_raw_model = False
        for title in titles:
            name = getattr(title, "name", None)
            title_id = str(getattr(title, "title_id", "") or "")
            if title_id:
                seen_ids.add(title_id)

            # --- DIAGNOSTIC: unread title-history fields ---------------
            # This scan reads only 4 of the ~23 fields the title-history
            # API returns per title, and the ones it ignores are the only
            # candidates for telling a genuine Xbox title apart from a
            # non-Xbox PC game that Xbox merely OBSERVED running (the Xbox
            # app/Game Bar registers e.g. an Epic launch as "played").
            # Most promising is title_history.visible -- what Xbox's own
            # "hide from my history" feature sets, which would let a user
            # express this in Microsoft's UI instead of via a list here.
            #
            # Deliberately placed BEFORE the exclusion check below, so an
            # already-excluded title still shows up in the dump.
            #
            # Guarded, so this costs nothing unless debug is switched on,
            # and wrapped, so an unexpected attribute type can never break
            # a scan over a purely informational line.
            if _LOGGER.isEnabledFor(logging.DEBUG):
                try:
                    if not dumped_raw_model:
                        dumped_raw_model = True
                        # The whole model for one title, once per scan.
                        # python-xbox is a FORK of xbox-webapi-python, so
                        # the field names below are inferred rather than
                        # verified -- if they all come back None, this is
                        # what shows whether the data is genuinely absent
                        # or just named something else.
                        _LOGGER.debug(
                            "Gaming Status: [xbox-fields] raw model for %r -> %r",
                            name,
                            title,
                        )
                    th = getattr(title, "title_history", None)
                    gp = getattr(title, "game_pass", None)
                    _LOGGER.debug(
                        "Gaming Status: [xbox-fields] %s | id=%s devices=%r pfn=%r "
                        "type=%r media_item_type=%r visible=%r can_hide=%r "
                        "is_game_pass=%r detail=%s",
                        name,
                        title_id,
                        getattr(title, "devices", None),
                        getattr(title, "pfn", None),
                        getattr(title, "type", None),
                        getattr(title, "media_item_type", None),
                        getattr(th, "visible", None),
                        getattr(th, "can_hide", None),
                        getattr(gp, "is_game_pass", None),
                        "present" if getattr(title, "detail", None) else "None",
                    )
                except Exception as e:
                    # Worth surfacing rather than swallowing: if reading
                    # these attributes throws, that's itself a finding
                    # about the model's real shape.
                    _LOGGER.debug(
                        "Gaming Status: [xbox-fields] dump failed for %r: %s", name, e
                    )
            # --- END DIAGNOSTIC ---------------------------------------

            if not name or _normalize_game_name(name) in self._excluded_normalized:
                continue
            # Apply the user's Title Overrides + display cleanup, matching
            # the real-time "currently playing" pipeline (see the Steam
            # scan above for the full rationale).
            name = utils._format_game_name_for_display(name)
            # Deliberately no Xbox equivalent of PSN's `console` field (see
            # _PSN_PLATFORM_LABELS above) -- title.devices lists every
            # device an Xbox Play Anywhere-style entitlement COVERS (often
            # both PC and console for one purchase), not which one a given
            # unlock actually happened on, unlike PSN's trophyTitlePlatform
            # (a genuinely separate trophy list per console). Live-
            # confirmed this distinction matters: it produced misleading
            # multi-device labels and, worse, duplicate recent_achievements
            # entries for existing titles (see _ingest_recent_unlocks's
            # legacy-entry fallback matching for the migration-safety half
            # of that fix). console stays None for every Xbox entry.
            console = None
            achievement = getattr(title, "achievement", None)
            earned = getattr(achievement, "current_achievements", 0) or 0
            total = getattr(achievement, "total_achievements", 0) or 0
            # Xbox serves some displayImage URLs over plain http, which an
            # https dashboard blocks as mixed content -- the same hosts
            # answer on https.
            display_image = getattr(title, "display_image", None) or None
            if display_image and display_image.startswith("http://"):
                display_image = "https://" + display_image[len("http://") :]
            art = await self._async_art_for(name, native_grid=display_image)

            # title-history's own totalAchievements is live-confirmed
            # unreliable for some titles (observed 0 there despite a
            # nonzero currentAchievements for the same title) -- total <
            # earned is otherwise impossible, so treat it as a sure sign
            # this title's summary is bad and re-fetch an authoritative
            # count from the per-title endpoint instead of showing a
            # misleadingly-low percent.
            title_history = getattr(title, "title_history", None)
            last_played = getattr(title_history, "last_time_played", None)
            last_played_iso = last_played.isoformat() if last_played else None
            known = previous_games.get(title_id) or {}
            if (
                title_id
                and total < earned <= known.get("achievements_earned", 0)
                and known["achievements_earned"] <= known.get("achievements_total", 0)
                and last_played_iso
                and last_played_iso <= xbox_cursor.get(title_id, "")
            ):
                # Already looked up, and not played since.
                earned = known["achievements_earned"]
                total = known["achievements_total"]
            if title_id and total < earned:
                detail = await utils.fetch_xbox_title_achievement_counts(
                    self.hass,
                    entry,
                    session,
                    xuid,
                    title_id,
                    recent_limit=utils.RECENT_UNLOCKS_LIMIT,
                )
                if detail:
                    earned = detail.get("earned", earned)
                    total = detail.get("total", total)
                    # Free bonus: this call already returns recent_unlocks,
                    # so feed it in and mark this title resolved -- no
                    # separate delta/backfill call needed for it this cycle.
                    if target_sensor is not None and detail.get("recent_unlocks"):
                        target_sensor._ingest_recent_unlocks(
                            detail["recent_unlocks"],
                            history=detail.get("all_unlocks"),
                            game_name=name,
                            console=console,
                            platform_label=PLATFORM_CONFIG.get("xbox", {}).get(
                                "name_suffix", "Xbox"
                            ),
                            hero_art_url=art.get("hero"),
                            game_dominant_color=_dominant_color_for(
                                target_sensor, name
                            ),
                        )
                    xbox_done[title_id] = True

            # --- Delta-detect new activity via the free, already-fetched
            # last_time_played timestamp, and only pay for a per-title
            # detail call for titles that actually changed since last scan.
            if title_id and last_played_iso:
                old_ts = xbox_cursor.get(title_id)
                if old_ts is None:
                    # First sighting -- seed the baseline, no detail call.
                    # This title becomes a backfill candidate (see
                    # async_run_backfill_pass) unless the sanity re-fetch
                    # above already resolved it this same cycle.
                    xbox_cursor[title_id] = last_played_iso
                elif last_played_iso > old_ts:
                    detail = await utils.fetch_xbox_title_achievement_counts(
                        self.hass,
                        entry,
                        session,
                        xuid,
                        title_id,
                        recent_limit=utils.RECENT_UNLOCKS_LIMIT,
                    )
                    if detail is not None:
                        if target_sensor is not None and detail.get("recent_unlocks"):
                            target_sensor._ingest_recent_unlocks(
                                detail["recent_unlocks"],
                                history=detail.get("all_unlocks"),
                                game_name=name,
                                console=console,
                                platform_label=PLATFORM_CONFIG.get("xbox", {}).get(
                                    "name_suffix", "Xbox"
                                ),
                                hero_art_url=art.get("hero"),
                                game_dominant_color=_dominant_color_for(
                                    target_sensor, name
                                ),
                            )
                        xbox_cursor[title_id] = last_played_iso
                        xbox_done[title_id] = True
                    # else: failed/rate-limited -- cursor untouched, retried next cycle.

            gs_earned = getattr(achievement, "current_gamerscore", 0) or 0
            gs_total = getattr(achievement, "total_gamerscore", 0) or 0
            # Deliberately NOT floored against previous_games (unlike Steam's
            # per-appid loop) -- a floor here can't tell a transient LOW
            # reading apart from a one-time bad HIGH reading, and the latter
            # gets permanently locked in with no path to self-correct (a
            # single bad "earned" value from a stale/mis-associated read
            # would floor every future -- correct -- lower reading back up
            # forever, since achievements can only go up). Trusting each
            # scan's fresh data directly means an occasional single-scan
            # blip self-corrects next cycle instead of freezing wrong
            # forever; whole-list failures are still covered by
            # _scan_platform_safely, and a title missing from this scan
            # entirely is still covered by the "carry forward" loop below.
            previous = previous_games.get(title_id)
            if previous and (
                earned < previous.get("achievements_earned", 0)
                or total < previous.get("achievements_total", 0)
            ):
                # Live-observed: bulk title-history alternates between two
                # stable readings scan to scan (library total flip-flopping
                # by the same fixed amount every few scans). Rather than
                # trusting either the bulk read or the previous value, ask
                # the per-title endpoint -- the same source the total<earned
                # repair above uses -- and only fall back to the bulk read
                # if that call fails. Costs one call per decreased title,
                # and nothing at all on a scan where nothing decreased.
                detail = await utils.fetch_xbox_title_achievement_counts(
                    self.hass, entry, session, xuid, title_id, recent_limit=0
                )
                _LOGGER.debug(
                    "Gaming Status: Xbox title-history data for %s (title_id %s) shows a decrease "
                    "vs previously-recorded %s/%s -> %s/%s this scan -- per-title check says %s",
                    name,
                    title_id,
                    previous.get("achievements_earned", 0),
                    previous.get("achievements_total", 0),
                    earned,
                    total,
                    f"{detail.get('earned')}/{detail.get('total')}"
                    if detail
                    else "unavailable (keeping fresh read)",
                )
                if detail:
                    earned = detail.get("earned", earned)
                    total = detail.get("total", total)
                elif total == 0 and earned > 0 and previous.get("achievements_total"):
                    # Live-observed: bulk title-history intermittently
                    # reports totalAchievements=0 for older titles (mostly
                    # 360/early Xbox One) while currentAchievements is
                    # intact. A zero total with earned > 0 is impossible,
                    # so this is the one floor that can't lock in a wrong
                    # value -- only the previous total is kept, never a
                    # previous earned count.
                    total = previous["achievements_total"]
            games.append(
                {
                    "title": name,
                    "platform": "xbox",
                    "id": title_id,
                    "console": console,
                    "achievements_earned": earned,
                    "achievements_total": total,
                    "gamerscore_earned": gs_earned,
                    "gamerscore_total": gs_total,
                    # Gamerscore-based, not achievement-count-based (unlike
                    # Steam/PSN) -- confirmed live that achievements_total can
                    # undercount a DLC-spanning title (e.g. OUTRIDERS: bulk
                    # title-history reported achievements_total=32 when the real
                    # total across base game + 2 DLC packs is 52, while
                    # gamerscore_total correctly matched the real 1305 total).
                    # Gamerscore appears to be the more completely-aggregated
                    # field for titles like this, so it's the single signal used
                    # here rather than cross-checking the two against each
                    # other (a pattern this module has already been burned by
                    # twice this session -- see the removed 99.9%-cap and
                    # per-title-floor logic above).
                    "percent": _percent(gs_earned, gs_total),
                    "game_cover_art": art.get("grid"),
                    "game_hero_art": art.get("hero"),
                    "game_logo_art": art.get("logo"),
                    "game_icon_art": art.get("icon"),
                    "_activity_ts": last_played_iso,
                }
            )

        # Carry forward any previously-tracked title simply ABSENT from this
        # scan's results entirely -- a large enough title-history response
        # can come back incomplete without tripping any error at all, and a
        # title tracked last cycle doesn't actually vanish from someone's
        # real Xbox library. Carrying it forward unchanged is strictly
        # safer than letting its contribution to the total quietly
        # disappear. (This is distinct from a title that IS present this
        # scan but with a different count -- that case is trusted at face
        # value now, see the comment above where earned/total are
        # finalized.)
        for prev_id, prev_game in previous_games.items():
            if prev_id not in seen_ids:
                games.append(prev_game)

        return {"games": games, "error": fetch_error}

    async def _scan_epic(self, account_id):
        """Epic library from the player's public profile: every game with
        Epic achievement progress, with unlocked/total counts and XP, in one
        request. (Owned games without progress -- and games that don't use
        Epic achievements at all -- aren't on a public profile, and the full
        owned list needs a sign-in, so they're not listed.)

        Unlock history: Epic's summary has no "last unlocked" timestamp, so
        a game's earned count is the activity signal instead. Any game whose
        count differs from the one recorded at its last detail fetch (in
        _activity_cursor["epic"]) gets its individual unlocks fetched and
        fed into the player's Agent sensor history, at most
        EPIC_LIBRARY_DETAIL_BUDGET per scan -- the rest catch up on later
        scans. That includes a first scan, which seeds real history (Epic
        reports true unlock times, and the unlock event only fires for
        recent ones, so old unlocks never notify)."""
        games_raw, fetch_error, display_name = await utils.fetch_epic_library(
            self.hass, account_id
        )
        if fetch_error and not games_raw:
            return {"games": [], "error": fetch_error}

        epic_cursor = self._activity_cursor.setdefault("epic", {})
        target_sensor = _target_sensor(self.hass, self._owner_name, "gsa")
        label = LIBRARY_ONLY_PLATFORM_CONFIG["epic"]["name_suffix"]
        details_left = EPIC_LIBRARY_DETAIL_BUDGET
        games = []
        for item in games_raw:
            sandbox_id = item.get("sandbox_id")
            name = item.get("title") or ""
            if not sandbox_id or not name:
                continue
            if _normalize_game_name(name) in self._excluded_normalized:
                continue
            name = utils._format_game_name_for_display(name)
            earned = int(item.get("earned") or 0)
            total = int(item.get("total") or 0)
            art = await self._async_art_for(name)

            if (
                target_sensor is not None
                and details_left > 0
                and earned > 0
                and epic_cursor.get(sandbox_id) != earned
            ):
                details_left -= 1
                unlocks, _last = await utils.fetch_epic_game_unlocks(
                    self.hass, account_id, sandbox_id
                )
                if unlocks:
                    target_sensor._ingest_recent_unlocks(
                        unlocks[: utils.RECENT_UNLOCKS_LIMIT],
                        history=unlocks,
                        game_name=name,
                        platform_label=label,
                        hero_art_url=art.get("hero"),
                        game_dominant_color=_dominant_color_for(target_sensor, name),
                    )
                    epic_cursor[sandbox_id] = earned
                # else: failed -- cursor untouched, retried next scan.

            games.append(
                {
                    "title": name,
                    "platform": "epic",
                    "id": sandbox_id,
                    "achievements_earned": earned,
                    "achievements_total": total,
                    "xp_earned": int(item.get("xp_earned") or 0),
                    "xp_total": int(item.get("xp_total") or 0),
                    "percent": _percent(earned, total),
                    "game_cover_art": art.get("grid"),
                    "game_hero_art": art.get("hero"),
                    "game_logo_art": art.get("logo"),
                    "game_icon_art": art.get("icon"),
                }
            )
        return {
            "games": games,
            "error": fetch_error,
            "account_id": account_id,
            # The profile's Epic display name -- the player's Epic gamertag.
            "gamertag": display_name,
        }

    async def _scan_gog(self, username):
        """GOG library from the player's public profile: every game GOG has
        a play record for (GOG only records games run through GOG Galaxy),
        with playtime, last session and achievement counts. How many games
        the account owns in all comes along as a count.

        The games list carries only an achievement percentage, so a game's
        counts and unlock history come from its own profile page. That page
        is read for games whose percentage changed since it was last read,
        or that have never been read, at most GOG_LIBRARY_DETAIL_BUDGET per
        scan; the rest catch up on later scans. The counts are remembered in
        _activity_cursor["gog"] ({game_id: {"percent", "earned", "total"}})
        so unchanged games cost nothing. Unlocks go into the player's Agent
        sensor history (GOG reports true unlock times, and the unlock event
        only fires for recent ones, so old unlocks never notify)."""
        library, fetch_error = await utils.fetch_gog_library(self.hass, username)
        if library is None:
            return {"games": [], "error": fetch_error}

        gog_cursor = self._activity_cursor.setdefault("gog", {})
        target_sensor = _target_sensor(self.hass, self._owner_name, "gsa")
        label = LIBRARY_ONLY_PLATFORM_CONFIG["gog"]["name_suffix"]
        details_left = GOG_LIBRARY_DETAIL_BUDGET
        games = []
        for item in library.get("games") or []:
            game_id = item.get("id")
            name = item.get("title") or ""
            if not item.get("played") or not game_id or not name:
                continue
            if _normalize_game_name(name) in self._excluded_normalized:
                continue
            name = utils._format_game_name_for_display(name)
            art = await self._async_art_for(name)
            percent_now = item.get("percent") or 0

            earned = total = None
            percent = None
            if item.get("achievement_support"):
                known = gog_cursor.get(game_id)
                if not isinstance(known, dict):
                    known = None
                if (
                    known is None or known.get("percent") != percent_now
                ) and details_left > 0:
                    details_left -= 1
                    detail = await utils.fetch_gog_game_achievements(
                        self.hass, username, game_id
                    )
                    if detail is not None:
                        if target_sensor is not None and detail["recent_unlocks"]:
                            target_sensor._ingest_recent_unlocks(
                                detail["recent_unlocks"],
                                history=detail.get("all_unlocks"),
                                game_name=name,
                                platform_label=label,
                                hero_art_url=art.get("hero"),
                                game_dominant_color=_dominant_color_for(
                                    target_sensor, name
                                ),
                            )
                        known = {
                            "percent": percent_now,
                            "earned": detail["earned"],
                            "total": detail["total"],
                        }
                        gog_cursor[game_id] = known
                    # else: failed -- cursor untouched, retried next scan.
                if known is not None:
                    earned, total = known.get("earned"), known.get("total")
                    percent = _percent(earned or 0, total)
                elif item.get("percent") is not None:
                    # Counts not read yet: GOG's own (rounded down) figure.
                    percent = float(item["percent"])
            else:
                earned, total, percent = 0, 0, 0.0

            minutes = item.get("playtime_minutes") or 0
            games.append(
                {
                    "title": name,
                    "platform": "gog",
                    "id": game_id,
                    "achievements_earned": earned,
                    "achievements_total": total,
                    "percent": percent,
                    "playtime_hours": round(minutes / 60, 1),
                    "game_cover_art": art.get("grid"),
                    "game_hero_art": art.get("hero"),
                    "game_logo_art": art.get("logo"),
                    "game_icon_art": art.get("icon"),
                    # GOG's true last-played time.
                    "_activity_ts": item.get("last_session"),
                }
            )
        return {
            "games": games,
            "error": fetch_error,
            "account_id": username,
            # GOG shows the username as the profile's name, and it's stored
            # with GOG's own capitalization once the profile is verified.
            "gamertag": username,
            "owned_game_count": library.get("owned_count"),
        }

    async def _scan_ubisoft(self, gsa_source):
        """Ubisoft library from Gaming Status Agent's pushed data -- no
        network calls. The Agent advertises where it publishes in its
        sensor's "Ubisoft Topic" attribute (kept while the PC is offline, so
        the library still shows). Only games with achievement data are
        listed; how many games the account owns comes along as a count.
        Unlock history and events are handled by the Agent sensor itself,
        which receives the same data (see PersistentStatusSensor).

        gsa_source is the player's Agent sensor, or a list of them when they
        play on several computers; the first one advertising a topic is used
        (only the Windows Agent publishes Ubisoft data)."""
        gsa_entity_ids = gsa_sources(gsa_source)
        base = None
        for gsa_entity_id in gsa_entity_ids:
            state = self.hass.states.get(gsa_entity_id)
            base = state.attributes.get(GSA_ATTR_UBISOFT_TOPIC) if state else None
            if ubisoft_feed.valid_base(base):
                break
        if not ubisoft_feed.valid_base(base):
            self._watch_ubisoft_source(gsa_entity_ids)
            return {
                "games": [],
                "error": "No Ubisoft data from Gaming Status Agent -- update the Agent "
                "and tick Ubisoft and 'Send Ubisoft achievements' in its Platforms",
            }
        feed = await ubisoft_feed.async_ensure(self.hass, base)
        if feed is None:
            return {"games": [], "error": "MQTT isn't available"}
        self._watch_ubisoft(base)
        library = feed.library
        if library is None:
            # Retained data usually arrives within a second of subscribing;
            # the feed's signal then refreshes this platform.
            return {
                "games": [],
                "error": "Waiting for Gaming Status Agent's Ubisoft data",
            }

        games = []
        for game in library["games"]:
            name = game["title"]
            if _normalize_game_name(name) in self._excluded_normalized:
                continue
            name = utils._format_game_name_for_display(name)
            earned = game["achievements_earned"]
            total = game["achievements_total"]
            art = await self._async_art_for(name)
            games.append(
                {
                    "title": name,
                    "platform": "ubisoft",
                    "id": game["id"],
                    "achievements_earned": earned,
                    "achievements_total": total or 0,
                    "percent": _percent(earned, total) if total else 0.0,
                    "game_cover_art": art.get("grid"),
                    "game_hero_art": art.get("hero"),
                    "game_logo_art": art.get("logo"),
                    "game_icon_art": art.get("icon"),
                    # Last unlock -- the library card's "Recently Played" sort.
                    "_activity_ts": game["last_unlock"],
                }
            )
        return {
            "games": games,
            "error": None,
            "owned_game_count": library["owned_game_count"],
            # The Ubisoft name set in the Agent's Gamertags menu (Ubisoft
            # Connect's local data has no account name); None from Agents
            # that don't send one.
            "gamertag": library.get("gamertag"),
        }

    def _watch_ubisoft_source(self, gsa_entity_ids):
        if self._unsub_ubisoft_source is not None or self._shut_down:
            return

        # @callback (here and on _on_ubisoft_update): without it Home
        # Assistant runs a plain function listener in a worker thread, where
        # hass.async_create_task raises -- so pushed Ubisoft data never
        # refreshed the library sensors.
        @callback
        def _on_source_change(event):
            new_state = event.data.get("new_state")
            base = (
                new_state.attributes.get(GSA_ATTR_UBISOFT_TOPIC) if new_state else None
            )
            if not ubisoft_feed.valid_base(base) or self._shut_down:
                return
            if self._unsub_ubisoft_source is not None:
                self._unsub_ubisoft_source()
                self._unsub_ubisoft_source = None
            self.hass.async_create_task(self.async_refresh_ubisoft())

        self._unsub_ubisoft_source = async_track_state_change_event(
            self.hass, list(gsa_entity_ids), _on_source_change
        )

    def _watch_ubisoft(self, base):
        if self._ubisoft_base == base or self._shut_down:
            return
        if self._unsub_ubisoft is not None:
            self._unsub_ubisoft()
        self._ubisoft_base = base
        self._unsub_ubisoft = async_dispatcher_connect(
            self.hass, ubisoft_feed.signal_for(base), self._on_ubisoft_update
        )

    @callback
    def _on_ubisoft_update(self):
        if not self._shut_down:
            self.hass.async_create_task(self.async_refresh_ubisoft())

    async def async_refresh_ubisoft(self):
        """Rebuild only the Ubisoft part of the library from the latest pushed
        data, keeping every other platform's last scan as-is -- a Ubisoft
        unlock shouldn't cost a Steam/Xbox/PlayStation rescan. Pushes that
        arrive while one is running are folded into one more pass."""
        source = self._platform_sources.get("ubisoft")
        if not source or self._shut_down:
            return
        if self._ubisoft_refreshing:
            self._ubisoft_refresh_again = True
            return
        self._ubisoft_refreshing = True
        # Counted like a scan, so the art backfill (which shares the
        # SteamGridDB limiter with _scan_ubisoft's art lookups) yields to it.
        running = self.hass.data.setdefault(_SCANS_RUNNING_KEY, [0])
        running[0] += 1
        try:
            while True:
                self._ubisoft_refresh_again = False
                await self._async_refresh_ubisoft_once(source)
                if not self._ubisoft_refresh_again or self._shut_down:
                    break
        finally:
            running[0] -= 1
            self._ubisoft_refreshing = False

    async def _async_refresh_ubisoft_once(self, source):
        if not self.data and self._full_scan_done is not None:
            # The first full scan (nothing stored yet) is still running --
            # typically it's what subscribed to this feed, so the retained
            # data arrives mid-scan. Wait for it rather than starting a
            # second full scan of every platform alongside it, then merge
            # Ubisoft below in case the scan read the feed before this data
            # arrived.
            await self._full_scan_done.wait()
            if self._shut_down:
                return
        if not self.data:
            await self.async_request_refresh()
            return
        ubisoft = await self._scan_platform_safely(
            "ubisoft", self._scan_ubisoft, source, self.data.get("platforms", {})
        )
        if self._shut_down or not self.data:
            return
        # Merged into the data as it is now, not as it was before the await:
        # a full scan that finished meanwhile must not be reverted.
        current = self.data
        errors = current.get("platform_errors")
        errors = errors if isinstance(errors, dict) else {}
        raw_by_platform = {
            platform: {
                "games": summary.get("games") or [],
                "error": errors.get(platform),
                "account_id": summary.get("account_id"),
                "owned_game_count": summary.get("owned_game_count"),
                "gamertag": summary.get("gamertag"),
            }
            for platform, summary in current.get("platforms", {}).items()
            if platform != "ubisoft"
        }
        raw_by_platform["ubisoft"] = ubisoft
        result = _aggregate(self._drop_store_overridden(raw_by_platform))
        # Only Ubisoft was refreshed: keep the last full scan's time, which
        # async_schedule_or_refresh schedules the next full scan from.
        if current.get("last_synced"):
            result["last_synced"] = current["last_synced"]
        # Not async_set_updated_data: that would also reset the scan timer,
        # so frequent Ubisoft unlocks could keep postponing the other
        # platforms' scheduled scans (same approach as the backfill pass).
        self.data = result
        self.async_update_listeners()
        self._schedule_save()

    async def _scan_psn(self, source_entity_id):
        npsso, account_id = utils.resolve_psn_credentials(self.hass, source_entity_id)
        if not npsso or not account_id:
            return {"games": [], "error": "not_configured"}

        titles, fetch_error = await utils.fetch_psn_full_library(
            self.hass, npsso, account_id
        )
        games = []
        target_sensor = _target_sensor(self.hass, self._owner_name, "playstation")
        psn_cursor = self._activity_cursor.setdefault("playstation", {})
        psn_done = self._backfill_done.setdefault("playstation", {})
        # Same "never let a per-title count go backward" floor as Xbox/
        # Steam -- PSN's bulk trophyTitles response has no per-title error
        # signal either, and trophies can only ever accumulate for a real
        # player, so a lower count this scan than last scan is bad/stale
        # data, not a real regression.
        previous_games = {
            g.get("id"): g
            for g in (self.data or {})
            .get("platforms", {})
            .get("playstation", {})
            .get("games", [])
        }
        # Tracked regardless of exclusion, so an excluded title is never
        # carried forward by the "missing title" fallback below.
        seen_ids = set()
        for title in titles:
            name = title.get("trophyTitleName")
            np_comm_id = title.get("npCommunicationId")
            if np_comm_id:
                seen_ids.add(np_comm_id)
            if not name:
                continue
            # PSN's own trophyTitleName metadata literally includes a
            # trophy-list/platform suffix for some titles -- most often
            # older PS3/Vita-era HD remaster/collection trophy sets, e.g.
            # "God of War Trophies", "flOw Trophy Set", or "Gravity Rush
            # PlayStationVita" -- rather than just the game's name. There's
            # no cleaner alternative name field in the API response to use
            # instead, and no real PlayStation title's actual marketing
            # name ends this way, so stripping it is always a display
            # improvement, never a false positive. Done before the
            # exclusion check + Title Overrides below so both work off the
            # clean name, same as a user would expect to reference it.
            for _suffix in (" trophies", " trophy set", " playstationvita"):
                if name.rstrip().lower().endswith(_suffix):
                    stripped = name.rstrip()[: -len(_suffix)].strip()
                    if stripped:
                        name = stripped
                    break
            if _normalize_game_name(name) in self._excluded_normalized:
                continue
            # Apply the user's Title Overrides + display cleanup, matching
            # the real-time "currently playing" pipeline (see the Steam
            # scan's comment above for the full rationale).
            name = utils._format_game_name_for_display(name)
            # Console/platform generation this specific trophy title is for
            # (PS3/PS4/PS5/VITA) -- see _PSN_PLATFORM_LABELS above. Kept as
            # its own field (not appended to `name`) so `title` stays the
            # plain, un-suffixed game name everywhere. Only set when
            # trophyTitlePlatform resolves to EXACTLY one platform -- a
            # cross-buy release (e.g. "PS5,PC" or "PS3,VITA,PS4", one
            # trophy list shared across all of them) isn't a specific
            # console any more than Xbox's devices list was (see the
            # comment in _scan_xbox where that field's console equivalent
            # was removed for the same reason) -- live-confirmed real
            # examples of both single- and multi-platform values in the
            # same library, so this can't be assumed away as rare.
            raw_platforms = [
                p.strip()
                for p in (title.get("trophyTitlePlatform") or "").split(",")
                if p.strip()
            ]
            console = (
                _PSN_PLATFORM_LABELS.get(raw_platforms[0].lower(), raw_platforms[0])
                if len(raw_platforms) == 1
                else None
            )
            earned = title.get("earnedTrophies") or {}
            defined = title.get("definedTrophies") or {}
            earned_counts = {k: int(earned.get(k, 0)) for k in _TIER_KEYS}
            total_counts = {k: int(defined.get(k, 0)) for k in _TIER_KEYS}
            previous = previous_games.get(np_comm_id)
            if previous:
                prev_earned = previous.get("trophies_earned") or {}
                prev_total = previous.get("trophies_total") or {}
                if any(
                    earned_counts[k] < int(prev_earned.get(k, 0)) for k in _TIER_KEYS
                ) or any(
                    total_counts[k] < int(prev_total.get(k, 0)) for k in _TIER_KEYS
                ):
                    _LOGGER.debug(
                        "Gaming Status: PSN trophyTitles data for %s (id %s) looks stale this scan -- "
                        "keeping the higher, last known count per tier",
                        name,
                        np_comm_id,
                    )
                for k in _TIER_KEYS:
                    earned_counts[k] = max(earned_counts[k], int(prev_earned.get(k, 0)))
                    total_counts[k] = max(total_counts[k], int(prev_total.get(k, 0)))
            total_earned = sum(earned_counts.values())
            total_defined = sum(total_counts.values())
            art = await self._async_art_for(name)

            last_updated = title.get("lastUpdatedDateTime")
            # --- Delta-detect new trophy activity via the free,
            # already-fetched lastUpdatedDateTime -- confirmed to
            # specifically track "last trophy earned", not just last
            # played. First sighting of ANY title always just seeds the
            # baseline and never fetches immediately, regardless of
            # total_earned -- otherwise a player with substantial EXISTING
            # trophy history would trigger an expensive per-title fetch for
            # every single one of those titles on the very first scan after
            # enabling this feature, exactly the flood async_run_backfill_
            # pass's pacing exists to prevent. Titles with existing
            # progress get resolved by that paced backfill pass instead;
            # this delta check only fires for genuinely NEW activity since
            # a baseline was already established.
            if np_comm_id and last_updated:
                old_ts = psn_cursor.get(np_comm_id)
                if old_ts is None:
                    psn_cursor[np_comm_id] = last_updated
                elif total_earned > 0 and last_updated > old_ts:
                    detail = await utils.fetch_psn_trophies(
                        self.hass,
                        npsso,
                        account_id,
                        name,
                        title_id=np_comm_id,
                        include_recent_unlocks=True,
                    )
                    # detail.get("recent_unlocks") must also be checked, not
                    # just `detail is not None` -- we already know
                    # total_earned > 0 to have reached this branch at all, so
                    # a "successful" fetch with an empty recent_unlocks here
                    # is almost certainly the same silent mid-fetch failure
                    # async_get_title_trophies_with_progress can produce
                    # (see psn_client.py), not a genuine "nothing new."
                    # Treating it identically to a failed fetch (cursor
                    # untouched) lets the next scan retry instead of
                    # permanently losing this title's new unlock detail.
                    if detail is not None and detail.get("recent_unlocks"):
                        if target_sensor is not None:
                            target_sensor._ingest_recent_unlocks(
                                detail["recent_unlocks"],
                                history=detail.get("all_unlocks"),
                                game_name=name,
                                console=console,
                                platform_label=PLATFORM_CONFIG.get(
                                    "playstation", {}
                                ).get("name_suffix", "PlayStation"),
                                hero_art_url=art.get("hero"),
                                game_dominant_color=_dominant_color_for(
                                    target_sensor, name
                                ),
                            )
                        psn_cursor[np_comm_id] = last_updated
                        psn_done[np_comm_id] = True
                    # else: failed, or succeeded with nothing new found --
                    # cursor untouched, retried next cycle.

            games.append(
                {
                    "title": name,
                    "platform": "playstation",
                    "id": np_comm_id,
                    "console": console,
                    "achievements_earned": total_earned,
                    "achievements_total": total_defined,
                    "trophies_earned": earned_counts,
                    "trophies_total": total_counts,
                    "percent": _percent(total_earned, total_defined),
                    "game_cover_art": art.get("grid"),
                    "game_hero_art": art.get("hero"),
                    "game_logo_art": art.get("logo"),
                    "game_icon_art": art.get("icon"),
                    "_activity_ts": last_updated,
                }
            )

        # Carry forward any previously-tracked title simply ABSENT from this
        # scan's results entirely (not just present with a lower count,
        # which the per-title floor above already handles) -- a large
        # enough trophyTitles response can come back incomplete without
        # tripping any error at all, and a title tracked last cycle doesn't
        # actually vanish from someone's real PSN library. Carrying it
        # forward unchanged is strictly safer than letting its contribution
        # to the total quietly disappear.
        for prev_id, prev_game in previous_games.items():
            if prev_id not in seen_ids:
                games.append(prev_game)

        return {"games": games, "error": fetch_error}

    async def async_run_backfill_pass(self):
        """Independent-timer-driven (see __init__.py's
        _library_backfill_tick), NOT part of the normal scan-interval
        refresh cycle -- never touches _async_update_data/async_refresh/
        async_schedule_or_refresh, and never re-fetches the owned-games/
        title-history/full-library bulk lists (that's _async_update_data's
        own job, gated by the user's configured
        OPT_LIBRARY_SCAN_INTERVAL_HOURS). Only walks this coordinator's own
        already-cached self.data for titles never yet resolved into
        self._backfill_done, and resolves a small budgeted batch of them
        via the same per-title detail calls the delta-detection above
        uses. Steam needs no backfill pass -- it already gets recent_unlocks
        for free on every regular scan.

        Checks self._shut_down between steps: a pass already in flight when
        an options reload replaces this coordinator must stop making API
        calls and must not save over the new coordinator's storage file."""
        if self._shut_down or not self.data:
            return

        resolved_this_pass = 0
        if "xbox" in self._platform_sources:
            resolved_this_pass += await self._backfill_platform(
                "xbox", XBOX_LIBRARY_BACKFILL_BUDGET_PER_CYCLE
            )
        if self._shut_down:
            return
        if "playstation" in self._platform_sources:
            resolved_this_pass += await self._backfill_platform(
                "playstation", PSN_LIBRARY_BACKFILL_BUDGET_PER_CYCLE
            )
        if self._shut_down:
            return

        art_updated = await self._backfill_art(
            XBOX_LIBRARY_ART_BACKFILL_BUDGET_PER_CYCLE
        )
        if self._shut_down:
            return
        if art_updated:
            # Art is display-only (no totals change), so push it straight
            # to the sensors rather than waiting for the next full scan.
            self.async_update_listeners()

        if not resolved_this_pass and not art_updated:
            return

        remaining = sum(
            1
            for platform in ("xbox", "playstation")
            for g in (self.data.get("platforms", {}).get(platform, {}).get("games", []))
            if str(g.get("id")) not in self._backfill_done.get(platform, {})
        )
        if remaining:
            _LOGGER.info(
                "Gaming Status: achievement backfill for %s -- resolved %d titles this pass (%d remaining)",
                self._owner_name,
                resolved_this_pass,
                remaining,
            )
        else:
            total_resolved = sum(len(v) for v in self._backfill_done.values())
            _LOGGER.info(
                "Gaming Status: achievement backfill for %s complete -- %d titles resolved",
                self._owner_name,
                total_resolved,
            )
        self._schedule_save()

    async def _backfill_art(self, budget):
        """Swaps SteamGridDB art in for Xbox titles the scan showed with
        Xbox's own displayImage stand-in (see _async_art_for's native_grid).
        Walks up to `budget` pending titles. Changed games are replaced
        with updated copies in both the Xbox and the summary's combined
        `games` lists, which are rebuilt as new lists -- editing them in
        place would also edit the sensors' current state attributes (same
        objects), so HA would see no change and never publish the new art.
        A title SGDB has no cover for keeps its Xbox one. Stops early on a transient failure (429/timeout) so a rate-
        limited SteamGridDB isn't hammered for the rest of the batch --
        those titles stay pending for the next tick. Returns how many
        titles' art actually changed."""
        # Scans (Steam/PSN still resolve SteamGridDB art inline) and the
        # current-game path get SteamGridDB first: this backlog can always
        # wait a tick, and while it ran alongside a scan -- or straight
        # back into a recent 429 -- a ~4000-title Xbox backfill left a
        # user's Steam/PSN libraries with no artwork.
        if self.hass.data.get(_SCANS_RUNNING_KEY, [0])[0]:
            _LOGGER.debug(
                "Gaming Status: SteamGridDB art backfill for %s skipped -- a library scan is running",
                self._owner_name,
            )
            return 0
        if utils.steamgriddb_recently_rate_limited(self.hass):
            _LOGGER.debug(
                "Gaming Status: SteamGridDB art backfill for %s skipped -- SteamGridDB rate-limited recently",
                self._owner_name,
            )
            return 0

        games = self.data.get("platforms", {}).get("xbox", {}).get("games", [])
        pending = [g for g in games if self._art_needs_lookup(g.get("title"))]
        replaced = {}  # id(original game dict) -> updated copy
        for game in pending[:budget]:
            # Re-checked per title: a pass takes ~75s at full budget, long
            # enough for a scan to start partway through (or for an options
            # reload to replace this coordinator).
            if self._shut_down or self.hass.data.get(_SCANS_RUNNING_KEY, [0])[0]:
                break
            art = await self._async_art_for(game["title"])
            if self._last_art_transient:
                break
            new_game = None
            for asset_type, key in (
                ("grid", "game_cover_art"),
                ("hero", "game_hero_art"),
                ("logo", "game_logo_art"),
                ("icon", "game_icon_art"),
            ):
                if art.get(asset_type) and game.get(key) != art[asset_type]:
                    if new_game is None:
                        new_game = dict(game)
                    new_game[key] = art[asset_type]
            if new_game is not None:
                replaced[id(game)] = new_game
        updated = len(replaced)
        if replaced:
            self.data["platforms"]["xbox"]["games"] = [
                replaced.get(id(g), g) for g in games
            ]
            self.data["games"] = [
                replaced.get(id(g), g) for g in self.data.get("games") or []
            ]
        # Guarded: the "still pending" count is another full pass over up
        # to ~4000 titles, every tick, even with debug logging off.
        if pending and _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Gaming Status: SteamGridDB art backfill for %s -- %d updated, %d still pending",
                self._owner_name,
                updated,
                sum(1 for g in games if self._art_needs_lookup(g.get("title"))),
            )
        return updated

    async def _backfill_platform(self, platform, budget):
        games = self.data.get("platforms", {}).get(platform, {}).get("games", [])
        done = self._backfill_done.setdefault(platform, {})
        cursor = self._activity_cursor.setdefault(platform, {})
        attempts = self._backfill_attempts.setdefault(platform, {})
        pending = [g for g in games if str(g.get("id")) not in done]
        if not pending:
            return 0

        # Titles confirmed to have zero achievements/trophies total, or none
        # earned yet (a later unlock is noticed as new activity), need no
        # detail call at all -- mark them done for free so they don't keep
        # consuming budget or reappearing as "pending" on every future tick.
        # Counted into `resolved` too (not just real API-resolved titles),
        # so a pass that only finds zero-achievement titles still gets its
        # progress saved below rather than silently discarded.
        still_pending = []
        resolved = 0
        for g in pending:
            if not g.get("achievements_total") or not g.get("achievements_earned"):
                done[str(g.get("id"))] = True
                resolved += 1
            else:
                still_pending.append(g)
        pending = still_pending
        if not pending:
            return resolved

        source_entity_id = self._platform_sources.get(platform)
        target_sensor = _target_sensor(self.hass, self._owner_name, platform)

        if platform == "xbox":
            entry, session, xuid = await utils.resolve_xbox_entry_and_session(
                self.hass, source_entity_id
            )
            if not entry or not session or not xuid:
                return resolved
            for game in pending[:budget]:
                if self._shut_down:
                    break
                title_id = str(game["id"])
                detail = await utils.fetch_xbox_title_achievement_counts(
                    self.hass,
                    entry,
                    session,
                    xuid,
                    title_id,
                    recent_limit=utils.RECENT_UNLOCKS_LIMIT,
                )
                if detail is None:
                    # A title stuck here forever would occupy this same slot
                    # in pending[:budget] every future cycle, permanently
                    # starving every other still-pending title queued behind
                    # it. Give up on it (using whatever summary data the
                    # bulk scan already has) once it's failed too many times
                    # in a row, so the pass can actually reach completion.
                    attempts[title_id] = attempts.get(title_id, 0) + 1
                    if attempts[title_id] >= LIBRARY_BACKFILL_MAX_ATTEMPTS:
                        _LOGGER.warning(
                            "Gaming Status: giving up on achievement detail for Xbox title '%s' "
                            "(title_id %s) after %d failed attempts -- keeping its existing "
                            "summary counts without per-achievement unlock detail",
                            game["title"],
                            title_id,
                            attempts[title_id],
                        )
                        done[title_id] = True
                        attempts.pop(title_id, None)
                        resolved += 1
                    continue
                attempts.pop(title_id, None)
                if target_sensor is not None and detail.get("recent_unlocks"):
                    art = await self._async_art_for(game["title"])
                    target_sensor._ingest_recent_unlocks(
                        detail["recent_unlocks"],
                        history=detail.get("all_unlocks"),
                        game_name=game["title"],
                        platform_label=PLATFORM_CONFIG.get("xbox", {}).get(
                            "name_suffix", "Xbox"
                        ),
                        hero_art_url=art.get("hero"),
                        game_dominant_color=_dominant_color_for(
                            target_sensor, game["title"]
                        ),
                    )
                done[title_id] = True
                if game.get("_activity_ts"):
                    cursor[title_id] = game["_activity_ts"]
                resolved += 1

        elif platform == "playstation":
            npsso, account_id = utils.resolve_psn_credentials(
                self.hass, source_entity_id
            )
            if not npsso or not account_id:
                return resolved
            for game in pending[:budget]:
                if self._shut_down:
                    break
                np_comm_id = str(game["id"])
                _LOGGER.debug(
                    "Gaming Status: backfill attempting PlayStation title '%s' "
                    "(id %s), attempt %d",
                    game["title"],
                    np_comm_id,
                    attempts.get(np_comm_id, 0) + 1,
                )
                detail = await utils.fetch_psn_trophies(
                    self.hass,
                    npsso,
                    account_id,
                    game["title"],
                    title_id=np_comm_id,
                    include_recent_unlocks=True,
                )
                if detail is None:
                    # See the matching Xbox comment above -- same head-of-
                    # line-blocking risk applies here.
                    attempts[np_comm_id] = attempts.get(np_comm_id, 0) + 1
                    _LOGGER.debug(
                        "Gaming Status: backfill attempt %d for PlayStation title '%s' "
                        "(id %s) failed -- fetch_psn_trophies returned None",
                        attempts[np_comm_id],
                        game["title"],
                        np_comm_id,
                    )
                    if attempts[np_comm_id] >= LIBRARY_BACKFILL_MAX_ATTEMPTS:
                        _LOGGER.warning(
                            "Gaming Status: giving up on trophy detail for PlayStation title '%s' "
                            "(id %s) after %d failed attempts -- keeping its existing summary "
                            "counts without per-trophy unlock detail",
                            game["title"],
                            np_comm_id,
                            attempts[np_comm_id],
                        )
                        done[np_comm_id] = True
                        attempts.pop(np_comm_id, None)
                        resolved += 1
                    continue
                # Unlike a fully-failed fetch (detail is None, handled
                # above), `detail` can succeed with a legitimately empty
                # recent_unlocks -- a title can have achievements_total > 0
                # but zero actually earned, in which case there's nothing to
                # list and that's correct, not a bug. Only treat an empty
                # result as suspicious (and thus retry it) when this SAME
                # fetch's own reliable summary half says trophies genuinely
                # ARE earned -- that combination (earned > 0, recent_unlocks
                # empty) is the exact silent mid-fetch failure
                # async_get_title_trophies_with_progress can produce (see
                # psn_client.py), not a real "nothing to find."
                total_earned_in_detail = sum((detail.get("earned") or {}).values())
                if total_earned_in_detail > 0 and not detail.get("recent_unlocks"):
                    attempts[np_comm_id] = attempts.get(np_comm_id, 0) + 1
                    _LOGGER.debug(
                        "Gaming Status: backfill attempt %d for PlayStation title '%s' "
                        "(id %s) came back with %d earned trophies but an empty "
                        "recent_unlocks -- treating as a retry-worthy silent failure",
                        attempts[np_comm_id],
                        game["title"],
                        np_comm_id,
                        total_earned_in_detail,
                    )
                    if attempts[np_comm_id] >= LIBRARY_BACKFILL_MAX_ATTEMPTS:
                        _LOGGER.warning(
                            "Gaming Status: giving up on trophy detail for PlayStation title '%s' "
                            "(id %s) after %d failed attempts -- keeping its existing summary "
                            "counts without per-trophy unlock detail",
                            game["title"],
                            np_comm_id,
                            attempts[np_comm_id],
                        )
                        done[np_comm_id] = True
                        attempts.pop(np_comm_id, None)
                        resolved += 1
                    continue
                attempts.pop(np_comm_id, None)
                _LOGGER.debug(
                    "Gaming Status: backfill resolved PlayStation title '%s' "
                    "(id %s) -- %d recent unlocks",
                    game["title"],
                    np_comm_id,
                    len(detail.get("recent_unlocks") or []),
                )
                if target_sensor is not None and detail.get("recent_unlocks"):
                    art = await self._async_art_for(game["title"])
                    label = PLATFORM_CONFIG.get("playstation", {}).get(
                        "name_suffix", "PlayStation"
                    )
                    # A PS4 and a PS5 version can have the same trophies, so
                    # the play history needs the console. The sensor's own
                    # list doesn't get it here: its live checks don't know
                    # the console, and would add the same trophies again.
                    target_sensor._archive_unlocks(
                        detail.get("all_unlocks"),
                        game["title"],
                        game.get("console"),
                        label,
                    )
                    target_sensor._ingest_recent_unlocks(
                        detail["recent_unlocks"],
                        game_name=game["title"],
                        platform_label=label,
                        hero_art_url=art.get("hero"),
                        game_dominant_color=_dominant_color_for(
                            target_sensor, game["title"]
                        ),
                    )
                done[np_comm_id] = True
                if game.get("_activity_ts"):
                    cursor[np_comm_id] = game["_activity_ts"]
                resolved += 1

        return resolved


def has_pending_library_backfill(coordinator) -> bool:
    """Pure, cheap (no I/O) check used by __init__.py's independent
    backfill timer to skip a coordinator entirely once every Xbox/
    PlayStation title it knows about has been resolved."""
    if not coordinator.data:
        return False
    for platform in ("xbox", "playstation"):
        games = coordinator.data.get("platforms", {}).get(platform, {}).get("games", [])
        done = coordinator._backfill_done.get(platform, {})
        if any(str(g.get("id")) not in done for g in games):
            return True
    xbox_games = coordinator.data.get("platforms", {}).get("xbox", {}).get("games", [])
    return any(coordinator._art_needs_lookup(g.get("title")) for g in xbox_games)


def _with_summary_games(data):
    """Stored library data with the summary's "games" list rebuilt from the
    per-platform lists it's left out of on disk (see _store_payload): the
    same games, in the same order, as _aggregate built it. Data saved before
    that (which still has the list) is returned unchanged."""
    if not isinstance(data, dict) or "games" in data:
        return data
    platforms = data.get("platforms")
    if not isinstance(platforms, dict):
        return data
    return {
        **data,
        "games": [
            game
            for summary in platforms.values()
            if isinstance(summary, dict)
            for game in summary.get("games") or []
        ],
    }


def _aggregate(raw_by_platform):
    """Pure function (no I/O) -- turns the per-platform raw scan results
    into the summary + per-platform shapes the two new sensors read
    directly."""
    all_games = []
    tracked_platforms = []
    platform_errors = {}
    platform_summaries = {}

    for platform, raw in raw_by_platform.items():
        games = raw.get("games") or []
        tracked_platforms.append(platform)
        if raw.get("error"):
            platform_errors[platform] = utils.redact_account_ids(raw["error"])

        summary = {
            # dict.get(key, default) only substitutes the default when the
            # KEY is absent -- a present achievements_earned/total value of
            # None (a Steam game with achievement data confirmed
            # unavailable for a non-owner account, see _scan_steam) would
            # otherwise pass straight through and crash sum(). `or 0`
            # collapses both "key absent" and "key present but None" to a
            # 0 contribution.
            "achievements_earned": sum(
                (g.get("achievements_earned") or 0) for g in games
            ),
            "achievements_total": sum(
                (g.get("achievements_total") or 0) for g in games
            ),
            "game_count": len(games),
            "games": games,
        }
        if raw.get("account_id"):
            # Persisted only (not a sensor attribute) -- lets the next scan
            # tell whether the stored games belong to the same account.
            summary["account_id"] = raw["account_id"]
        if raw.get("gamertag"):
            # Epic/GOG/Ubisoft account name: exposed on the library sensor
            # and read by the player's Agent and master sensors (see
            # device.library_gamertag).
            summary["gamertag"] = raw["gamertag"]
        if platform == "steam":
            summary["playtime_hours"] = round(
                sum(g.get("playtime_hours", 0) for g in games), 1
            )
        elif platform == "xbox":
            summary["gamerscore_earned"] = sum(
                g.get("gamerscore_earned", 0) for g in games
            )
            summary["gamerscore_total"] = sum(
                g.get("gamerscore_total", 0) for g in games
            )
        elif platform == "epic":
            summary["xp_earned"] = sum(g.get("xp_earned", 0) for g in games)
            summary["xp_total"] = sum(g.get("xp_total", 0) for g in games)
        elif platform == "ubisoft":
            summary["owned_game_count"] = raw.get("owned_game_count")
        elif platform == "gog":
            summary["playtime_hours"] = round(
                sum(g.get("playtime_hours", 0) for g in games), 1
            )
            summary["owned_game_count"] = raw.get("owned_game_count")
        elif platform == "playstation":
            summary["trophies_earned"] = {
                k: sum(g.get("trophies_earned", {}).get(k, 0) for g in games)
                for k in _TIER_KEYS
            }
            summary["trophies_total"] = {
                k: sum(g.get("trophies_total", {}).get(k, 0) for g in games)
                for k in _TIER_KEYS
            }
        platform_summaries[platform] = summary
        all_games.extend(games)

    # Excludes (rather than coerces to 0) games with unknown percent -- a
    # restricted non-owner Steam game shouldn't silently deflate everyone
    # else's average_completion_percent.
    percents = [p for p in (g.get("percent") for g in all_games) if p is not None]

    return {
        "total_achievements_earned": sum(
            (g.get("achievements_earned") or 0) for g in all_games
        ),
        "total_achievements_possible": sum(
            (g.get("achievements_total") or 0) for g in all_games
        ),
        # How many games across every platform have achievement data
        # confirmed unavailable (a restricted Steam account) rather than
        # genuinely zero -- lets the frontend show "N games unavailable"
        # context instead of silently under-reporting totals.
        "achievements_unknown_count": sum(
            1 for g in all_games if g.get("achievements_earned") is None
        ),
        "total_gamerscore": sum(
            g.get("gamerscore_earned", 0)
            for g in all_games
            if g.get("platform") == "xbox"
        ),
        "total_platinum_trophies": sum(
            g.get("trophies_earned", {}).get("platinum", 0)
            for g in all_games
            if g.get("platform") == "playstation"
        ),
        "average_completion_percent": round(sum(percents) / len(percents), 1)
        if percents
        else None,
        "game_count": len(all_games),
        "tracked_platforms": tracked_platforms,
        "last_sync_success": not platform_errors,
        # A bare None here renders as the literal word "Unknown" in HA's
        # frontend attribute list, which reads as broken/missing data --
        # "None" is the honest no-errors value.
        "platform_errors": platform_errors or "None",
        "games": all_games,
        "platforms": platform_summaries,
        "last_synced": dt_util.now().isoformat(),
    }
