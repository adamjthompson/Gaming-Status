"""
Utilities for Gaming Status
"""

import contextlib
import hashlib
import ipaddress
import logging
import os
import re
import socket
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from dateutil import parser
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.helpers.aiohttp_client import (
    SERVER_SOFTWARE,
    async_get_clientsession,
)
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from yarl import URL

from .const import DOMAIN
from .platform_exceptions import ApiError, AuthError
from .rate_limiter import parse_retry_after

_LOGGER = logging.getLogger(__name__)

# Initialize empty globals (Populated securely by setup)
GAME_TITLE_OVERRIDES = {}
GAME_COLOR_OVERRIDES = {}
RATING_OVERRIDES = {}
TITLE_CLEANUPS = []
COMPILED_TITLE_CLEANUPS = []
STEAMGRIDDB_API_KEY = None

# Native platform achievement/trophy/rating enrichment (current game only --
# see steam_client.py/psn_client.py). Two independent opt-in flags, off by
# default -- see const.py's OPT_ENABLE_NATIVE_RATINGS/OPT_ENABLE_ACHIEVEMENT_TRACKING
# for why these are split rather than one combined toggle.
ENABLE_NATIVE_RATINGS = False
ENABLE_ACHIEVEMENT_TRACKING = False
ACHIEVEMENT_RECHECK_SECONDS = 900

# Static per-game data that never needs re-fetching once known -- unlike
# earned/total achievement *counts* (which the caller re-fetches on its own
# recheck interval, since those genuinely change), a game's total-achievement
# count and PSN title_id/np_communication_id resolution are effectively
# permanent, so they're cached forever (LRU-capped) rather than time-limited
# like RATING_CACHE.
STEAM_SCHEMA_CACHE = OrderedDict()
PSN_TITLE_ID_CACHE = (
    OrderedDict()
)  # normalized_game_name -> title_id, rare-fallback-path only
# normalized_game_name -> Epic sandboxId, learned from the player's profile
# (or the Agent's "Epic Sandbox ID" attribute). Same forever-LRU reasoning.
EPIC_SANDBOX_CACHE = OrderedDict()
# normalized_game_name -> GOG product id, learned from the player's games
# list (or the Agent's "GOG Game ID" attribute). Same forever-LRU reasoning.
GOG_GAME_ID_CACHE = OrderedDict()
MAX_ENRICHMENT_CACHE_SIZE = 500
# appid -> (achievement total, time.monotonic() when fetched): just the
# total, for the library scan's restricted (non-owner) Steam accounts, which
# need nothing else but ask for every owned game on every scan. A library
# bigger than STEAM_SCHEMA_CACHE would otherwise cycle through it and
# re-fetch every game's schema each scan. Integers only, so it can hold far
# more games; refreshed daily so new DLC achievements still show up.
STEAM_SCHEMA_TOTALS = OrderedDict()
MAX_STEAM_SCHEMA_TOTALS = 20_000
STEAM_SCHEMA_TOTAL_TTL_SECONDS = 24 * 3600

# Cache Settings
USE_LOCAL_CACHE = True
ENABLE_VIBRANT_COLOR = True
CACHE_MAX_FILES = 200
CACHE_MAX_DAYS = 30

# The New Custom Image Maps
CUSTOM_GRID_MAP = {}
CUSTOM_HERO_MAP = {}
CUSTOM_LOGO_MAP = {}
CUSTOM_ICON_MAP = {}

# Size-capped LRU Cache to prevent unbounded memory growth
ASSET_URL_CACHE = OrderedDict()
MAX_CACHE_SIZE = 500
_MISSING_KEY_WARNED = False
_KEY_PROBLEM_WARNED = False


def _warn_steamgriddb_key_problem_once(status):
    """A 401/403/429 from SteamGridDB otherwise looks identical to "no art
    for this title" -- warn once (same one-shot shape as
    _MISSING_KEY_WARNED above) so a revoked/rate-limited key doesn't look
    like a silent, permanent lack of artwork. 401/403 and 429 are worded
    separately: the old shared "invalid, revoked, or rate-limited" message
    sent a user with a bad key chasing rate limits."""
    global _KEY_PROBLEM_WARNED
    if _KEY_PROBLEM_WARNED:
        return
    if status in (401, 403):
        _LOGGER.warning(
            "[Gaming Status] SteamGridDB rejected the configured API key (HTTP %s) "
            "-- artwork lookups are paused until the key is updated in Gaming "
            "Status's Advanced Settings.",
            status,
        )
        _KEY_PROBLEM_WARNED = True
    elif status == 429:
        _LOGGER.warning(
            "[Gaming Status] SteamGridDB is rate-limiting requests (HTTP 429) -- "
            "artwork lookups will back off and retry automatically."
        )
        _KEY_PROBLEM_WARNED = True


def _note_steamgriddb_error(hass, limiter, resp):
    """Every non-200 SteamGridDB response goes through here. Besides the
    one-shot warning, a 429 now backs off EVERY SteamGridDB caller at once
    -- the current-game path, Steam/PSN library scans and the Xbox art
    backfill all share this one limiter -- the same notify_rate_limited
    handling steam_client/psn_client already give their own limiters.
    Without it, a ~4000-title Xbox art backfill kept firing into an
    active 429 and starved other players' Steam/PSN scans of artwork."""
    from .const import STEAMGRIDDB_DEFAULT_RETRY_AFTER_SECONDS

    _warn_steamgriddb_key_problem_once(resp.status)
    if resp.status in (401, 403):
        _reject_steamgriddb_key(hass, resp.status)
        return
    if resp.status != 429:
        return
    retry_after = parse_retry_after(resp.headers.get("Retry-After"))
    limiter.notify_rate_limited(retry_after or STEAMGRIDDB_DEFAULT_RETRY_AFTER_SECONDS)
    hass.data["gaming_status_sgdb_last_429"] = time.monotonic()


# The exact key string SteamGridDB last answered 401/403 for. Every call
# with that key will fail identically, so SteamGridDB isn't called again
# until the key changes (Advanced Settings save -> entry reload ->
# set_steamgriddb_api_key) or HA restarts. Kept as the key itself rather
# than a bool so a corrected key resumes immediately with no extra reset.
_REJECTED_STEAMGRIDDB_KEY = None
_STEAMGRIDDB_KEY_ISSUE_ID = "steamgriddb_key_rejected"


def steamgriddb_key_usable():
    """True if a SteamGridDB key is configured and hasn't been rejected."""
    return bool(STEAMGRIDDB_API_KEY) and (
        STEAMGRIDDB_API_KEY != _REJECTED_STEAMGRIDDB_KEY
    )


def _reject_steamgriddb_key(hass, status):
    """Stops SteamGridDB calls for the current key and raises a Repairs
    issue -- a once-per-restart log line alone left a user with a bad key
    and no Steam/PlayStation artwork, with nothing visible in the UI."""
    from homeassistant.helpers import issue_registry as ir

    from .const import DOMAIN

    global _REJECTED_STEAMGRIDDB_KEY
    if _REJECTED_STEAMGRIDDB_KEY == STEAMGRIDDB_API_KEY:
        return
    _REJECTED_STEAMGRIDDB_KEY = STEAMGRIDDB_API_KEY
    ir.async_create_issue(
        hass,
        DOMAIN,
        _STEAMGRIDDB_KEY_ISSUE_ID,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=_STEAMGRIDDB_KEY_ISSUE_ID,
        translation_placeholders={"status": str(status)},
        learn_more_url="https://www.steamgriddb.com/profile/preferences/api",
    )


def set_steamgriddb_api_key(hass, key):
    """Applies the configured key (stripped -- a pasted trailing space is
    an easy way to get a 401) and clears the Repairs issue once the key no
    longer matches the rejected one."""
    from homeassistant.helpers import issue_registry as ir

    from .const import DOMAIN

    global STEAMGRIDDB_API_KEY
    STEAMGRIDDB_API_KEY = (key or "").strip()
    if STEAMGRIDDB_API_KEY != _REJECTED_STEAMGRIDDB_KEY:
        ir.async_delete_issue(hass, DOMAIN, _STEAMGRIDDB_KEY_ISSUE_ID)


def steamgriddb_recently_rate_limited(hass):
    """True within STEAMGRIDDB_BACKFILL_COOLDOWN_SECONDS of the last 429 --
    lets the (deferrable) Xbox art backfill sit out well past the server's
    own Retry-After, leaving the recovered budget to scans and the
    current-game path first."""
    from .const import STEAMGRIDDB_BACKFILL_COOLDOWN_SECONDS

    last = hass.data.get("gaming_status_sgdb_last_429")
    return last is not None and (
        time.monotonic() - last < STEAMGRIDDB_BACKFILL_COOLDOWN_SECONDS
    )


# A "SteamGridDB has no art for this title" result is cached too (like any
# other result), but isn't trusted forever -- SGDB's catalog grows over
# time, so it's re-checked after ASSET_NOT_FOUND_RECHECK_SECONDS instead of
# re-querying on every single fetch (the previous behavior) or sticking
# forever (which would miss art added to SGDB later).
_ASSET_NOT_FOUND_CHECKED_AT: dict = {}
# Original remote (SteamGridDB / override) URL for each asset that was
# downloaded to the local cache, keyed like ASSET_URL_CACHE. Lets cloud
# webhooks such as Discord fall back to a publicly reachable image when Home
# Assistant has no external domain to serve the local copy from.
_ASSET_REMOTE_URLS: dict = {}
ASSET_NOT_FOUND_RECHECK_SECONDS = 86400  # 24 hours
ASSET_FAILED_RECHECK_SECONDS = 900  # 15 minutes, after an error

# The same for each saved file, {"/local/...": address}, kept across restarts:
# the artwork of games played earlier is found on disk, not looked up again,
# and friends can only get it from its source.
ART_SOURCES: OrderedDict = OrderedDict()
MAX_ART_SOURCES = 5000
_ART_SOURCES_SAVE_DELAY = 60


def art_sources_store(hass) -> Store:
    return Store(hass, 1, f"{DOMAIN}.art_sources")


async def async_load_art_sources(hass) -> None:
    """Read them once, before the sensors look for artwork."""
    if "gaming_status_art_sources" in hass.data:
        return
    store = hass.data["gaming_status_art_sources"] = art_sources_store(hass)
    try:
        saved = await store.async_load()
    except Exception:
        _LOGGER.warning("Gaming Status: couldn't read artwork sources", exc_info=True)
        return
    for path, source in (saved if isinstance(saved, dict) else {}).items():
        ART_SOURCES.setdefault(path, source)


async def async_forget_art_sources(hass) -> None:
    """Gaming Status is being removed."""
    ART_SOURCES.clear()
    store = hass.data.pop("gaming_status_art_sources", None) or art_sources_store(hass)
    await store.async_remove()


def _remember_art_sources(hass, urls: dict, sources: dict) -> None:
    changed = False
    for asset, source in sources.items():
        path = str(urls.get(asset) or "").split("?", 1)[0]
        if not path.startswith("/local/"):
            continue
        changed = changed or ART_SOURCES.get(path) != source
        ART_SOURCES[path] = source
        ART_SOURCES.move_to_end(path)
    while len(ART_SOURCES) > MAX_ART_SOURCES:
        ART_SOURCES.popitem(last=False)
    store = hass.data.get("gaming_status_art_sources")
    if changed and store is not None:
        store.async_delay_save(lambda: dict(ART_SOURCES), _ART_SOURCES_SAVE_DELAY)


# Content-rating cache: a confirmed rating is immutable and cached forever
# (just the LRU size cap below), by game. A platform that has no rating for a
# game is remembered as (game, platform), so it doesn't hide a rating another
# platform has, and only for RATING_RECHECK_SECONDS, since one can be added
# later. A lookup that failed isn't remembered at all.
RATING_CACHE = OrderedDict()
MAX_RATING_CACHE_SIZE = 500
RATING_RECHECK_SECONDS = 86400  # 24 hours
RATING_RETRY_SECONDS = 300  # 5 minutes, after a lookup that failed

# Throttle for the image cache retention sweep -- it used to fire on every
# single cache-miss (a new game entering ASSET_URL_CACHE); this caps it to
# once per interval regardless of how many games enter the cache in between.
_LAST_CACHE_CLEANUP_AT = 0.0
CACHE_CLEANUP_MIN_INTERVAL_SECONDS = 300  # 5 minutes

# Display label for a manually-overridden age floor (RATING_OVERRIDES).
AGE_FLOOR_LABELS = {
    0: "Everyone",
    10: "Everyone 10+",
    13: "Teen",
    17: "Mature",
    18: "Adults Only",
}


# Title Cleanups patterns are user-authored and run synchronously, uncapped,
# on every observed game title in the real-time tracking hot path -- these
# two guards catch the obvious ways a pattern could hang that hot path
# (Python's re module has no built-in per-call timeout). Not foolproof, but
# closes the common cases at negligible cost for the overwhelming majority
# of normal, safe patterns.
MAX_TITLE_CLEANUP_PATTERN_LENGTH = 200
# A group containing a quantifier, itself immediately followed by another
# quantifier -- the classic catastrophic-backtracking shape, e.g. "(a+)+",
# "(a*)*", "(a+){2,}".
_CATASTROPHIC_BACKTRACKING_RE = re.compile(r"\([^()]*[+*][^()]*\)[+*{]")

# Account identifiers that platform error text can quote (httpx/aiohttp
# errors include the request URL): Xbox XUIDs, PSN account ids, SteamID64s.
_ACCOUNT_IDS_IN_TEXT = (
    (re.compile(r"(xuids?\()[\d,]+"), r"\1***"),
    (re.compile(r"(/users/)\d+"), r"\1***"),
    # PSN's own trophy-list errors name the account by its numeric id.
    (re.compile(r"(PSN account )\d+"), r"\1***"),
    (re.compile(r"(account ID ')\d+"), r"\1***"),
    (re.compile(r"(?<!\d)7656119\d{10}(?!\d)"), "***"),
    # GOG usernames inside profile URLs carried by transport errors.
    (re.compile(r"(gog\.com/u/)[^/?#\s'\"]+"), r"\1***"),
)


def redact_account_ids(text):
    """Error text with account identifiers blanked out. Library scan errors
    are kept in the library sensors' platform_errors attribute, which every
    Home Assistant user (and the recorder) can see; the ids add nothing to
    what went wrong."""
    if not isinstance(text, str):
        return text
    for pattern, repl in _ACCOUNT_IDS_IN_TEXT:
        text = pattern.sub(repl, text)
    return text


def compile_title_cleanups():
    """Pre-compile regex patterns for performance."""
    global COMPILED_TITLE_CLEANUPS
    compiled = []
    for pattern in TITLE_CLEANUPS:
        if len(pattern) > MAX_TITLE_CLEANUP_PATTERN_LENGTH:
            _LOGGER.warning(
                "Skipping Title Cleanups pattern over %d characters: %r",
                MAX_TITLE_CLEANUP_PATTERN_LENGTH,
                pattern,
            )
            continue
        if _CATASTROPHIC_BACKTRACKING_RE.search(pattern):
            _LOGGER.warning(
                "Skipping Title Cleanups pattern with a nested-quantifier "
                "shape known to cause catastrophic regex backtracking "
                '(e.g. "(a+)+"): %r',
                pattern,
            )
            continue
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as err:
            _LOGGER.warning(
                "Skipping invalid Title Cleanups pattern %r: %s", pattern, err
            )
    COMPILED_TITLE_CLEANUPS = compiled


_IS_RASPBERRY_PI: bool | None = None


async def is_raspberry_pi(hass) -> bool:
    """Whether this HA install is running on a Raspberry Pi -- true for the
    life of the process, so checked (via a blocking sysfs read, hence the
    executor job) only once and cached, instead of on every config-flow
    render/integration setup that wants to know."""
    global _IS_RASPBERRY_PI
    if _IS_RASPBERRY_PI is None:

        def _check_is_pi():
            try:
                with Path("/sys/firmware/devicetree/base/model").open() as f:
                    return "Raspberry Pi" in f.read()
            except OSError:
                return False

        _IS_RASPBERRY_PI = await hass.async_add_executor_job(_check_is_pi)
    return _IS_RASPBERRY_PI


# Hero art is shown full size only on a few cards; most use it as a blurred
# row background, where a 4K PNG (several MB) looks the same as a small JPEG.
# So each locally cached hero gets <name>_hero_thumb.jpg next to it, which
# Gaming Status Cards uses for those backgrounds (falling back to the full
# image if the thumbnail is missing).
HERO_THUMB_WIDTH = 850
HERO_THUMB_SUFFIX = "_thumb.jpg"


# 8K is 33 million pixels. A small file can hold far more, and opening it
# takes about 4 bytes of memory for each.
MAX_IMAGE_PIXELS = 40_000_000


def _check_dimensions(img) -> None:
    """Refuse an image that's too large, before its pixels are read."""
    width, height = img.size
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError(f"{width} x {height} is too large")


def hero_thumb_path(hero_path: Path) -> Path:
    """<name>_hero.<ext> -> <name>_hero_thumb.jpg"""
    return hero_path.with_name(f"{hero_path.stem}{HERO_THUMB_SUFFIX}")


def _is_hero_thumb(path: Path) -> bool:
    return path.name.endswith(f"_hero{HERO_THUMB_SUFFIX}")


def write_hero_thumb(hero_path: Path) -> None:
    """Write (or refresh) a hero's small JPEG copy. Blocking: run it in an
    executor. Never raises; the cards fall back to the full image."""
    thumb = hero_thumb_path(hero_path)
    tmp = thumb.with_name(thumb.name + ".tmp")
    try:
        if thumb.exists() and thumb.stat().st_mtime >= hero_path.stat().st_mtime:
            return
        from PIL import Image

        with Image.open(hero_path) as img:
            _check_dimensions(img)
            # draft() lets JPEG decode at a reduced size straight away.
            img.draft("RGB", (HERO_THUMB_WIDTH, HERO_THUMB_WIDTH))
            small = img.convert("RGB")
        if small.width > HERO_THUMB_WIDTH:
            small.thumbnail((HERO_THUMB_WIDTH, HERO_THUMB_WIDTH * 4))
        small.save(tmp, "JPEG", quality=75, optimize=True)
        tmp.replace(thumb)
    except Exception as e:
        _LOGGER.debug("Could not write a thumbnail for %s: %s", hero_path.name, e)
        with contextlib.suppress(OSError):
            tmp.unlink()


def _clean_image_cache(cache_dir_path: Path):
    """Enforce user retention policies based on age and total file count.

    Hero thumbnails don't count as files of their own: each is removed along
    with its hero, and one whose hero is gone is removed too."""
    if not cache_dir_path.exists():
        return

    all_files = [f for f in cache_dir_path.iterdir() if f.is_file()]
    files = [f for f in all_files if not _is_hero_thumb(f)]
    names = {f.name for f in files}
    for thumb in [f for f in all_files if _is_hero_thumb(f)]:
        hero_stem = thumb.name[: -len(HERO_THUMB_SUFFIX)]
        if not any(n.startswith(hero_stem + ".") for n in names):
            with contextlib.suppress(OSError):
                thumb.unlink()
    if not files:
        return

    def _unlink_with_thumb(f: Path) -> None:
        f.unlink()
        if f.stem.endswith("_hero"):
            with contextlib.suppress(OSError):
                hero_thumb_path(f).unlink()

    now = time.time()

    # 1. Prune by Age (if feature is enabled)
    if CACHE_MAX_DAYS > 0:
        max_age_seconds = CACHE_MAX_DAYS * 86400
        for f in files[:]:  # Iterate over a copy of the list
            try:
                file_age = now - f.stat().st_mtime
                if file_age > max_age_seconds:
                    _unlink_with_thumb(f)
                    files.remove(f)
            except OSError as e:
                _LOGGER.error(
                    "Gaming Status failed to delete aged image %s: %s", f.name, e
                )

    # 2. Prune by File Count (if feature is enabled)
    if CACHE_MAX_FILES > 0 and len(files) > CACHE_MAX_FILES:
        # Sort files by modification time, oldest first
        files.sort(key=lambda x: x.stat().st_mtime)
        files_to_delete = files[:-CACHE_MAX_FILES]

        for f in files_to_delete:
            try:
                _unlink_with_thumb(f)
            except OSError as e:
                _LOGGER.error(
                    "Gaming Status failed to delete excess image %s: %s", f.name, e
                )


_LOCAL_CACHE_URL_MARKER = "/local/gaming_status_cache/"


def _local_cache_files_exist(entry: dict, cache_dir: Path) -> bool:
    """Return False if any locally-cached URL in a cache entry points at a
    file that no longer exists (e.g. pruned by _clean_image_cache).

    Surviving files are touched (at most daily) so age-based cleanup only
    reclaims art for games that haven't been served recently, not ones
    still being played.
    """
    for url in entry.values():
        if not url or _LOCAL_CACHE_URL_MARKER not in url:
            continue
        name = url.split(_LOCAL_CACHE_URL_MARKER, 1)[1].split("?", 1)[0]
        path = cache_dir / Path(name).name
        if not path.is_file():
            return False
        # Throttled to once a day: this runs on every cache hit and every
        # 30s artwork check, and only needs to keep files under the
        # cache_max_days age limit.
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > 86400:
                os.utime(path, None)
    return True


async def fetch_game_assets(hass, game_name):
    """
    Fetch Grid, Hero, Logo, and Icon.
    Prioritizes local custom overrides, then Memory Cache, then SteamGridDB.
    Custom overrides are downloaded to the local cache if they are external URLs.
    """
    import asyncio

    global _MISSING_KEY_WARNED

    assets = {"grid": None, "hero": None, "logo": None, "icon": None}

    if not game_name:
        return assets

    # Canonical key for caching/locking/override lookups/filenames, so
    # punctuation differences (commas, colons, dashes) never cause a miss.
    # The SteamGridDB search query below intentionally keeps the real title.
    cache_key = _normalize_game_name(game_name)

    # 0. Check Memory Cache BEFORE touching the disk or creating sessions!
    if cache_key in ASSET_URL_CACHE:
        not_found_at = _ASSET_NOT_FOUND_CHECKED_AT.get(cache_key)
        is_stale = (
            not_found_at is not None
            and (time.time() - not_found_at) > ASSET_NOT_FOUND_RECHECK_SECONDS
        )
        cached = ASSET_URL_CACHE[cache_key]
        if not is_stale and await hass.async_add_executor_job(
            _local_cache_files_exist,
            cached,
            Path(hass.config.path("www/gaming_status_cache")),
        ):
            ASSET_URL_CACHE.move_to_end(cache_key)
            return cached
        if not is_stale:
            # Files behind the cached URLs were removed (cache cleanup or by
            # hand) -- drop the stale entry and re-fetch so they're restored.
            _LOGGER.debug(
                "Cached artwork files missing for %s; re-downloading", game_name
            )
            ASSET_URL_CACHE.pop(cache_key, None)
            _ASSET_NOT_FOUND_CHECKED_AT.pop(cache_key, None)
            _ASSET_REMOTE_URLS.pop(cache_key, None)

    # --- THE MEMORY LOCK ---
    # Prevent race conditions by making simultaneous requests wait
    if "gaming_status_locks" not in hass.data:
        hass.data["gaming_status_locks"] = {}

    if cache_key in hass.data["gaming_status_locks"]:
        # Another sensor is currently downloading this game! Wait for it to finish.
        await hass.data["gaming_status_locks"][cache_key].wait()
        # The first downloader should have populated the cache, grab it and return!
        if cache_key in ASSET_URL_CACHE:
            ASSET_URL_CACHE.move_to_end(cache_key)
            return ASSET_URL_CACHE[cache_key]
        return assets

    # Lock the game while we download it
    lock = asyncio.Event()
    hass.data["gaming_status_locks"][cache_key] = lock

    try:
        # 1. Setup Session and Cache Directory early
        session = async_get_clientsession(hass)
        cache_dir = Path(hass.config.path("www/gaming_status_cache"))

        # Locally-cached art is served as a same-origin relative path so the
        # dashboard never loads it cross-origin from the external (e.g. Nabu
        # Casa) URL. Webhook consumers convert it via _make_external_url.
        base_url = ""
        write_failed = False
        remote_sources = {}

        def _ensure_dir():
            if not cache_dir.exists():
                cache_dir.mkdir(parents=True, exist_ok=True)

        if USE_LOCAL_CACHE:
            await hass.async_add_executor_job(_ensure_dir)

        # 2. Check Custom UI Overrides & Ensure Local Cache
        search_name = cache_key
        override_maps = {
            "grid": CUSTOM_GRID_MAP,
            "hero": CUSTOM_HERO_MAP,
            "logo": CUSTOM_LOGO_MAP,
            "icon": CUSTOM_ICON_MAP,
        }

        # cache_key is already _normalize_game_name'd, but go through the
        # shared helper anyway so the writer and every reader can never
        # derive a different filename from the same title.
        safe_file_prefix = cache_file_prefix(cache_key)

        for asset_type, map_dict in override_maps.items():
            # Safety net: re-normalize keys in case older un-migrated data exists in the dictionary
            safe_map = {_normalize_game_name(k): v for k, v in map_dict.items()}

            if search_name in safe_map:
                remote_url = safe_url(safe_map[search_name])
                if not remote_url:
                    continue

                # If the user provided a raw local path, map it directly without downloading!
                if not remote_url.startswith("http"):
                    if remote_url.startswith("/local/"):
                        assets[asset_type] = f"{base_url}{remote_url}"
                    else:
                        assets[asset_type] = remote_url
                    continue

                # With local caching disabled, hotlink the override's own
                # remote URL directly rather than downloading a local copy --
                # this is the toggle's actual point of control, not just the
                # background cleanup task below.
                if not USE_LOCAL_CACHE:
                    assets[asset_type] = remote_url
                    continue

                # Determine extension for external HTTP links
                ext = safe_image_ext(remote_url)
                file_name = f"{safe_file_prefix}_{asset_type}.{ext}"
                file_path = cache_dir / file_name

                # ALWAYS download overrides to ensure the user's latest choice overwrites the old SteamGridDB file!
                try:
                    if not await is_public_url(hass, remote_url):
                        _LOGGER.warning(
                            "Refusing to fetch override art for %s (%s): URL does not resolve to a public host",
                            game_name,
                            asset_type,
                        )
                    else:
                        img_bytes = await _fetch_public_image(
                            hass, session, remote_url, 15
                        )
                        if img_bytes is not None:
                            await hass.async_add_executor_job(
                                lambda: file_path.write_bytes(img_bytes)
                            )
                except Exception as e:
                    _LOGGER.error(
                        "Failed to cache override for %s (%s): %s",
                        game_name,
                        asset_type,
                        e,
                    )

                try:
                    mt = int(
                        await hass.async_add_executor_job(os.path.getmtime, file_path)
                    )
                except OSError:
                    # Never hand out a /local/ URL for a file that wasn't
                    # written -- hotlink instead and don't cache the result.
                    assets[asset_type] = remote_url
                    write_failed = True
                    continue
                assets[asset_type] = f"/local/gaming_status_cache/{file_name}?v={mt}"
                remote_sources[asset_type] = remote_url
                if asset_type == "hero":
                    await hass.async_add_executor_job(write_hero_thumb, file_path)

        def _update_cache(name, data_dict, *, cache_as_not_found=True, failed=False):
            """failed: SteamGridDB answered with an error, so what's missing
            may be there. What was found before is kept, and it's looked up
            again soon."""
            final_dict = {k: assets[k] or data_dict.get(k) for k in assets}
            if failed:
                before = ASSET_URL_CACHE.get(name) or {}
                sources_before = _ASSET_REMOTE_URLS.get(name) or {}
                for k, found in list(final_dict.items()):
                    if not found and before.get(k):
                        final_dict[k] = before[k]
                        if k in sources_before:
                            remote_sources[k] = sources_before[k]

            # A "not found" result is only trustworthy -- and thus only
            # worth caching for a full day -- when SteamGridDB itself was
            # actually asked and genuinely had nothing. Callers pass
            # cache_as_not_found=False for a missing API key or a network/
            # request failure, neither of which is evidence the game has
            # no art -- caching those would silently block ever retrying
            # once the real problem (key added, connectivity restored) is
            # fixed, since nothing else ever invalidates this cache early.
            if not any(final_dict.values()) and not cache_as_not_found:
                return final_dict
            # A local download failed and was hotlinked instead; don't pin
            # that in RAM so the next call retries the download.
            if write_failed:
                return final_dict

            # Cache the result either way -- including "nothing found", so a
            # title SteamGridDB has no art for doesn't re-run the full
            # search+fetch sequence on every single call. A found result is
            # trusted until evicted; a not-found one is re-checked after
            # ASSET_NOT_FOUND_RECHECK_SECONDS in case SGDB's catalog grew.
            ASSET_URL_CACHE[name] = final_dict
            ASSET_URL_CACHE.move_to_end(name)
            _ASSET_REMOTE_URLS[name] = {
                k: remote_sources[k]
                for k, v in final_dict.items()
                if v and k in remote_sources
            }
            _remember_art_sources(hass, final_dict, _ASSET_REMOTE_URLS[name])
            if len(ASSET_URL_CACHE) > MAX_CACHE_SIZE:
                evicted_name, _ = ASSET_URL_CACHE.popitem(last=False)
                # Keep this companion negative-cache dict from outliving its
                # own entry in ASSET_URL_CACHE -- without this it has no
                # eviction of its own and can grow past MAX_CACHE_SIZE.
                _ASSET_NOT_FOUND_CHECKED_AT.pop(evicted_name, None)
                _ASSET_REMOTE_URLS.pop(evicted_name, None)

            if any(final_dict.values()):
                _ASSET_NOT_FOUND_CHECKED_AT.pop(name, None)

                # Fire off non-blocking cache cleanup whenever a NEW game
                # enters RAM, throttled so a burst of new games doesn't
                # trigger a full directory sweep for each one.
                global _LAST_CACHE_CLEANUP_AT
                now = time.time()
                if (
                    USE_LOCAL_CACHE
                    and now - _LAST_CACHE_CLEANUP_AT
                    > CACHE_CLEANUP_MIN_INTERVAL_SECONDS
                ):
                    _LAST_CACHE_CLEANUP_AT = now

                    async def _run_cleanup():
                        await hass.async_add_executor_job(_clean_image_cache, cache_dir)

                    hass.async_create_task(_run_cleanup())
            else:
                _ASSET_NOT_FOUND_CHECKED_AT[name] = time.time()
            if failed:
                _ASSET_NOT_FOUND_CHECKED_AT[name] = time.time() - (
                    ASSET_NOT_FOUND_RECHECK_SECONDS - ASSET_FAILED_RECHECK_SECONDS
                )

            return final_dict

        # If the user provided ALL 4 custom images manually, skip the API entirely!
        if all(assets.values()):
            return _update_cache(cache_key, assets)

        if STEAMGRIDDB_API_KEY and not steamgriddb_key_usable():
            # Rejected key -- not "not found", so nothing is cached as
            # artless; lookups resume as soon as the key is fixed.
            return _update_cache(cache_key, assets, cache_as_not_found=False)

        if not STEAMGRIDDB_API_KEY:
            if not _MISSING_KEY_WARNED:
                _LOGGER.warning(
                    "[Gaming Status] SteamGridDB API key is not configured."
                )
                _MISSING_KEY_WARNED = True
            return _update_cache(cache_key, assets, cache_as_not_found=False)

        # 4. Fetch from SteamGridDB
        fetched_assets = {"grid": None, "hero": None, "logo": None, "icon": None}
        headers = {"Authorization": f"Bearer {STEAMGRIDDB_API_KEY}"}
        fetch_failed = False
        error_answer = False

        try:
            from .const import RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS

            limiter = _get_rate_limiter(hass, "steamgriddb")

            safe_title = quote(game_name, safe="")
            search_url = (
                f"https://www.steamgriddb.com/api/v2/search/autocomplete/{safe_title}"
            )

            await limiter.async_acquire(timeout=RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS)
            async with session.get(search_url, headers=headers, timeout=10) as resp:
                if resp.status != 200:
                    _note_steamgriddb_error(hass, limiter, resp)
                    return _update_cache(
                        cache_key, fetched_assets, failed=resp.status != 404
                    )
                search_data = await resp.json()

            if not search_data.get("data"):
                return _update_cache(cache_key, fetched_assets)

            game_id = search_data["data"][0]["id"]
            endpoints = {
                "grid": f"https://www.steamgriddb.com/api/v2/grids/game/{game_id}",
                "hero": f"https://www.steamgriddb.com/api/v2/heroes/game/{game_id}",
                "logo": f"https://www.steamgriddb.com/api/v2/logos/game/{game_id}",
                "icon": f"https://www.steamgriddb.com/api/v2/icons/game/{game_id}",
            }

            for asset_type, endpoint in endpoints.items():
                if assets[asset_type]:
                    continue  # Already filled by override

                await limiter.async_acquire(timeout=RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS)
                async with session.get(endpoint, headers=headers, timeout=10) as resp:
                    if resp.status != 200:
                        _note_steamgriddb_error(hass, limiter, resp)
                        error_answer = error_answer or resp.status != 404
                    if resp.status == 200:
                        asset_data = await resp.json()
                        if asset_data.get("data"):
                            # Scoring Algorithm
                            def get_score(img):
                                score = 0
                                if img.get("style") == "official":
                                    score += 10
                                if img.get("mime") == "image/png":
                                    score += 5
                                return score

                            best_art = sorted(
                                asset_data["data"], key=get_score, reverse=True
                            )[0]
                            remote_url = best_art["url"]

                            # Same "toggle actually controls the download" fix
                            # as the override branch above -- hotlink SteamGridDB's
                            # own CDN URL directly instead of caching it locally.
                            if not USE_LOCAL_CACHE:
                                fetched_assets[asset_type] = remote_url
                                continue

                            ext = safe_image_ext(remote_url)
                            file_name = f"{safe_file_prefix}_{asset_type}.{ext}"
                            file_path = cache_dir / file_name

                            if not await hass.async_add_executor_job(file_path.exists):
                                if not await is_public_url(hass, remote_url):
                                    _LOGGER.warning(
                                        "Refusing to fetch %s art for %s: URL does not resolve to a public host",
                                        asset_type,
                                        game_name,
                                    )
                                else:
                                    img_bytes = await _fetch_public_image(
                                        hass, session, remote_url, 15
                                    )
                                    if img_bytes is not None:
                                        await hass.async_add_executor_job(
                                            lambda: file_path.write_bytes(img_bytes)
                                        )

                            try:
                                mt = int(
                                    await hass.async_add_executor_job(
                                        os.path.getmtime, file_path
                                    )
                                )
                            except OSError:
                                # Download/write failed -- hotlink rather than
                                # emit a dead /local/ URL, and don't cache it.
                                fetched_assets[asset_type] = remote_url
                                write_failed = True
                                continue
                            fetched_assets[asset_type] = (
                                f"/local/gaming_status_cache/{file_name}?v={mt}"
                            )
                            remote_sources[asset_type] = remote_url
                            if asset_type == "hero":
                                await hass.async_add_executor_job(
                                    write_hero_thumb, file_path
                                )

        except Exception as e:
            _LOGGER.error("Failed to fetch assets for %s: %s", game_name, e)
            fetch_failed = True

        return _update_cache(
            cache_key,
            fetched_assets,
            cache_as_not_found=not fetch_failed,
            failed=error_answer,
        )

    finally:
        # ALWAYS release the lock, even if the API throws an unexpected error
        lock.set()
        hass.data["gaming_status_locks"].pop(cache_key, None)


async def fetch_game_grid_urls_remote(hass, game_name):
    """Full-library-scan-only SteamGridDB lookup: a deliberately separate,
    minimal search+score against SteamGridDB (not routed through
    fetch_game_assets above) that ALWAYS returns SteamGridDB's own remote
    CDN URLs -- never downloads/writes to www/gaming_status_cache,
    regardless of the USE_LOCAL_CACHE setting. That setting stays scoped to
    the handful of currently-playing games fetch_game_assets serves; caching
    a full library's worth of art (hundreds of games) is what caused a 2GB+
    local cache previously.

    Kept as its own small function rather than threaded through
    fetch_game_assets's local-cache/custom-override/memory-cache machinery,
    which doesn't apply here and would risk destabilizing that already-
    exercised current-game path for a feature that needs none of it. The
    user's CUSTOM_GRID/HERO/LOGO/ICON_MAP overrides are the one piece of
    that machinery still worth checking here, though -- a manual override is
    exactly as relevant to a library-scanned game's artwork as it is to a
    currently-playing one, and since an override is either a direct remote
    URL or a local path reference, honoring it needs no download/caching
    step, so it doesn't reintroduce any of the machinery this function
    otherwise deliberately avoids.

    Paced by its own shared rate limiter (5 capacity, 2/sec) -- a library
    scan can mean hundreds of lookups in one pass, unlike the current-game
    path's implicit one-request-per-session-cover pacing. Never raises;
    returns (assets, transient) -- assets is {"grid", "hero", "logo",
    "icon"} with None for anything not found, and transient is True when any
    lookup failed for a reason that may clear up (non-200 such as 429, a
    timeout, a limiter wait timeout) rather than SteamGridDB genuinely
    having nothing. The caller must not cache a transient result as "no
    art": live-observed on a ~4000-title library, a run of 429s otherwise
    marked most of the library artless for 24h at a time."""
    assets = {"grid": None, "hero": None, "logo": None, "icon": None}
    transient = False
    if not game_name:
        return assets, transient

    search_name = _normalize_game_name(game_name)
    override_maps = {
        "grid": CUSTOM_GRID_MAP,
        "hero": CUSTOM_HERO_MAP,
        "logo": CUSTOM_LOGO_MAP,
        "icon": CUSTOM_ICON_MAP,
    }
    for asset_type, map_dict in override_maps.items():
        remote_url = safe_url(map_dict.get(search_name))
        if not remote_url:
            continue
        if not remote_url.startswith("http") and remote_url.startswith("/local/"):
            try:
                base_url = get_url(hass, prefer_external=True)
            except NoURLAvailableError:
                base_url = ""
            assets[asset_type] = f"{base_url}{remote_url}"
        else:
            assets[asset_type] = remote_url

    # If the user provided all 4 overrides, skip the SteamGridDB API
    # entirely -- same short-circuit fetch_game_assets already applies.
    if all(assets.values()) or not STEAMGRIDDB_API_KEY:
        return assets, transient
    if not steamgriddb_key_usable():
        # Rejected key: transient, so the library caches nothing as
        # artless and every title is retried once the key is fixed.
        return assets, True

    try:
        from .const import RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS

        limiter = _get_rate_limiter(hass, "steamgriddb")
        session = async_get_clientsession(hass)
        headers = {"Authorization": f"Bearer {STEAMGRIDDB_API_KEY}"}

        await limiter.async_acquire(timeout=RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS)
        safe_title = quote(game_name, safe="")
        async with session.get(
            f"https://www.steamgriddb.com/api/v2/search/autocomplete/{safe_title}",
            headers=headers,
            timeout=10,
        ) as resp:
            if resp.status != 200:
                _note_steamgriddb_error(hass, limiter, resp)
                return assets, True
            search_data = await resp.json()
        if not search_data.get("data"):
            return assets, transient
        game_id = search_data["data"][0]["id"]

        endpoints = {
            "grid": f"https://www.steamgriddb.com/api/v2/grids/game/{game_id}",
            "hero": f"https://www.steamgriddb.com/api/v2/heroes/game/{game_id}",
            "logo": f"https://www.steamgriddb.com/api/v2/logos/game/{game_id}",
            "icon": f"https://www.steamgriddb.com/api/v2/icons/game/{game_id}",
        }

        def _score(img):
            score = 0
            if img.get("style") == "official":
                score += 10
            if img.get("mime") == "image/png":
                score += 5
            return score

        for asset_type, endpoint in endpoints.items():
            if assets[asset_type]:
                continue  # Already filled by an override above.
            await limiter.async_acquire(timeout=RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS)
            async with session.get(endpoint, headers=headers, timeout=10) as resp:
                if resp.status != 200:
                    _note_steamgriddb_error(hass, limiter, resp)
                    transient = True
                    continue
                asset_data = await resp.json()
            if not asset_data.get("data"):
                continue
            best_art = sorted(asset_data["data"], key=_score, reverse=True)[0]
            assets[asset_type] = best_art["url"]
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] SteamGridDB remote-only art fetch failed for %s: %s",
            game_name,
            e,
        )
        transient = True

    return assets, transient


async def fetch_game_rating(hass, game_name, platform=None, platform_context=None):
    """
    Fetch content/age-rating metadata for a game.
    A manual entry in RATING_OVERRIDES always takes priority and skips
    everything else. Otherwise, if platform enrichment is enabled and the
    caller passed enough context, tries a platform-native rating (see
    _fetch_native_rating). There is no third-party fallback -- RAWG.io was
    removed once native ratings covered Steam/Xbox/PSN; anything native
    can't resolve (including Gaming Status Agent/Playnite/Discord platforms, which have
    no native rating source at all) is reported as "unrated" and left to a
    manual RATING_OVERRIDES entry. A confirmed rating is cached forever
    (ratings don't change); a platform's answer that it has none is only
    cached for RATING_RECHECK_SECONDS, then retried, since native data can
    appear later (e.g. a store page gets ESRB info added after this was first
    checked).

    `platform`/`platform_context` are optional and only used for the native
    lookup: platform="xbox" -> {"min_age": <already-known value, no HTTP
    call needed>}; platform="steam" -> {"appid": int}; platform="psn" ->
    {"npsso": str, "title_id": str}.

    Returns a dict like {"esrb": "M", "pegi": None, "age_floor": 17,
    "descriptors": [...], "unrated": False, "source": "steam_native"}, or
    None if game_name is empty. An "unrated" one has "checked_at" only if the
    platform answered. Without it, there was nowhere to look or the lookup
    failed, so asking again later may find one (see rating_is_unknown).
    """
    if not game_name:
        return None

    cache_key = _normalize_game_name(game_name)

    if cache_key in RATING_OVERRIDES:
        age_floor = RATING_OVERRIDES[cache_key]
        return {
            "esrb": AGE_FLOOR_LABELS.get(age_floor, str(age_floor)),
            "pegi": None,
            "age_floor": age_floor,
            "descriptors": [],
            "unrated": False,
            "source": "override",
        }

    none_key = (cache_key, platform)
    for key in (cache_key, none_key):
        cached = RATING_CACHE.get(key)
        if cached is None or (
            cached["unrated"]
            and time.time() - cached["checked_at"] > RATING_RECHECK_SECONDS
        ):
            continue
        RATING_CACHE.move_to_end(key)
        return cached

    unrated = {
        "esrb": None,
        "pegi": None,
        "age_floor": None,
        "descriptors": [],
        "unrated": True,
        "source": None,
    }
    if not (ENABLE_NATIVE_RATINGS and platform and platform_context):
        return unrated
    native = await _fetch_native_rating(hass, platform, platform_context)
    if native is None:
        return unrated

    rating = {**(native or unrated), "checked_at": time.time()}
    key = cache_key if native else none_key
    RATING_CACHE[key] = rating
    RATING_CACHE.move_to_end(key)
    if len(RATING_CACHE) > MAX_RATING_CACHE_SIZE:
        RATING_CACHE.popitem(last=False)
    return rating


def rating_is_unknown(rating):
    """True for a rating from fetch_game_rating that nobody could give, as
    opposed to one the platform says it doesn't have."""
    return bool(rating and rating.get("unrated") and "checked_at" not in rating)


# ---------------------------------------------------------------------------
# Native platform achievement/trophy/rating enrichment (current game only --
# see steam_client.py/psn_client.py for the actual HTTP clients this section
# orchestrates). Opt-in (ENABLE_NATIVE_RATINGS / ENABLE_ACHIEVEMENT_TRACKING), off by default.
# ---------------------------------------------------------------------------


def resolve_owning_config_entry(hass, source_entity_id):
    """Walks source_entity_id (an HA entity Gaming Status already watches) to
    the config entry that owns it -- e.g. the steam_online/playstation_network/
    xbox entry backing that entity. Shared by both the real-time sensor
    (PersistentStatusSensor.async_added_to_hass) and the library-scan
    subsystem, which both need this same entity-registry -> config-entry walk.
    Returns (registry_entry, owning_config_entry, subentry_unique_id); any
    element is None if not resolvable. Never raises."""
    from homeassistant.helpers import entity_registry as er

    try:
        registry = er.async_get(hass)
        entry = registry.async_get(source_entity_id)
        owning_entry = None
        subentry_unique_id = None
        if entry and entry.config_entry_id:
            owning_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
            if owning_entry and entry.config_subentry_id:
                subentry = (owning_entry.subentries or {}).get(entry.config_subentry_id)
                subentry_unique_id = getattr(subentry, "unique_id", None)
        return entry, owning_entry, subentry_unique_id
    except Exception:
        _LOGGER.debug(
            "[Gaming Status] Owning config entry resolution failed for %s",
            source_entity_id,
            exc_info=True,
        )
        return None, None, None


_STEAM_ENTITY_UNIQUE_ID_PREFIX = "sensor.steam_"


def resolve_steam_credentials(hass, source_entity_id):
    """Returns (api_key, steamid64, is_confirmed_owner), reusing steam_online's
    own config entry (entry.data[CONF_API_KEY], a stable/public ConfigEntry
    field), or Nones if source_entity_id isn't one of its sensors. Never
    raises.

    steam_online has two incompatible generations for tracking friends:
    -- 2026.8+ (not yet in any shipped stable release as of this writing):
       one ConfigSubentry per tracked friend, subentry.unique_id holding
       that friend's own steamid64 -- handled by subentry_unique_id above.
    -- every currently-shipped stable release: the account owner AND every
       tracked friend share one flat config entry with no subentry
       distinction at all, so config_subentry_id/subentry_unique_id is
       always None for everyone -- confirmed live against steam_online's
       real sensor.py. There, the only thing that actually distinguishes
       one tracked account from another is each entity's own unique_id,
       which steam_online sets to literally f"sensor.steam_{steamid}".
       Falling back to owning_entry.unique_id here (the API key owner's
       own steamid) would silently resolve every tracked friend to the
       account owner's own Steam data -- so parse the entity's own
       unique_id first, and only fall back to the owner's id if that
       fails (e.g. a genuinely unresolvable/legacy entity).

    is_confirmed_owner is tri-state, since Steam's own API restriction
    (GetPlayerAchievements only reliably returns real per-achievement data
    for the account that owns the API key -- see steam_client.py's 401/403
    handling) makes this distinction load-bearing, not cosmetic:
    -- True: steam_id64 is confirmed to BE the API key's own account
       (either directly parsed as such, or a fallback that literally reuses
       the owner's own id) -- achievement data will genuinely resolve.
    -- False: steam_id64 is confirmed to be a DIFFERENT tracked account (a
       2026.8+ subentry, which only ever exists for a friend, or a parsed
       entity id that doesn't match the owner's) -- achievement data for
       this account will permanently 401/403, never just transiently.
    -- None: not a steam_online sensor, so there's no "owner" to compare
       against (and no API key either).
    Callers should only treat False specially when more than one distinct
    Steam account is actually configured across all players -- with only
    one Steam account in the whole household, there's no other account's
    data to cross-contaminate with, so an unprovable/legacy resolution is
    safe to just trust as today."""
    from homeassistant.const import CONF_API_KEY

    from .const import HA_STEAM_ONLINE_DOMAIN

    try:
        entry, owning_entry, subentry_unique_id = resolve_owning_config_entry(
            hass, source_entity_id
        )
        api_key = None
        steam_id64 = None
        is_confirmed_owner = None
        if owning_entry and owning_entry.domain == HA_STEAM_ONLINE_DOMAIN:
            api_key = owning_entry.data.get(CONF_API_KEY)
            steam_id64 = subentry_unique_id
            if steam_id64:
                is_confirmed_owner = False
            if (
                not steam_id64
                and entry
                and entry.unique_id
                and entry.unique_id.startswith(_STEAM_ENTITY_UNIQUE_ID_PREFIX)
            ):
                steam_id64 = entry.unique_id[len(_STEAM_ENTITY_UNIQUE_ID_PREFIX) :]
                is_confirmed_owner = steam_id64 == owning_entry.unique_id
            if not steam_id64:
                steam_id64 = owning_entry.unique_id
                is_confirmed_owner = True
        return api_key, steam_id64, is_confirmed_owner
    except Exception:
        _LOGGER.debug(
            "[Gaming Status] Steam credential resolution failed for %s",
            source_entity_id,
            exc_info=True,
        )
        return None, None, None


def resolve_psn_credentials(hass, source_entity_id):
    """Returns (npsso, account_id), reusing playstation_network's own config
    entry (entry.data["npsso"]), or Nones if source_entity_id isn't one of
    its entities. Never raises."""
    from .const import HA_PLAYSTATION_NETWORK_DOMAIN, HA_PSN_NPSSO_KEY

    try:
        _, owning_entry, subentry_unique_id = resolve_owning_config_entry(
            hass, source_entity_id
        )
        npsso = None
        account_id = None
        if owning_entry and owning_entry.domain == HA_PLAYSTATION_NETWORK_DOMAIN:
            npsso = owning_entry.data.get(HA_PSN_NPSSO_KEY)
            if not npsso:
                _LOGGER.warning(
                    "Gaming Status: found the playstation_network config entry for %s "
                    "but it has no NPSSO stored under the expected key, so there are no "
                    "PlayStation trophies, ratings, or library scans",
                    source_entity_id,
                )
            account_id = subentry_unique_id or owning_entry.unique_id
        return npsso, account_id
    except Exception:
        _LOGGER.debug(
            "[Gaming Status] PSN credential resolution failed for %s",
            source_entity_id,
            exc_info=True,
        )
        return None, None


async def resolve_xbox_entry_and_session(hass, source_entity_id):
    """Returns (config_entry, OAuth2Session, xuid) for the owning xbox config
    entry backing source_entity_id, or (None, None, None) if not found/not
    an xbox entity. Built entirely from public HA core OAuth2 helpers --
    config_entry_oauth2_flow.async_get_config_entry_implementation() +
    OAuth2Session() -- the exact same calls the xbox integration's own
    __init__.py makes on itself. Never touches entry.runtime_data. The
    returned session's .async_ensure_token_valid()/.token are what
    xbox_client.py's AsyncConfigEntryAuth bridges into pythonxbox.

    `xuid` is the tracked player's own Xbox user id -- the owning entry's
    unique_id for the account owner, or the matching friend subentry's
    unique_id for a tracked friend (HA's own xbox integration populates both
    from the live client.xuid, per its migration code -- confirmed live).
    Needed because the shared OAuth session authenticates *a* session, not
    which account's presence/achievements are being asked for, same
    reasoning as PSN's account_id. Never raises."""
    from homeassistant.helpers import config_entry_oauth2_flow

    from .const import HA_XBOX_DOMAIN

    try:
        _, owning_entry, subentry_unique_id = resolve_owning_config_entry(
            hass, source_entity_id
        )
        if not owning_entry or owning_entry.domain != HA_XBOX_DOMAIN:
            return None, None, None
        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(
                hass, owning_entry
            )
        )
        session = config_entry_oauth2_flow.OAuth2Session(
            hass, owning_entry, implementation
        )
        xuid = subentry_unique_id or owning_entry.unique_id
        return owning_entry, session, xuid
    except Exception:
        _LOGGER.debug(
            "[Gaming Status] Xbox OAuth session resolution failed for %s",
            source_entity_id,
            exc_info=True,
        )
        return None, None, None


def _get_rate_limiter(hass, platform: str):
    """One shared token-bucket limiter per platform, since credentials here
    are shared (reused from the official steam_online/playstation_network
    integration, or one manual override) across every tracked player, not
    per-player -- the budget has to be shared too."""
    from .const import (
        EPIC_RATE_LIMIT_CAPACITY,
        EPIC_RATE_LIMIT_PER_SECOND,
        GOG_RATE_LIMIT_CAPACITY,
        GOG_RATE_LIMIT_PER_SECOND,
        PSN_RATE_LIMIT_CAPACITY,
        PSN_RATE_LIMIT_PER_SECOND,
        STEAM_RATE_LIMIT_CAPACITY,
        STEAM_RATE_LIMIT_PER_SECOND,
        STEAMGRIDDB_RATE_LIMIT_CAPACITY,
        STEAMGRIDDB_RATE_LIMIT_PER_SECOND,
    )
    from .rate_limiter import RateLimiter

    limiters = hass.data.setdefault("gaming_status_rate_limiters", {})
    if platform not in limiters:
        if platform == "steam":
            limiters[platform] = RateLimiter(
                STEAM_RATE_LIMIT_CAPACITY, STEAM_RATE_LIMIT_PER_SECOND, name="steam"
            )
        elif platform == "psn":
            limiters[platform] = RateLimiter(
                PSN_RATE_LIMIT_CAPACITY, PSN_RATE_LIMIT_PER_SECOND, name="psn"
            )
        elif platform == "epic":
            limiters[platform] = RateLimiter(
                EPIC_RATE_LIMIT_CAPACITY, EPIC_RATE_LIMIT_PER_SECOND, name="epic"
            )
        elif platform == "gog":
            limiters[platform] = RateLimiter(
                GOG_RATE_LIMIT_CAPACITY, GOG_RATE_LIMIT_PER_SECOND, name="gog"
            )
        elif platform == "steamgriddb":
            limiters[platform] = RateLimiter(
                STEAMGRIDDB_RATE_LIMIT_CAPACITY,
                STEAMGRIDDB_RATE_LIMIT_PER_SECOND,
                name="steamgriddb",
            )
        else:
            raise ValueError(f"No rate limiter configured for platform {platform!r}")
    return limiters[platform]


def _get_steam_client(hass, api_key: str = ""):
    """Steam Web API client. A blank api_key is valid for the public,
    unauthenticated appdetails (rating) lookup -- only the achievement
    endpoints actually need a real key. Cached per-key so repeated calls for
    the same player reuse one client rather than constructing a new one
    every time."""
    from .steam_client import SteamClient

    clients = hass.data.setdefault("gaming_status_steam_clients", {})
    if api_key not in clients:
        clients[api_key] = SteamClient(
            async_get_clientsession(hass), api_key, _get_rate_limiter(hass, "steam")
        )
    return clients[api_key]


def _get_psn_client(hass, npsso: str):
    """PSN client singleton per NPSSO -- holds live OAuth token state, so
    reusing one instance across every player sharing the same NPSSO (the
    common case: one playstation_network entry, many tracked friends) avoids
    each of them independently re-deriving a separate session."""
    from .psn_client import PsnClient

    clients = hass.data.setdefault("gaming_status_psn_clients", {})
    if npsso not in clients:
        clients[npsso] = PsnClient(
            async_get_clientsession(hass),
            npsso,
            _get_rate_limiter(hass, "psn"),
            on_reauth_state=lambda expired: _set_psn_reauth_issue(hass, npsso, expired),
        )
    return clients[npsso]


def _get_epic_client(hass):
    """Epic public-profile client -- one shared instance (no credentials;
    it also holds the per-game achievement-definitions cache)."""
    from .epic_client import EpicClient

    client = hass.data.get("gaming_status_epic_client")
    if client is None:
        client = EpicClient(
            async_get_clientsession(hass), _get_rate_limiter(hass, "epic")
        )
        hass.data["gaming_status_epic_client"] = client
    return client


_EPIC_ACCOUNT_ID_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")


def parse_epic_account_id(text) -> str | None:
    """Pull an Epic account ID out of whatever the user pasted: the bare
    32-character hex ID, or a profile link such as
    https://store.epicgames.com/u/<id> (any locale/path variant). Returns
    the lowercased ID, or None if there isn't exactly one recognisable ID."""
    if not text:
        return None
    matches = {m.lower() for m in _EPIC_ACCOUNT_ID_RE.findall(str(text))}
    if len(matches) != 1:
        return None
    return matches.pop()


def _get_gog_client(hass):
    """GOG public-profile client -- one shared instance (no credentials;
    it also holds the games-list cache the current-game lookup reuses)."""
    from .gog_client import GogClient

    client = hass.data.get("gaming_status_gog_client")
    if client is None:
        client = GogClient(
            async_get_clientsession(hass), _get_rate_limiter(hass, "gog")
        )
        hass.data["gaming_status_gog_client"] = client
    return client


_GOG_PROFILE_LINK_RE = re.compile(
    r"gog\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?u/([^/?#\s]+)", re.IGNORECASE
)


def parse_gog_username(text) -> str | None:
    """Pull a GOG username out of whatever the user pasted: the bare
    username, or any link to their public profile such as
    https://www.gog.com/u/<name>/games. None if it isn't a valid username."""
    from .gog_client import valid_username

    text = str(text or "").strip()
    if not text:
        return None
    match = _GOG_PROFILE_LINK_RE.search(text)
    username = match.group(1) if match else text
    return username if valid_username(username) else None


_PSN_REAUTH_ISSUE_PREFIX = "psn_npsso_expired_"


def _psn_reauth_issue_id(npsso):
    """Keyed by a short hash, never the cookie itself."""
    import hashlib

    digest = hashlib.sha256(npsso.encode()).hexdigest()[:8]
    return f"{_PSN_REAUTH_ISSUE_PREFIX}{digest}"


def _psn_npssos_in_use(hass):
    """Every NPSSO that resolve_psn_credentials can return right now."""
    from .const import HA_PLAYSTATION_NETWORK_DOMAIN, HA_PSN_NPSSO_KEY

    npssos = {
        entry.data.get(HA_PSN_NPSSO_KEY)
        for entry in hass.config_entries.async_entries(HA_PLAYSTATION_NETWORK_DOMAIN)
    }
    return {npsso for npsso in npssos if npsso}


def async_source_entry_changed(hass, domain):
    """An official integration's config entry changed, perhaps with a new
    login: its platform's sensors use that from now on."""
    from .const import (
        DOMAIN,
        HA_PLAYSTATION_NETWORK_DOMAIN,
        HA_STEAM_ONLINE_DOMAIN,
        HA_XBOX_DOMAIN,
    )

    platform = {
        HA_PLAYSTATION_NETWORK_DOMAIN: "playstation",
        HA_STEAM_ONLINE_DOMAIN: "steam",
        HA_XBOX_DOMAIN: "xbox",
    }.get(domain)
    if platform is None:
        return
    for sensor in hass.data.get(DOMAIN, {}).get("platform_sensors", {}).values():
        if sensor._gaming_type == platform:
            sensor.async_source_login_changed()
    if platform == "playstation":
        _forget_replaced_npssos(hass)


def _forget_replaced_npssos(hass):
    """Drop the clients of NPSSOs no longer in use, and the Repairs issues
    about them, which nothing else would ever clear."""
    from homeassistant.helpers import issue_registry as ir

    from .const import DOMAIN

    in_use = _psn_npssos_in_use(hass)
    clients = hass.data.get("gaming_status_psn_clients", {})
    for npsso in set(clients) - in_use:
        del clients[npsso]
    current_ids = {_psn_reauth_issue_id(npsso) for npsso in in_use}
    for domain, issue_id in list(ir.async_get(hass).issues):
        if (
            domain == DOMAIN
            and issue_id.startswith(_PSN_REAUTH_ISSUE_PREFIX)
            and issue_id not in current_ids
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def _set_psn_reauth_issue(hass, npsso, expired):
    """Raises (or clears) a Repairs issue for an expired NPSSO cookie --
    without it the only sign was a log warning while trophies, ratings and
    the PlayStation library silently stopped updating. One issue per NPSSO
    so one account's working cookie can't clear the issue for another
    account's dead one."""
    from homeassistant.helpers import issue_registry as ir

    from .const import DOMAIN

    issue_id = _psn_reauth_issue_id(npsso)
    if expired and npsso not in _psn_npssos_in_use(hass):
        return  # replaced while this request was on its way
    if not expired:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="psn_npsso_expired",
        learn_more_url="https://ca.account.sony.com/api/v1/ssocookie",
    )


_STEAM_ESRB_AGE_FLOOR = {"e": 0, "e10": 10, "e10+": 10, "t": 13, "m": 17, "ao": 18}

# Maps a raw Xbox catalog rating_id (board:tier) to a human-readable label.
# An unrecognized/future tier falls back to the text after the colon rather
# than being dropped, same "prefer mapped, fall back to raw" philosophy as
# _STEAM_ESRB_AGE_FLOOR's own required_age fallback below.
_XBOX_RATING_ID_LABELS = {
    "ESRB:EC": "Early Childhood",
    "ESRB:E": "Everyone",
    "ESRB:E10+": "Everyone 10+",
    "ESRB:T": "Teen",
    "ESRB:M": "Mature",
    "ESRB:AO": "Adults Only",
    "PEGI:3": "PEGI 3",
    "PEGI:7": "PEGI 7",
    "PEGI:12": "PEGI 12",
    "PEGI:16": "PEGI 16",
    "PEGI:18": "PEGI 18",
}

# The age for each, for when Xbox's own min_age is missing.
_XBOX_RATING_ID_AGES = {
    "ESRB:EC": 0,
    "ESRB:E": 0,
    "ESRB:E10+": 10,
    "ESRB:T": 13,
    "ESRB:M": 17,
    "ESRB:AO": 18,
    "PEGI:3": 0,
    "PEGI:7": 7,
    "PEGI:12": 12,
    "PEGI:16": 16,
    "PEGI:18": 18,
}


async def _fetch_native_rating(hass, platform, platform_context):
    """Tries a platform-native rating source. Returns a rating dict in the
    same shape fetch_game_rating returns (and caches), {} if the platform has
    no rating for the game, or None if there was nothing to ask it with or the
    lookup failed -- callers report "unrated" for both (no third-party
    fallback). Never raises."""
    try:
        if platform == "xbox":
            min_age = platform_context.get("min_age")
            # Xbox's min_age is a numeric age floor Microsoft synthesizes
            # from whatever regional rating board applies to that title --
            # not guaranteed to sit on the exact same 0/10/13/17/18 buckets
            # Steam's native rating uses, but age_floor is already a "board-agnostic
            # numeric" field meant to be compared with >=, not exact-matched
            # against those 5 labels, so a raw numeric value from a
            # different board is still meaningful here. This is free (a
            # sibling entity's own attribute, no API call), so it's always
            # preferred to the age that goes with the catalog's rating.
            age_floor = int(min_age) if min_age is not None else None

            esrb = None
            pegi = None
            descriptors = []
            catalog_answered = False
            xbox_config_entry = platform_context.get("xbox_config_entry")
            oauth_session = platform_context.get("oauth_session")
            xuid = platform_context.get("xuid")
            if xbox_config_entry and oauth_session and xuid:
                try:
                    from . import xbox_client

                    client = xbox_client.get_xbox_client(
                        hass, xbox_config_entry, oauth_session
                    )
                    title_id = await xbox_client.async_get_current_title_id(
                        client, xuid
                    )
                    if title_id:
                        ratings = await xbox_client.async_get_catalog_content_ratings(
                            client, title_id
                        )
                        catalog_answered = ratings is not None
                        by_system = {
                            r["rating_system"]: r
                            for r in ratings or []
                            if r.get("rating_system")
                        }
                        # Never populate both -- matches the strict
                        # either/or invariant every other branch here
                        # already upholds (Steam always leaves pegi: None;
                        # PSN sets exactly one based on authority), which is
                        # what makes the master sensor's esrb-or-pegi
                        # fallback correct.
                        chosen = by_system.get("ESRB") or by_system.get("PEGI")
                        if chosen:
                            rating_id = chosen.get("rating_id") or ""
                            label = _XBOX_RATING_ID_LABELS.get(
                                rating_id,
                                rating_id.split(":", 1)[-1]
                                if ":" in rating_id
                                else rating_id,
                            )
                            if chosen["rating_system"] == "ESRB":
                                esrb = label
                            else:
                                pegi = label
                            if age_floor is None:
                                age_floor = _XBOX_RATING_ID_AGES.get(rating_id)
                            descriptors = chosen.get("descriptors") or []
                except Exception as e:
                    _LOGGER.debug(
                        "[Gaming Status] Xbox catalog rating lookup failed: %s", e
                    )

            if age_floor is None and esrb is None and pegi is None:
                # min_age is left out while the sensor it comes from isn't
                # showing this game yet. It's updated after the status sensor.
                return (
                    {} if catalog_answered and "min_age" in platform_context else None
                )

            return {
                "esrb": esrb,
                "pegi": pegi,
                "age_floor": age_floor,
                "descriptors": descriptors,
                "unrated": False,
                "source": "xbox_native",
            }

        if platform == "steam":
            appid = platform_context.get("appid")
            if not appid:
                return None
            client = _get_steam_client(hass)
            details = await client.async_get_appdetails(appid)
            if details is None:
                return None
            esrb = (details.get("ratings") or {}).get("esrb") or {}
            rating_code = str(esrb.get("rating") or "").lower()
            age_floor = _STEAM_ESRB_AGE_FLOOR.get(rating_code)
            if age_floor is None:
                required_age = details.get("required_age")
                age_floor = int(required_age) if required_age else None
            if age_floor is None:
                return {}
            descriptors = [
                d.strip()
                for d in str(esrb.get("descriptors") or "").split("\n")
                if d.strip()
            ]
            return {
                "esrb": rating_code.upper() or None,
                "pegi": None,
                "age_floor": age_floor,
                "descriptors": descriptors,
                "unrated": False,
                "source": "steam_native",
            }

        if platform == "psn":
            npsso = platform_context.get("npsso")
            title_id = platform_context.get("title_id")
            if not npsso or not title_id:
                return None
            client = _get_psn_client(hass, npsso)
            concepts = await client.async_get_title_concepts(title_id)
            if concepts is None:
                return None
            min_age = concepts.get("minimumAge")
            if min_age is None:
                return {}
            content_rating = concepts.get("contentRating") or {}
            authority = content_rating.get("authority")
            description = content_rating.get("description") or content_rating.get(
                "name"
            )
            return {
                "esrb": description if authority == "ESRB" else None,
                "pegi": description if authority == "PEGI" else None,
                "age_floor": int(min_age),
                "descriptors": [],
                "unrated": False,
                "source": "psn_native",
            }
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Native rating lookup failed for platform=%s: %s",
            platform,
            e,
        )
        return None
    return None


RECENT_UNLOCKS_LIMIT = 10
# The fetchers below also return every unlock, as "all_unlocks". Only the play
# history file takes those: sensors and events keep to the recent ones.


def _keep_steam_total(appid, total):
    STEAM_SCHEMA_TOTALS[appid] = (total, time.monotonic())
    STEAM_SCHEMA_TOTALS.move_to_end(appid)
    if len(STEAM_SCHEMA_TOTALS) > MAX_STEAM_SCHEMA_TOTALS:
        STEAM_SCHEMA_TOTALS.popitem(last=False)


async def fetch_steam_achievements(
    hass, steamid64, api_key, appid, *, skip_earned=False
):
    """Earned/total achievement counts, plus a bounded newest-first
    recent-unlocks list, for one game on one Steam account. Never raises --
    returns None on any failure (missing key, network error, or Steam's own
    per-account achievement-data restriction, see steam_client.py). The
    schema call (total achievements, and display names/icons/descriptions for
    the recent-unlocks list) is cached forever per appid, since it's static;
    the earned count/unlock list is always fetched fresh -- the caller
    (sensor.py) controls how often via its own recheck-interval guard, so
    caching it here would just serve stale data.

    recent_unlocks is essentially free: GetPlayerAchievements already
    returns each achievement's `unlocktime`, previously fetched and
    discarded after summing -- no new API call versus before.

    skip_earned=True never calls GetPlayerAchievements at all -- used for a
    steamid64 confirmed NOT to be the API key's own account, where that call
    is guaranteed to 401/403 every time (a permanent restriction, not a
    transient failure -- see resolve_steam_credentials' is_confirmed_owner).
    Returns "earned": None (never 0, which would misleadingly look like a
    real "not yet unlocked" answer) while "total" still reflects the real,
    unrestricted schema total -- GetSchemaForGame is public data, not
    subject to this restriction.
    """
    if not steamid64 or not api_key or not appid:
        return None
    try:
        client = _get_steam_client(hass, api_key)

        if skip_earned:
            hit = STEAM_SCHEMA_TOTALS.get(appid)
            if hit and time.monotonic() - hit[1] < STEAM_SCHEMA_TOTAL_TTL_SECONDS:
                return {
                    "earned": None,
                    "total": hit[0],
                    "recent_unlocks": [],
                    "last_achievement_at": None,
                }

        if appid in STEAM_SCHEMA_CACHE:
            STEAM_SCHEMA_CACHE.move_to_end(appid)
            total, display_names, icons, descriptions = STEAM_SCHEMA_CACHE[appid]
        else:
            schema = await client.async_get_schema_for_game(appid)
            if skip_earned:
                # Only the total is used, so hidden achievements' descriptions
                # aren't worth a second request.
                total = schema.get("total_achievements", 0)
                _keep_steam_total(appid, total)
                return {
                    "earned": None,
                    "total": total,
                    "recent_unlocks": [],
                    "last_achievement_at": None,
                }
            total = schema.get("total_achievements", 0)
            display_names = schema.get("display_names") or {}
            # Moved off Steam's legacy image host, which lacks recently
            # added icons -- see steam_achievement_icon_url.
            icons = {
                name: steam_achievement_icon_url(url)
                for name, url in (schema.get("icons") or {}).items()
            }
            descriptions = schema.get("descriptions") or {}
            cacheable = True
            if len(descriptions) < len(display_names):
                # The schema leaves hidden achievements' descriptions blank;
                # fill those from the Community-page endpoint. Optional: on
                # failure this fetch goes on with the schema's own
                # descriptions, but nothing is cached, so the next fetch
                # tries again instead of keeping the gaps until a restart.
                try:
                    extra = await client.async_get_game_achievement_descriptions(appid)
                except Exception as err:
                    _LOGGER.debug(
                        "[Gaming Status] Steam hidden-achievement descriptions "
                        "unavailable for appid %s: %s",
                        appid,
                        err,
                    )
                    cacheable = False
                else:
                    descriptions = {**extra, **descriptions}
            if cacheable:
                STEAM_SCHEMA_CACHE[appid] = (total, display_names, icons, descriptions)
                STEAM_SCHEMA_CACHE.move_to_end(appid)
                if len(STEAM_SCHEMA_CACHE) > MAX_ENRICHMENT_CACHE_SIZE:
                    STEAM_SCHEMA_CACHE.popitem(last=False)
            _keep_steam_total(appid, total)

        if skip_earned:
            return {
                "earned": None,
                "total": total,
                "recent_unlocks": [],
                "last_achievement_at": None,
            }

        if not total:
            return {
                "earned": 0,
                "total": 0,
                "recent_unlocks": [],
                "last_achievement_at": None,
            }

        achievements = await client.async_get_player_achievements(steamid64, appid)
        earned_achievements = [a for a in achievements if a.get("achieved")]
        earned_achievements.sort(key=lambda a: a.get("unlocktime") or 0, reverse=True)
        unlocks = [
            {
                "name": display_names.get(a.get("apiname"), a.get("apiname")),
                "description": descriptions.get(a.get("apiname")),
                "unlocked_at": (
                    datetime.fromtimestamp(a["unlocktime"], tz=UTC).isoformat()
                    if a.get("unlocktime")
                    else None
                ),
                "icon_url": icons.get(a.get("apiname")),
            }
            for a in earned_achievements
        ]
        # Most recent achievement unlock, if any -- Steam's own analog to
        # Xbox's last-played timestamp / PSN's last-trophy-earned timestamp
        # (see _scan_steam's use of this as that game's _activity_ts).
        # earned_achievements is already sorted newest-first above, so this
        # is free; None for a game with zero achievements earned yet, same
        # as a game with no achievements at all.
        last_achievement_at = (
            datetime.fromtimestamp(
                earned_achievements[0]["unlocktime"], tz=UTC
            ).isoformat()
            if earned_achievements and earned_achievements[0].get("unlocktime")
            else None
        )
        return {
            "earned": len(earned_achievements),
            "total": total,
            "recent_unlocks": unlocks[:RECENT_UNLOCKS_LIMIT],
            "all_unlocks": unlocks,
            "last_achievement_at": last_achievement_at,
        }
    except AuthError as e:
        _LOGGER.warning(
            "[Gaming Status] Steam rejected the API key fetching achievements "
            "for appid %s -- it may be invalid or revoked: %s",
            appid,
            e,
        )
        return None
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Steam achievement fetch failed for appid %s: %s", appid, e
        )
        return None


async def resolve_psn_title_id(hass, npsso, account_id):
    """Resolves the PSN `npTitleId` for whatever the account is currently
    playing, via one lightweight get_presence() call -- works identically
    for the account owner or any tracked friend (see psn_client.py). Never
    raises; returns None if presence isn't visible this cycle or no game
    title info is present."""
    if not npsso or not account_id:
        return None
    try:
        client = _get_psn_client(hass, npsso)
        presence = await client.async_get_presence(account_id)
        if not presence:
            return None
        titles = ((presence.get("basicPresence") or {}).get("gameTitleInfoList")) or []
        return titles[0].get("npTitleId") if titles else None
    except AuthError as e:
        _LOGGER.warning(
            "[Gaming Status] PSN rejected the request resolving a title_id -- "
            "the NPSSO cookie may have expired and need replacing: %s",
            e,
        )
        return None
    except Exception as e:
        _LOGGER.debug("[Gaming Status] PSN presence/title_id resolution failed: %s", e)
        return None


async def fetch_psn_trophies(
    hass, npsso, account_id, game_name, title_id=None, include_recent_unlocks=False
):
    """Earned/total trophy counts (by tier) for one game on one PSN account,
    optionally with a bounded newest-first recent-unlocks list. Never raises
    -- returns None on any failure. Resolution order:

    1. If `title_id` is already known (resolved via a fresh get_presence()
       call in sensor.py), call the targeted, non-paginated
       trophy_titles_for_title lookup directly -- one request, works
       identically for the account owner or any tracked friend.
    2. Otherwise (presence didn't yield a usable title_id this cycle):
       check the in-memory {normalized_game_name: title_id} cache from a
       previous fallback resolution for this same game, and use that
       instead of scanning again.
    3. Only if neither of the above works: fall back to scanning the full
       trophyTitles list by name -- a rare path, and only ever hit once per
       distinct game per HA runtime (the resolved title_id gets cached for
       next time).

    `include_recent_unlocks` costs two EXTRA requests (see psn_client.py's
    async_get_title_trophies_with_progress -- individual trophy detail
    genuinely isn't available from the single summary call above) -- the
    caller should only set it when it actually wants the detail refreshed
    (e.g. the tier counts just changed), not on every recheck.
    """
    if not npsso or not account_id:
        return None
    try:
        client = _get_psn_client(hass, npsso)
        cache_key = _normalize_game_name(game_name) if game_name else None

        entry = None
        if title_id:
            entry = await client.async_get_trophy_summary_for_title(
                account_id, title_id
            )
        elif cache_key and cache_key in PSN_TITLE_ID_CACHE:
            cached_title_id = PSN_TITLE_ID_CACHE[cache_key]
            PSN_TITLE_ID_CACHE.move_to_end(cache_key)
            entry = await client.async_get_trophy_summary_for_title(
                account_id, cached_title_id
            )

        if entry is None and cache_key:
            # Rare fallback -- full list scan, name-matched. Only reached
            # when presence-based title_id resolution isn't available.
            titles = await client.async_get_trophy_titles(account_id)
            for candidate in titles:
                if (
                    _normalize_game_name(candidate.get("trophyTitleName") or "")
                    == cache_key
                ):
                    entry = candidate
                    break

        if entry is None:
            return None

        if cache_key and title_id:
            PSN_TITLE_ID_CACHE[cache_key] = title_id
            PSN_TITLE_ID_CACHE.move_to_end(cache_key)
            if len(PSN_TITLE_ID_CACHE) > MAX_ENRICHMENT_CACHE_SIZE:
                PSN_TITLE_ID_CACHE.popitem(last=False)

        earned = entry.get("earnedTrophies") or {}
        defined = entry.get("definedTrophies") or {}
        result = {
            "earned": {
                k: int(earned.get(k, 0))
                for k in ("bronze", "silver", "gold", "platinum")
            },
            "total": {
                k: int(defined.get(k, 0))
                for k in ("bronze", "silver", "gold", "platinum")
            },
            "recent_unlocks": [],
        }

        # Prefer the caller's own already-known title_id over re-deriving it
        # from this response -- confirmed live that PSN's single-title
        # npTitleIds-filtered trophyTitles lookup can omit npCommunicationId
        # from the returned entry for some titles, even though the exact
        # same ID was just used to filter for it. When that happens the
        # entry-derived value is silently None/falsy, the guard below skips
        # the detail fetch entirely, and recent_unlocks stays permanently
        # empty with zero errors anywhere (aggregate counts still come from
        # this same entry and stay correct, masking the gap). Only the
        # fallback full-listing branch above (no explicit title_id) has to
        # rely on entry.get(...) alone, since that response is confirmed to
        # always carry the field.
        np_communication_id = entry.get("npCommunicationId") or title_id
        if include_recent_unlocks and not np_communication_id:
            _LOGGER.debug(
                "[Gaming Status] PSN trophy detail skipped for %s -- no "
                "npCommunicationId available from either the response or "
                "the caller",
                game_name,
            )
        if include_recent_unlocks and np_communication_id:
            # PS5-native titles are registered under a different trophy-set
            # generation ("trophy2") than PS4/PS3/Vita-era titles ("trophy")
            # -- confirmed live that querying with the wrong one 404s this
            # detail endpoint even though the tier-count summary above
            # (this same `entry`) doesn't care and always succeeds. The
            # summary response carries which generation this title actually
            # uses; fall back to the older default only if it's absent.
            np_service_name = entry.get("npServiceName") or "trophy"
            trophies = await client.async_get_title_trophies_with_progress(
                account_id, np_communication_id, np_service_name=np_service_name
            )
            # Only require "earned" -- Sony's per-trophy detail endpoint
            # (which this list comes from) is known to sometimes lag behind
            # the tier-count summary endpoint (which the aggregate earned/
            # total counts above come from), so a trophy can be genuinely
            # earned before its own earned_at timestamp is populated here.
            # Excluding it entirely on a missing timestamp silently drops a
            # real unlock rather than just showing it undated.
            earned_trophies = [t for t in trophies if t.get("earned")]
            earned_trophies.sort(key=lambda t: t.get("earned_at") or "", reverse=True)
            result["all_unlocks"] = [
                {
                    "name": t.get("name"),
                    "description": t.get("description"),
                    "unlocked_at": t.get("earned_at"),
                    "tier": t.get("type"),
                    "icon_url": t.get("icon_url"),
                }
                for t in earned_trophies
            ]
            result["recent_unlocks"] = result["all_unlocks"][:RECENT_UNLOCKS_LIMIT]

        return result
    except AuthError as e:
        _LOGGER.warning(
            "[Gaming Status] PSN rejected the request fetching trophies for "
            "%s -- the NPSSO cookie may have expired and need replacing: %s",
            game_name,
            e,
        )
        return None
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] PSN trophy fetch failed for %s: %s", game_name, e
        )
        return None


async def fetch_xbox_achievements(
    hass, xbox_config_entry, oauth_session, xuid, recent_limit=None
):
    """Earned/total achievement counts + a bounded newest-first
    recent-unlocks list for whatever `xuid` is currently playing, reusing
    the official xbox integration's own OAuth session (see
    utils.resolve_xbox_entry_and_session / xbox_client.py) instead of a
    separate credential. Never raises; returns None on any failure
    (presence not visible, no game currently playing, API error)."""
    if not xbox_config_entry or not oauth_session or not xuid:
        return None
    try:
        from . import xbox_client

        client = xbox_client.get_xbox_client(hass, xbox_config_entry, oauth_session)
        title_id = await xbox_client.async_get_current_title_id(client, xuid)
        if not title_id:
            return None
        return await xbox_client.async_get_achievements(
            client, xuid, title_id, recent_limit=recent_limit or RECENT_UNLOCKS_LIMIT
        )
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Xbox achievement fetch failed for xuid %s: %s", xuid, e
        )
        return None


async def fetch_xbox_title_achievement_counts(
    hass, xbox_config_entry, oauth_session, xuid, title_id, recent_limit=0
):
    """Authoritative earned/total achievement counts (plus, when
    recent_limit > 0, a bounded newest-first recent-unlocks list) for one
    specific, already-known title_id -- unlike fetch_xbox_achievements,
    this never resolves "currently playing" (the title may not be running
    at all). Used by library_scan.py both as a fallback for titles where
    the title-history endpoint's own totalAchievements field is
    live-confirmed unreliable (observed 0 for titles with nonzero
    currentAchievements, recent_limit=0 there -- unchanged), and as the
    per-title detail call for delta-detected/backfilled achievement
    history (recent_limit=RECENT_UNLOCKS_LIMIT there). Never raises;
    returns None on any failure."""
    if not xbox_config_entry or not oauth_session or not xuid or not title_id:
        return None
    try:
        from . import xbox_client

        client = xbox_client.get_xbox_client(hass, xbox_config_entry, oauth_session)
        return await xbox_client.async_get_achievements(
            client, xuid, title_id, recent_limit=recent_limit
        )
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Xbox per-title achievement fetch failed for xuid %s title %s: %s",
            xuid,
            title_id,
            e,
        )
        return None


async def fetch_steam_owned_games(hass, api_key, steamid64):
    """Full-library-scan source for Steam -- every game the account owns.
    Never raises; returns (games, error) -- error is None on success, or a
    human-readable description of what went wrong (rate limited, bad key,
    the account's "Game details" privacy toggle, network error) so a
    genuine API failure can be told apart from an account that legitimately
    owns zero games."""
    if not api_key or not steamid64:
        return [], None
    try:
        client = _get_steam_client(hass, api_key)
        return await client.async_get_owned_games(steamid64), None
    except ApiError as e:
        _LOGGER.debug(
            "[Gaming Status] Steam owned-games fetch failed for %s: %s", steamid64, e
        )
        return [], str(e)
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Steam owned-games fetch failed for %s: %s", steamid64, e
        )
        return [], f"{type(e).__name__}: {e}"


async def fetch_xbox_title_history(hass, xbox_config_entry, oauth_session, xuid):
    """Full-library-scan source for Xbox -- one non-paginated call already
    returns every title's achievement/gamerscore summary (see
    xbox_client.async_get_title_history). Never raises; returns (titles,
    error) -- see fetch_steam_owned_games for why error matters."""
    if not xbox_config_entry or not oauth_session or not xuid:
        return [], None
    try:
        from . import xbox_client

        client = xbox_client.get_xbox_client(hass, xbox_config_entry, oauth_session)
        return await xbox_client.async_get_title_history(hass, client, xuid), None
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Xbox title history fetch failed for %s: %s", xuid, e
        )
        return [], f"{type(e).__name__}: {e}"


async def fetch_psn_full_library(hass, npsso, account_id):
    """Full-library-scan source for PlayStation -- every title with a
    trophy list, tier counts included. Never raises; returns (titles,
    error) -- see fetch_steam_owned_games for why error matters."""
    if not npsso or not account_id:
        return [], None
    try:
        client = _get_psn_client(hass, npsso)
        return await client.async_get_trophy_titles(account_id), None
    except ApiError as e:
        _LOGGER.debug(
            "[Gaming Status] PSN full trophy-titles fetch failed for %s: %s",
            account_id,
            e,
        )
        return [], str(e)
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] PSN full trophy-titles fetch failed for %s: %s",
            account_id,
            e,
        )
        return [], f"{type(e).__name__}: {e}"


def _epic_iso(value):
    """Epic's unlockDate (e.g. 2023-11-25T22:01:29.670Z) as a UTC ISO string,
    matching the other platforms' unlocked_at format. None if unparseable."""
    if not value:
        return None
    try:
        parsed = parser.isoparse(str(value))
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def build_epic_unlocks(definitions, unlocks):
    """Join Epic unlock records with their definitions into the shared
    recent-unlocks shape, newest first. Returns (every unlock,
    last_achievement_at)."""
    achievements = (definitions or {}).get("achievements") or {}
    rows = []
    for unlock in unlocks or []:
        meta = achievements.get(unlock.get("name")) or {}
        rows.append(
            {
                "name": meta.get("title") or unlock.get("name"),
                "description": meta.get("description") or None,
                "unlocked_at": _epic_iso(unlock.get("unlocked_at")),
                "icon_url": meta.get("icon_url"),
            }
        )
    rows.sort(key=lambda r: r["unlocked_at"] or "", reverse=True)
    last = rows[0]["unlocked_at"] if rows else None
    return rows, last


def _remember_epic_sandbox(game_name, sandbox_id):
    key = _normalize_game_name(game_name)
    if not key or not sandbox_id:
        return
    EPIC_SANDBOX_CACHE[key] = sandbox_id
    EPIC_SANDBOX_CACHE.move_to_end(key)
    if len(EPIC_SANDBOX_CACHE) > MAX_ENRICHMENT_CACHE_SIZE:
        EPIC_SANDBOX_CACHE.popitem(last=False)


def match_epic_profile_game(game_name, profile_games):
    """Find the running game among the profile's games by normalized title
    (exact, also trying the display-formatted title). None if no match --
    deliberately no fuzzy/prefix matching, since sequels (Borderlands 2 vs
    3) would cross-match."""
    candidates = {
        _normalize_game_name(game_name),
        _normalize_game_name(_format_game_name_for_display(game_name)),
    }
    candidates.discard("")
    for game in profile_games or []:
        title = game.get("title") or ""
        if (
            _normalize_game_name(title) in candidates
            or _normalize_game_name(_format_game_name_for_display(title)) in candidates
        ):
            return game
    return None


async def fetch_epic_achievements(hass, account_id, game_name, sandbox_id=None):
    """Earned/total counts plus a newest-first recent-unlocks list for the
    Epic game currently being played. Never raises -- returns None when the
    account/game can't be resolved, the game has no Epic achievements, or
    anything fails.

    The game is identified by, in order: an explicit sandbox_id (from the
    Agent), a previously learned title -> sandbox mapping, or an exact title
    match against the player's public profile. A game the player hasn't
    unlocked anything in yet isn't on the profile, so without the Agent's ID
    it only starts matching after its first unlock -- each recheck re-reads
    the profile, so that first unlock is still caught.
    """
    if not account_id or not game_name:
        return None
    try:
        client = _get_epic_client(hass)
        key = _normalize_game_name(game_name)
        if not sandbox_id and key in EPIC_SANDBOX_CACHE:
            sandbox_id = EPIC_SANDBOX_CACHE[key]
            EPIC_SANDBOX_CACHE.move_to_end(key)

        profile_game = None
        if not sandbox_id:
            profile = await client.async_get_profile(account_id)
            profile_game = match_epic_profile_game(game_name, profile["games"])
            if profile_game is None:
                return None
            sandbox_id = profile_game["sandbox_id"]

        definitions = await client.async_get_definitions(sandbox_id)
        if definitions is None:
            return None
        _remember_epic_sandbox(game_name, sandbox_id)

        unlocks = await client.async_get_player_unlocks(
            account_id, definitions["product_id"]
        )
        rows, last = build_epic_unlocks(definitions, unlocks)
        return {
            "earned": len(unlocks),
            "total": definitions.get("total") or 0,
            "recent_unlocks": rows[:RECENT_UNLOCKS_LIMIT],
            "all_unlocks": rows,
            "last_achievement_at": last,
        }
    except ApiError as e:
        _LOGGER.debug(
            "[Gaming Status] Epic achievement fetch failed for %s: %s", game_name, e
        )
        return None
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Epic achievement fetch failed for %s: %s", game_name, e
        )
        return None


async def fetch_epic_library(hass, account_id):
    """Full-library-scan source for Epic -- every game on the public profile
    with achievement progress. Never raises; returns (games, error,
    display_name) -- see fetch_steam_owned_games for why error matters.
    display_name is the profile's Epic name (None when the fetch failed)."""
    if not account_id:
        return [], None, None
    try:
        profile = await _get_epic_client(hass).async_get_profile(account_id)
        display_name = profile.get("display_name")
        return (
            profile["games"],
            None,
            display_name.strip() or None if isinstance(display_name, str) else None,
        )
    except ApiError as e:
        _LOGGER.debug("[Gaming Status] Epic profile fetch failed: %s", e)
        return [], str(e), None
    except Exception as e:
        _LOGGER.debug("[Gaming Status] Epic profile fetch failed: %s", e)
        return [], f"{type(e).__name__}: {e}", None


async def fetch_epic_game_unlocks(hass, account_id, sandbox_id):
    """Every unlock for one Epic game (library-scan history backfill).
    Never raises; returns (unlocks, last_achievement_at) or
    (None, None) on failure / no Epic achievements."""
    if not account_id or not sandbox_id:
        return None, None
    try:
        client = _get_epic_client(hass)
        definitions = await client.async_get_definitions(sandbox_id)
        if definitions is None:
            return None, None
        unlocks = await client.async_get_player_unlocks(
            account_id, definitions["product_id"]
        )
        return build_epic_unlocks(definitions, unlocks)
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] Epic unlock fetch failed for sandbox %s: %s",
            sandbox_id,
            e,
        )
        return None, None


def build_gog_unlocks(achievements):
    """A GOG game's unlocked achievements in the shared recent-unlocks
    shape, newest first. Returns (every unlock, last_achievement_at)."""
    rows = [
        {
            "name": a.get("name"),
            "description": a.get("description"),
            "unlocked_at": a.get("unlocked_at"),
            "icon_url": a.get("icon_url"),
        }
        for a in achievements or []
        if a.get("unlocked")
    ]
    rows.sort(key=lambda r: r["unlocked_at"] or "", reverse=True)
    last = rows[0]["unlocked_at"] if rows else None
    return rows, last


def _remember_gog_game(game_name, game_id):
    key = _normalize_game_name(game_name)
    if not key or not game_id:
        return
    GOG_GAME_ID_CACHE[key] = str(game_id)
    GOG_GAME_ID_CACHE.move_to_end(key)
    if len(GOG_GAME_ID_CACHE) > MAX_ENRICHMENT_CACHE_SIZE:
        GOG_GAME_ID_CACHE.popitem(last=False)


async def fetch_gog_achievements(hass, username, game_name, game_id=None):
    """Earned/total counts plus a newest-first recent-unlocks list for the
    GOG game currently being played. Never raises -- returns None when the
    profile/game can't be resolved, the game has no GOG achievements, or
    anything fails.

    The game is identified by, in order: an explicit game_id (from the
    Agent), a previously learned title -> id mapping, or an exact title
    match against the player's games list (every owned game, so this works
    before the first unlock too)."""
    from .const import GOG_LIBRARY_CACHE_SECONDS

    if not username or not game_name:
        return None
    try:
        client = _get_gog_client(hass)
        key = _normalize_game_name(game_name)
        if not game_id and key in GOG_GAME_ID_CACHE:
            game_id = GOG_GAME_ID_CACHE[key]
            GOG_GAME_ID_CACHE.move_to_end(key)

        if not game_id:
            library = await client.async_get_library(
                username, max_age=GOG_LIBRARY_CACHE_SECONDS
            )
            # Same exact-title matcher as Epic (no fuzzy matching, so
            # sequels can't cross-match).
            match = match_epic_profile_game(game_name, library["games"])
            if match is None:
                return None
            if not match.get("achievement_support"):
                _remember_gog_game(game_name, match["id"])
                return None
            game_id = match["id"]

        result = await client.async_get_game_achievements(username, game_id)
        _remember_gog_game(game_name, game_id)
        if not result["total"]:
            return None
        rows, last = build_gog_unlocks(result["achievements"])
        return {
            "earned": result["earned"],
            "total": result["total"],
            "recent_unlocks": rows[:RECENT_UNLOCKS_LIMIT],
            "all_unlocks": rows,
            "last_achievement_at": last,
        }
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] GOG achievement fetch failed for %s: %s",
            game_name,
            redact_account_ids(str(e)),
        )
        return None


async def fetch_gog_library(hass, username):
    """Full-library-scan source for GOG -- every game on the public
    profile. Never raises; returns (library, error), where library is
    {"owned_count", "games"} or None -- see fetch_steam_owned_games for why
    error matters."""
    if not username:
        return None, None
    try:
        return await _get_gog_client(hass).async_get_library(username), None
    except ApiError as e:
        _LOGGER.debug("[Gaming Status] GOG games list fetch failed: %s", e)
        return None, str(e)
    except Exception as e:
        _LOGGER.debug("[Gaming Status] GOG games list fetch failed: %s", e)
        return None, f"{type(e).__name__}: {e}"


async def fetch_gog_game_achievements(hass, username, game_id):
    """One GOG game's achievements (library-scan counts and history
    backfill). Never raises; returns {"earned", "total", "recent_unlocks"}
    or None on failure."""
    if not username or not game_id:
        return None
    try:
        result = await _get_gog_client(hass).async_get_game_achievements(
            username, game_id
        )
    except Exception as e:
        _LOGGER.debug(
            "[Gaming Status] GOG achievement fetch failed for game %s: %s",
            game_id,
            redact_account_ids(str(e)),
        )
        return None
    rows, _last = build_gog_unlocks(result["achievements"])
    return {
        "earned": result["earned"],
        "total": result["total"],
        "recent_unlocks": rows[:RECENT_UNLOCKS_LIMIT],
        "all_unlocks": rows,
    }


async def fetch_and_cache_image(hass, remote_url, file_name):
    """Generic helper to cache any remote image locally."""
    # Same-origin relative path -- see fetch_game_assets.
    base_url = ""

    cache_dir = Path(hass.config.path("www/gaming_status_cache"))

    # 1. Safely wrap the mkdir command to avoid kwarg TypeErrors
    def _ensure_dir():
        if not cache_dir.exists():
            cache_dir.mkdir(parents=True, exist_ok=True)

    await hass.async_add_executor_job(_ensure_dir)

    # The allowed charset has no path separators, so the only way this
    # could still escape cache_dir as a single path segment is "." or
    # ".." verbatim -- checked directly (no filesystem I/O needed) rather
    # than resolving the path, which would be a blocking call here.
    safe_file_name = re.sub(r"[^a-zA-Z0-9._]", "_", file_name)
    if safe_file_name in (".", ".."):
        _LOGGER.error("Refusing to cache avatar to an unsafe path: %s", file_name)
        return remote_url
    file_path = cache_dir / safe_file_name

    # 2. Return immediately if already cached
    if await hass.async_add_executor_job(file_path.exists):
        return f"{base_url}/local/gaming_status_cache/{safe_file_name}"

    # 3. Download and save
    try:
        if not await is_public_url(hass, remote_url):
            _LOGGER.warning(
                "Refusing to fetch avatar: URL does not resolve to a public host"
            )
            return remote_url

        session = async_get_clientsession(hass)
        img_bytes = await _fetch_public_image(hass, session, remote_url, 10)
        if img_bytes is not None:
            # Safely wrap the file writing command
            def _write_img():
                file_path.write_bytes(img_bytes)

            await hass.async_add_executor_job(_write_img)
            return f"{base_url}/local/gaming_status_cache/{safe_file_name}"
    except Exception as e:
        _LOGGER.error("Failed to cache avatar %s: %s", remote_url, e)

    return remote_url  # Fallback to remote if download fails


def get_base_game_name(full_name):
    if not full_name:
        return full_name
    full_name_str = str(full_name)
    if " - Playing" in full_name_str:
        full_name_str = full_name_str.split(" - Playing", maxsplit=1)[0]
    elif " – Playing" in full_name_str:
        full_name_str = full_name_str.split(" – Playing")[0]
    elif " Playing " in full_name_str:
        full_name_str = full_name_str.split(" Playing ")[0]
    elif " - In The Menus" in full_name_str:
        full_name_str = full_name_str.split(" - In The Menus")[0]
    return full_name_str.strip()


def _get_gamertag_from_entity(source_entity_id, platform):
    try:
        object_id = source_entity_id.split(".")[1]
        if platform == "steam" and object_id.startswith("steam_"):
            return object_id[6:]
        if platform == "xbox" and "_status" in object_id:
            return object_id.split("_status")[0]
        if platform == "playstation":
            if object_id.endswith("_now_playing"):
                return object_id[: -len("_now_playing")]
            if "_online_status" in object_id:
                return object_id.split("_online_status")[0]
            if "_onlinestatus" in object_id:
                return object_id.split("_onlinestatus")[0]
    except (IndexError, AttributeError):
        pass
    try:
        return source_entity_id.split(".")[1]
    except (IndexError, AttributeError):
        return "unknown"


def _format_time(seconds):
    if not seconds or seconds < 0:
        return "0m"
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def top_n_games(breakdown, n=10):
    """Sort a {game: seconds} breakdown descending and return the top n as
    [{"game": ..., "hours": ...}, ...]. Shared by the platform and master
    sensors so their all-time rankings can't independently drift."""
    if not breakdown:
        return []
    ranked = sorted(breakdown.items(), key=lambda item: item[1], reverse=True)
    return [
        {"game": game, "hours": round(seconds / 3600, 1)}
        for game, seconds in ranked[:n]
    ]


def case_variant_spellings(seconds_by_name, preferred=()):
    """For game names that differ only by capitalization (e.g. "Roblox" on
    one platform, "ROBLOX" on another), map every spelling to the one they
    should all be shown as. Names with no case variant are left out of the
    result, so an empty dict means nothing needs merging.

    The chosen spelling is, in order: one listed in `preferred` (the Title
    Override display names, so a spelling the user picked always wins), the
    one with the most seconds in `seconds_by_name`, then the first one seen.
    """
    groups = {}
    for name, seconds in seconds_by_name.items():
        if isinstance(name, str):
            groups.setdefault(name.casefold(), []).append((name, seconds or 0))
    preferred = set(preferred)
    spellings = {}
    for variants in groups.values():
        if len(variants) < 2:
            continue
        best = max(
            enumerate(variants),
            key=lambda iv: (iv[1][0] in preferred, iv[1][1], -iv[0]),
        )[1][0]
        for name, _seconds in variants:
            spellings[name] = best
    return spellings


def merge_case_variants(seconds_by_name, spellings):
    """Re-key a {game: seconds} dict through case_variant_spellings' map,
    summing the seconds of spellings that collapse onto the same name."""
    if not spellings:
        return seconds_by_name
    merged = {}
    for name, seconds in seconds_by_name.items():
        key = spellings.get(name, name)
        merged[key] = merged.get(key, 0) + seconds
    return merged


_TRADEMARK_SYMBOLS_RE = re.compile(r"[™®©]")
# Includes both the plain ASCII apostrophe and the curly/smart quote
# variants -- live-confirmed that different Xbox title_ids for what's
# conceptually the same franchise (e.g. separate SKUs/editions) can report
# an otherwise-identical name with different apostrophe characters (e.g.
# "Tom Clancy's" vs "Tom Clancy's"), which would otherwise silently defeat
# Title Overrides and every other lookup keyed on this normalization.
_NORMALIZE_GAME_NAME_RE = re.compile(r"[,:\-™®©'‘’]")


def _format_game_name_for_display(game_name):
    if not game_name:
        return game_name
    clean_name = " ".join(str(game_name).split())

    # Strip a " - Subtitle" suffix and trademark symbols BEFORE the Title
    # Overrides lookup, not after -- a raw name that differs from the user's
    # configured override only by an edition/bundle suffix (e.g. "Tom
    # Clancy's The Division 2 - Warlords of New York Edition", which some
    # platforms track as a distinct title from the base game) would
    # otherwise normalize to a longer string that never matches a plain
    # "Tom Clancy's The Division 2" override, silently leaving it
    # unrenamed even though this same cleanup would have stripped the exact
    # suffix a moment later.
    if " - " in clean_name:
        candidate = clean_name.split(" - ")[0].strip()
        if candidate.count("(") == candidate.count(")"):
            clean_name = candidate
        # else: the " - " is nested inside an unclosed parenthetical (e.g.
        # Xbox's own "(BATTLEMODE - PC)"-style mode annotations) rather
        # than a genuine title/subtitle separator -- leave the name
        # untouched instead of guessing, so a Title Override can be
        # configured against the full, unmangled string if needed.
    clean_name = _TRADEMARK_SYMBOLS_RE.sub("", clean_name).strip()

    clean_name = GAME_TITLE_OVERRIDES.get(_normalize_game_name(clean_name), clean_name)

    for pattern in COMPILED_TITLE_CLEANUPS:
        clean_name = pattern.sub("", clean_name).strip()

    clean_name = " ".join(clean_name.split())
    return clean_name


def _normalize_game_name(game_name):
    """
    Canonical matching key: lowercased, with commas/colons/dashes/trademark
    symbols removed and whitespace collapsed. Used everywhere a game title
    needs to be compared or looked up (overrides, artwork maps, ratings,
    cross-platform same-game detection, cache/filename keys) so punctuation
    differences never cause a mismatch.
    """
    if not game_name:
        return ""
    clean = _NORMALIZE_GAME_NAME_RE.sub("", str(game_name).lower())
    return " ".join(clean.split())


def parse_achievement_store_overrides(raw):
    """Parse a player's Achievement Store Overrides text: one "Game = Store"
    per line. Returns (entries, malformed): entries is a list of {"game",
    "store"} ("store" a key of ACHIEVEMENT_STORE_LABELS), and malformed is
    True if any non-blank line couldn't be read. The store is taken after
    the LAST "=", so a title containing one still works."""
    from .const import ACHIEVEMENT_STORE_ALIASES

    entries = []
    malformed = False
    for raw_line in str(raw or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "=" not in line:
            malformed = True
            continue
        game, store_text = line.rsplit("=", 1)
        game = game.strip()
        store = ACHIEVEMENT_STORE_ALIASES.get(" ".join(store_text.split()).casefold())
        if not game or not store:
            malformed = True
            continue
        entries.append({"game": game, "store": store})
    return entries, malformed


def format_achievement_store_overrides(entries):
    """A player's saved overrides back as the text the settings form shows."""
    from .const import ACHIEVEMENT_STORE_LABELS

    lines = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        store = ACHIEVEMENT_STORE_LABELS.get(entry.get("store"))
        game = entry.get("game")
        if store and game:
            lines.append(f"{game} = {store}")
    return "\n".join(lines)


# {player name casefolded: {normalized game: store key}}. Populated at setup
# from each player's PLAYER_ACHIEVEMENT_STORE_OVERRIDES, like
# GAME_TITLE_OVERRIDES; empty means no overrides, and nothing changes.
ACHIEVEMENT_STORE_OVERRIDES = {}


def load_achievement_store_overrides(players):
    """Build ACHIEVEMENT_STORE_OVERRIDES from the players option. Each game
    is keyed both as typed and as its Title Override display name, so either
    spelling matches the name sensors record unlocks under -- call this
    after GAME_TITLE_OVERRIDES is set."""
    from .const import ACHIEVEMENT_STORE_LABELS, PLAYER_ACHIEVEMENT_STORE_OVERRIDES

    overrides = {}
    for player, data in (players or {}).items():
        if not isinstance(data, dict):
            continue
        per_player = {}
        for entry in data.get(PLAYER_ACHIEVEMENT_STORE_OVERRIDES) or []:
            if not isinstance(entry, dict):
                continue
            store = entry.get("store")
            game = entry.get("game")
            if store not in ACHIEVEMENT_STORE_LABELS or not game:
                continue
            key = _normalize_game_name(game)
            per_player[key] = store
            display = GAME_TITLE_OVERRIDES.get(key)
            if display:
                per_player[_normalize_game_name(display)] = store
        if per_player:
            overrides[str(player).casefold()] = per_player
    return overrides


def achievement_store_override(owner_name, game):
    """The store key this player's achievements for a game are overridden
    to, or None."""
    if not game or not ACHIEVEMENT_STORE_OVERRIDES:
        return None
    own = ACHIEVEMENT_STORE_OVERRIDES.get(str(owner_name or "").casefold())
    if not own:
        return None
    return own.get(_normalize_game_name(game))


def cache_file_prefix(game_name):
    """The on-disk filename stem for a game's cached artwork, e.g.
    "marvels_guardians_of_the_galaxy" -> ..._grid.png/_hero.jpg/etc.

    Deliberately shared by the writer (fetch_game_assets, which saves the
    files) and every reader (sensor.py's _scan_local_disk, which finds them
    again to serve local fallbacks and extract the dominant colour) -- these
    were previously two separate copies of the same regex applied to
    DIFFERENT inputs, and the mismatch was invisible for almost every title.

    Normalizing FIRST is the load-bearing part. _normalize_game_name deletes
    apostrophes outright, while the slug regex below would turn one into an
    underscore, so "Marvel's Guardians of the Galaxy" resolved to
    "marvels_..." when written but "marvel_s_..." when read back. Punctuation
    sitting next to a space (a colon, a paren) happens to collapse to the
    same thing either way, which is why only mid-word apostrophes -- letters
    on both sides, nothing to collapse with -- ever diverged: those games
    silently never got a dominant colour, with no error logged anywhere.
    """
    normalized = _normalize_game_name(game_name)
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9]", "_", normalized)).strip("_")
    if slug or not normalized:
        return slug
    # No Latin letters or digits at all: every such game would share one file.
    return f"game_{hashlib.sha256(normalized.encode()).hexdigest()[:12]}"


def saved_art_files(cache_dir, game_name):
    """{"grid", "hero", "logo", "icon": its address} for a game's artwork
    that's already in the local cache folder, plus the file to take its main
    color from ("color_path" and "color_mtime"). Reads the disk, so run it in
    the executor."""
    res: dict = {}
    s_name = cache_file_prefix(game_name)
    # One directory listing instead of an exists() check per asset type x
    # extension.
    prefix = f"{s_name}_"
    try:
        with os.scandir(cache_dir) as it:
            names = {d.name for d in it if d.name.startswith(prefix)}
    except OSError:
        return res
    for sfx in ("grid", "hero", "logo", "icon"):
        for ext in sorted(_SAFE_IMAGE_EXTENSIONS):
            f_name = f"{s_name}_{sfx}.{ext}"
            if f_name not in names:
                continue
            path = Path(cache_dir) / f_name
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            # Same-origin relative path -- see fetch_game_assets.
            res[sfx] = f"/local/gaming_status_cache/{f_name}?v={int(mtime)}"
            if sfx == "hero" or (sfx == "grid" and "color_path" not in res):
                res["color_path"] = str(path)
                res["color_mtime"] = mtime
            break
    return res


def _is_same_base_game(name_a, name_b, prefix_words):
    if not prefix_words or prefix_words <= 0:
        return False
    words_a = _normalize_game_name(name_a).split()
    words_b = _normalize_game_name(name_b).split()
    if not words_a or not words_b:
        return False
    return words_a[:prefix_words] == words_b[:prefix_words]


def _safe_parse_datetime(value):
    if not value:
        return None
    try:
        dt_obj = value if isinstance(value, datetime) else parser.isoparse(str(value))
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=UTC)
        else:
            dt_obj = dt_obj.astimezone(UTC)
        return dt_obj
    except Exception:
        return None


def _elapsed_seconds(start, end):
    """Real seconds from start to end.

    Subtracting two aware datetimes that share a tzinfo object is wall-clock
    arithmetic in Python, so a span crossing a DST change comes out an hour
    off (negative across a fall-back). Timestamps are always absolute."""
    return end.timestamp() - start.timestamp()


def _relative_unit_delta(val, unit):
    """timedelta for "<val> <unit>" in a "Last seen ..." status ("5 minutes",
    "2 hrs", "1 month"), or None. Matched on how the unit word starts:
    checking for any letter in it read "seconds" as days (it has a "d"),
    "months" as minutes, and "weeks"/"years" as seconds."""
    unit = unit.strip(".,;:()")
    if unit.startswith("mo"):
        return timedelta(days=30 * val)
    if unit.startswith("mi") or unit == "m":
        return timedelta(minutes=val)
    if unit.startswith("h"):
        return timedelta(hours=val)
    if unit.startswith("d"):
        return timedelta(days=val)
    if unit.startswith("w"):
        return timedelta(weeks=val)
    if unit.startswith("y"):
        return timedelta(days=365 * val)
    if unit.startswith("s"):
        return timedelta(seconds=val)
    return None


def _parse_relative_time_from_status(status_text):
    if not status_text or isinstance(status_text, datetime):
        return None
    text = str(status_text).lower()
    if "last seen" not in text and "last online" not in text:
        return None
    try:
        now = dt_util.now()
        parts = text.split(" ")
        for i, part in enumerate(parts):
            if part.isdigit() and i + 1 < len(parts):
                delta = _relative_unit_delta(int(part), parts[i + 1])
                if delta:
                    return (now - delta).isoformat()
            if part[-1] in ["d", "h", "m", "s"] and part[:-1].isdigit():
                val, unit, delta = int(part[:-1]), part[-1], None
                if unit == "d":
                    delta = timedelta(days=val)
                elif unit == "h":
                    delta = timedelta(hours=val)
                elif unit == "m":
                    delta = timedelta(minutes=val)
                elif unit == "s":
                    delta = timedelta(seconds=val)
                if delta:
                    return (now - delta).isoformat()
    except Exception:
        return None
    return None


def _calculate_time_ago_v2(timestamp_val):
    if not timestamp_val:
        return None, "No TS"
    try:
        ts = _safe_parse_datetime(timestamp_val)
        if not ts:
            return None, "Parse Fail"
        now = dt_util.now()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=now.tzinfo)
        else:
            ts = ts.astimezone(now.tzinfo)

        seconds = int(_elapsed_seconds(ts, now))
        debug = f"Now:{int(now.timestamp())} - TS:{int(ts.timestamp())} = {seconds}s"

        if seconds < 0:
            return ("just now" if seconds > -60 else "in future"), debug
        if seconds < 60:
            return "just now", debug
        if seconds < 3600:
            return f"{seconds // 60}m ago", debug
        if seconds < 86400:
            return f"{seconds // 3600}h ago", debug
        return f"{seconds // 86400}d ago", debug
    except Exception as e:
        return None, f"Err: {e}"


def safe_url(url):
    if isinstance(url, str) and (url.startswith("http") or url.startswith("/")):
        return url
    return None


# Steam's API (GetSchemaForGame) still returns achievement icons on its legacy
# image hosts, which are missing icons added to a game recently -- 17 of
# Borderlands 4's 63 returned 404 there, while every one of them (and every
# older game's icon tested) loads from community_assets on
# shared.fastly.steamstatic.com, the host Steam's own site uses, under the
# same file name. Only the exact app-icon path is matched, so anything else
# passes through untouched.
_STEAM_LEGACY_ACHIEVEMENT_ICON_RE = re.compile(
    r"^https?://(?:steamcdn-a\.akamaihd\.net|cdn\.akamai\.steamstatic\.com"
    r"|cdn\.fastly\.steamstatic\.com)"
    r"/steamcommunity/public/images/apps/(\d+)/([0-9a-fA-F]+\.jpg)$"
)
STEAM_ACHIEVEMENT_ICON_BASE = (
    "https://shared.fastly.steamstatic.com/community_assets/images/apps/"
)


def steam_achievement_icon_url(url):
    """A Steam achievement icon URL moved to the host Steam's own site uses
    (see _STEAM_LEGACY_ACHIEVEMENT_ICON_RE). Anything else is returned as-is."""
    if not isinstance(url, str):
        return url
    match = _STEAM_LEGACY_ACHIEVEMENT_ICON_RE.match(url)
    if not match:
        return url
    return f"{STEAM_ACHIEVEMENT_ICON_BASE}{match.group(1)}/{match.group(2)}"


def repair_steam_achievement_icons(entries):
    """Rewrite the icon_url of saved achievement entries recorded with a
    legacy-host Steam icon, in place. Returns True if any changed."""
    changed = False
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        icon_url = entry.get("icon_url")
        fixed = steam_achievement_icon_url(icon_url)
        if fixed != icon_url:
            entry["icon_url"] = fixed
            changed = True
    return changed


def url_host_matches(url, domain):
    """Check whether url's hostname is domain or a subdomain of it (not just a substring match)."""
    if not isinstance(url, str):
        return False
    try:
        host = urlparse(url).hostname
    except ValueError:
        return False
    return bool(host) and (host == domain or host.endswith("." + domain))


_SAFE_IMAGE_EXTENSIONS = {
    "png",
    "jpg",
    "jpeg",
    "webp",
    "ico",
    "gif",
    "bmp",
    "tiff",
    "tif",
}

MAX_IMAGE_DOWNLOAD_BYTES = (
    25 * 1024 * 1024
)  # generous for any real cover/hero/logo/icon


async def _read_capped(resp, max_bytes=MAX_IMAGE_DOWNLOAD_BYTES):
    """Read a response body in chunks, aborting early (returning None) if
    it exceeds max_bytes -- avoids ever buffering a hostile/oversized
    response fully into memory, unlike checking the size after resp.read()."""
    content_length = resp.content_length
    if content_length is not None and content_length > max_bytes:
        return None
    chunks = []
    total = 0
    async for chunk in resp.content.iter_chunked(65536):
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


_MAX_IMAGE_REDIRECTS = 3


class ImageTooLargeError(Exception):
    """An image is over the size its caller asked for."""


async def _fetch_public_image(hass, session, url, request_timeout, max_bytes=None):
    """GET an image, following redirects by hand so every hop is checked
    with is_public_url *before* it's requested. aiohttp's own redirect
    handling would send the request to a private target first and only
    let us reject the response afterwards. Returns the bytes or None. With
    max_bytes, a larger image raises ImageTooLargeError, and isn't downloaded
    any further than that.

    Always fetched through public_fetch_session (the `session` argument is
    kept for callers' sake), so the connection itself can only go to the
    public addresses is_public_url approved."""
    session = public_fetch_session(hass)
    for _ in range(_MAX_IMAGE_REDIRECTS + 1):
        async with session.get(
            url, timeout=request_timeout, allow_redirects=False
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    return None
                url = str(resp.url.join(URL(location)))
                if not await is_public_url(hass, url):
                    return None
                continue
            if resp.status != 200:
                return None
            if max_bytes is None:
                return await _read_capped(resp)
            data = await _read_capped(resp, max_bytes)
            if data is None:
                raise ImageTooLargeError(url)
            return data
    return None


def safe_image_ext(url, default="png"):
    """Extract a safe file extension from a URL, rejecting anything that isn't a known image type."""
    try:
        raw = urlparse(url).path.rsplit(".", 1)[-1]
    except ValueError:
        return default
    raw = raw.lower()
    return raw if raw in _SAFE_IMAGE_EXTENSIONS else default


def _is_public_ip(addr) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    # is_global is a strict superset of the six checks this replaced for
    # every case EXCEPT multicast, which Python's ipaddress module counts as
    # "global" -- verified empirically (e.g. 224.0.0.1, ff0e::1) -- so it
    # needs its own check.
    return ip.is_global and not ip.is_multicast


class _PublicOnlyResolver(AbstractResolver):
    """Resolves like aiohttp's default resolver, but refuses a host with any
    non-public address. is_public_url checks a URL's host before it's
    fetched; this repeats that check on the addresses the connection
    actually uses, so a host whose DNS answer changes in between (DNS
    rebinding) can't steer the request into Home Assistant's own network."""

    def __init__(self) -> None:
        self._resolver = aiohttp.DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        hosts = await self._resolver.resolve(host, port, family)
        if not hosts or not all(_is_public_ip(h.get("host")) for h in hosts):
            raise OSError(f"{host} does not resolve to a public address")
        return hosts

    async def close(self) -> None:
        await self._resolver.close()


_PUBLIC_FETCH_SESSION_KEY = "gaming_status_public_fetch_session"


def public_fetch_session(hass):
    """The session that downloads images from URLs Gaming Status doesn't
    control (artwork, overrides, avatars): like Home Assistant's own, but
    it can only connect to public addresses (see _PublicOnlyResolver).
    Closed when Home Assistant shuts down."""
    session = hass.data.get(_PUBLIC_FETCH_SESSION_KEY)
    if session is not None and not session.closed:
        return session
    from homeassistant.util.ssl import client_context

    session = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            resolver=_PublicOnlyResolver(), ssl=client_context()
        ),
        headers={"User-Agent": SERVER_SOFTWARE},
    )
    hass.data[_PUBLIC_FETCH_SESSION_KEY] = session

    async def _close(_event) -> None:
        await session.close()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, _close)
    return session


async def is_public_url(hass, url):
    """Reject non-http(s) URLs and URLs whose host resolves to a private/loopback/link-local address, to prevent SSRF."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        hostname = parsed.hostname

        def _resolve():
            return {info[4][0] for info in socket.getaddrinfo(hostname, None)}

        addrs = await hass.async_add_executor_job(_resolve)
        return bool(addrs) and all(_is_public_ip(addr) for addr in addrs)
    except Exception:
        return False


# Images extraction already failed on, as {path: mtime}, so an unreadable
# file isn't decoded (and warned about) again on every sensor update. A file
# replaced since (newer mtime) is tried again.
_COLOR_FAILURES = {}


def extract_vibrant_color(image_path):
    """Extracts the most dominant vibrant color from an image, with a safe fallback."""
    try:
        mtime = Path(image_path).stat().st_mtime
    except OSError:
        mtime = None
    if mtime is not None and _COLOR_FAILURES.get(image_path) == mtime:
        return None
    try:
        from PIL import Image

        with Image.open(image_path) as source:
            _check_dimensions(source)
            # Only a 50x50 sample is needed: draft() lets a JPEG decode at a
            # fraction of its size, and thumbnail() shrinks the rest before
            # the conversion, instead of converting a full 4K hero first.
            source.draft("RGB", (100, 100))
            source.thumbnail((200, 200))
            img = source.convert("RGB")
        img = img.resize((50, 50))
        pixels = img.getdata()

        color_counts = {}
        fallback_r, fallback_g, fallback_b = 0, 0, 0
        total_pixels = 0

        for r, g, b in pixels:
            # Keep a running total for the fallback average
            fallback_r += r
            fallback_g += g
            fallback_b += b
            total_pixels += 1

            # Masking: Ignore pixels that are too dark, white, or grayscale
            max_val, min_val = max(r, g, b), min(r, g, b)
            saturation = max_val - min_val

            # Require minimum brightness and color saturation to be considered "vibrant"
            if max_val > 50 and min_val < 200 and saturation > 20:
                color = (
                    min(round(r / 15) * 15, 255),
                    min(round(g / 15) * 15, 255),
                    min(round(b / 15) * 15, 255),
                )
                color_counts[color] = color_counts.get(color, 0) + 1

        if not color_counts:
            # Fallback: If all pixels were filtered out, calculate the true average
            if total_pixels > 0:
                avg_r = int(fallback_r / total_pixels)
                avg_g = int(fallback_g / total_pixels)
                avg_b = int(fallback_b / total_pixels)
                return f"#{avg_r:02x}{avg_g:02x}{avg_b:02x}"
            return "#333333"  # Absolute fallback for completely broken images

        dominant_rgb = max(color_counts, key=color_counts.get)
        r, g, b = [min(c, 255) for c in dominant_rgb]
        return f"#{r:02x}{g:02x}{b:02x}"

    except Exception as e:
        if mtime is not None:
            if len(_COLOR_FAILURES) > 200:
                _COLOR_FAILURES.clear()
            _COLOR_FAILURES[image_path] = mtime
        _LOGGER.warning("Failed to extract vibrant color from %s: %s", image_path, e)
        return None


def get_cached_remote_url(game_name, asset_type="grid", *, require_remote_host=True):
    """
    Retrieve the cached asset URL for a game.

    By default (require_remote_host=True), only returns a remote URL: the
    SteamGridDB CDN URL itself, or -- when the art was downloaded to the
    local cache -- the remote URL it was originally fetched from, bypassing
    the locally-cached copy -- useful for cloud webhooks like Discord when Home Assistant
    lacks an external domain and local-to-external URL construction has
    already failed once (see GamingNotifier._make_external_url's own
    fallback use of this function).

    With require_remote_host=False, returns whatever is cached regardless
    of host (a local-cache-baked-in URL, a bare "/local/..." path, or a
    remote CDN URL) -- callers must run the result through
    GamingNotifier._make_external_url() themselves before handing it to a
    webhook, exactly as session start/stop notifications already do.
    """
    if not game_name:
        return None

    # ASSET_URL_CACHE is keyed by the normalized name (see fetch_game_assets),
    # not the raw display name this is usually called with.
    cache_key = _normalize_game_name(game_name)
    cache_entry = ASSET_URL_CACHE.get(cache_key)
    if not cache_entry:
        return None

    url = cache_entry.get(asset_type)
    if not url:
        return None
    if require_remote_host and not url_host_matches(url, "steamgriddb.com"):
        # Art served from the local cache -- hand back the remote URL it
        # was downloaded from (SteamGridDB or a user override) instead.
        return _ASSET_REMOTE_URLS.get(cache_key, {}).get(asset_type)

    return url
