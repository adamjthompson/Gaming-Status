"""Public (no-login) status page for Gaming Status.

Renders the SAME custom cards as the Gaming Status Cards repository
(https://github.com/adamjthompson/Gaming-Status-Cards), so the public page
and the user's own dashboards share one display codebase. Two
unauthenticated routes are served from Home Assistant's web server:

  /gaming_status/public              -- a small HTML shell that loads the
                                        cards script and lays the cards out
  /api/gaming_status/public.json     -- the page layout plus a filtered
                                        snapshot of entity states

The cards only ever read ``hass.states``, so the shell hands each card a
read-only stand-in ``hass`` object built from that snapshot. The snapshot
contains ONLY:
  * sensor/binary_sensor entities on the devices of players who have
    "Show on public page" enabled (Player Details), and
  * synthesized hub entities (players online / anyone gaming) counted
    over those public players only, so private players can't be inferred.
Attributes that could expose credentials, account ids, parental-control
data or (optionally) gamertags are stripped, as are image URLs a
logged-out browser can't load anyway.

Page layout mirrors a Lovelace dashboard view chosen in the "Public Page"
options menu, so it's designed with the cards' own visual editors: every
Gaming Status card on that view is shown with its exact config, in the same
sections and stacks at the same widths, other card types are skipped, cards pinned to a
non-public player are dropped, and the Game Management card is never
shown. With no view chosen, a built-in default layout is used, where
per-player cards are expanded once per public player and skipped for
players without the data they need.

aiohttp views can't be unregistered, so they're registered once per HA
run and look up the currently loaded entry on every request, returning
404 whenever the page is disabled or nobody is opted in.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import gzip
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import re
import secrets
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.json import json_bytes
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_PUBLIC_PAGE_GENERAL_CARDS,
    DEFAULT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
    DEFAULT_PUBLIC_PAGE_PLAYER_CARDS,
    DEFAULT_PUBLIC_PAGE_REQUIRE_KEY,
    DEFAULT_PUBLIC_PAGE_THEME_MODE,
    DEFAULT_PUBLIC_PAGE_TITLE,
    DOMAIN,
    HA_PLAYSTATION_NETWORK_DOMAIN,
    HA_XBOX_DOMAIN,
    OPT_PLAYERS,
    OPT_PUBLIC_PAGE_BASE_URL,
    OPT_PUBLIC_PAGE_CARDS_URL,
    OPT_PUBLIC_PAGE_ENABLED,
    OPT_PUBLIC_PAGE_GENERAL_CARDS,
    OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
    OPT_PUBLIC_PAGE_KEY,
    OPT_PUBLIC_PAGE_PLAYER_CARDS,
    OPT_PUBLIC_PAGE_REQUIRE_KEY,
    OPT_PUBLIC_PAGE_SHOW_FOOTER,
    OPT_PUBLIC_PAGE_SHOW_GAMERTAGS,
    OPT_PUBLIC_PAGE_SHOW_HEADER,
    OPT_PUBLIC_PAGE_SOURCE_VIEW,
    OPT_PUBLIC_PAGE_THEME,
    OPT_PUBLIC_PAGE_THEME_MODE,
    OPT_PUBLIC_PAGE_TITLE,
    PUBLIC_PAGE_DEFAULT_LAYOUT,
    PUBLIC_PAGE_THEME_DEFAULT,
    PUBLIC_PAGE_THEME_MODES,
)
from .device import (
    async_get_player_device,
    resolve_master_entity_id,
    safe_owner_slug,
)
from .history_api import RANGES, async_achievement_history, async_play_history
from .public_files import FONT_TYPES, PageFonts, find_page_fonts, local_file

_LOGGER = logging.getLogger(__name__)

PUBLIC_PAGE_URL = "/gaming_status/public"
PUBLIC_JSON_URL = "/api/gaming_status/public.json"
# Under the page's own path, so a proxy/tunnel rule allowing the page
# allows its icon too.
PUBLIC_ICON_URL = f"{PUBLIC_PAGE_URL}/icon.png"
PUBLIC_AVATAR_URL = f"{PUBLIC_PAGE_URL}/avatar"
# The cards and icon scripts, served under the page's own address so a proxy
# or tunnel that exposes only the page doesn't also need the paths they're
# installed at (which changed when the Marketplace replaced HACS).
PUBLIC_SCRIPT_URL = f"{PUBLIC_PAGE_URL}/script"
_CARDS_SCRIPT_NAME = "cards.js"
_ICONS_SCRIPT_NAME = "icons.js"
# The theme's fonts, served alongside the scripts so whatever passes those on
# (a proxy rule, Gaming Status Server) passes the fonts on too.
_FONTS_CSS_NAME = "fonts.css"
_ICON_PATH = Path(__file__).parent / "brand" / "icon.png"
PLAYER_OPT_PUBLIC = "show_on_public_page"

# Shown instead of the cards when no Gaming Status Cards script can be found.
# There's deliberately no CDN fallback: the page is served from Home
# Assistant's own origin, so any script it runs could read a logged-in
# owner's HA session -- it only runs the copy the owner installed (or chose
# with Cards script URL). Says exactly what's missing, then the owner's fix:
# installing from the Marketplace (or HACS) adds the dashboard resource it
# looks for; Cards script URL covers a copy it can't find by itself.
CARDS_MISSING_NOTICE = (
    "Gaming Status Cards needs to be installed to show this page. Owner: "
    "install it from the Marketplace, or HACS before Home Assistant 2026.11 "
    "(either adds it as a dashboard resource), or set Cards script URL in "
    "the public page settings."
)
_EXTRA_MODULE_URL_KEY = "frontend_extra_module_url"
MDI_FONT_CSS = (
    "https://cdn.jsdelivr.net/npm/@mdi/font@7.4.47/css/materialdesignicons.min.css"
)

_VIEWS_REGISTERED_KEY = f"{DOMAIN}_public_views_registered"
_CACHE_KEY = f"{DOMAIN}_public_cache"
# Per entity: the filtered attributes from the last payload build, reused
# while the entity's State object is unchanged. Library sensors carry a
# whole games list and rarely change, so most 30-second rebuilds would
# otherwise re-filter thousands of values for nothing.
_FILTER_CACHE_KEY = f"{DOMAIN}_public_filter_cache"
_CACHE_LOCK_KEY = f"{DOMAIN}_public_cache_lock"
_CACHE_BODY_KEY = f"{DOMAIN}_public_cache_body"
_CACHE_ENCODE_LOCK_KEY = f"{DOMAIN}_public_cache_encode_lock"
# The cards script file the current snapshot points at, or None when the
# page loads it from its original address instead.
_CARDS_FILE_KEY = f"{DOMAIN}_public_cards_file"
# The current snapshot's PageFonts.
_FONTS_KEY = f"{DOMAIN}_public_fonts"
CACHE_SECONDS = 30
# Cards with a Time Window that can be a month, a year, or all time.
_WINDOW_CARDS = {
    "gaming-status-weekly-activity-card",
    "gaming-status-chart-card",
    "gaming-status-game-chart-card",
    "gaming-status-donut-card",
    "gaming-status-leaderboard-card",
}
# The ones that can show achievements instead of playtime.
_ACHIEVEMENT_CARDS = {
    "gaming-status-weekly-activity-card",
    "gaming-status-chart-card",
    "gaming-status-game-chart-card",
}
# On this one, they're a metric.
_LEADERBOARD_CARD = "gaming-status-leaderboard-card"
_PLATFORMS_CARD = "gaming-status-donut-card"
# Always shows a year, with a bar for each day.
_CALENDAR_CARD = "gaming-status-calendar-card"
# Cards that never read a library sensor's games list.
_NO_GAMES_CARDS = {
    "gaming-status-card",
    "gaming-slideshow-card",
    "gaming-status-weekly-activity-card",
    "gaming-status-chart-card",
    "gaming-status-game-chart-card",
    "gaming-status-donut-card",
    "gaming-status-calendar-card",
    "gaming-status-recent-activity-card",
    "gaming-status-recent-sessions-card",
    "gaming-status-recent-achievements-card",
    "gaming-status-achievement-icons-card",
}
_QVALUE_RE = re.compile(r"\bq\s*=\s*([0-9.]+)", re.IGNORECASE)

# type -> (label for the options menu, per_player, data requirement)
# per_player cards are rendered once per public player via single_entity;
# the requirement lets the server skip players that would show an empty card.
PUBLIC_CARD_CATALOG: dict[str, tuple[str, bool, str | None]] = {
    "gaming-status-card": ("Player list (status)", False, None),
    "gaming-slideshow-card": ("Now playing slideshow", False, None),
    "gaming-status-gamercard-card": ("Gamercard (per player)", True, "library"),
    "gaming-status-stats-card": ("Stats (per player)", True, "library"),
    "gaming-status-weekly-activity-card": ("Weekly activity", False, None),
    "gaming-status-game-chart-card": ("Weekly games chart (per player)", True, None),
    "gaming-status-donut-card": ("Platform split", False, None),
    "gaming-status-leaderboard-card": ("Leaderboard", False, None),
    "gaming-status-calendar-card": ("Year calendar", False, None),
    "gaming-status-recent-sessions-card": ("Recent sessions", False, None),
    "gaming-status-recent-achievements-card": ("Recent achievements", False, None),
    "gaming-status-achievement-icons-card": ("Achievement icons", False, None),
    "gaming-status-library-card": ("Game library (per player)", True, "library"),
    "gaming-status-completion-tracker-card": (
        "100% completed games (per player)",
        True,
        "library_complete",
    ),
    "gaming-status-near-completion-card": (
        "Near completion (per player)",
        True,
        "library_near",
    ),
    "gaming-status-playstation-trophies-card": (
        "PlayStation trophies (per player)",
        True,
        "library_playstation",
    ),
}
# Cards that show a single platform (their "platform" option). The default
# layout adds one copy per platform the player has a library for.
_PER_PLATFORM_CARDS = {"gaming-status-gamercard-card"}
# Platforms the per-platform gamercards are added for. Epic isn't one (the
# gamercard has no Epic view, nor Ubisoft); the library card shows those tabs
# by itself whenever the player's library has games on them.
_LIBRARY_PLATFORMS = ("steam", "xbox", "playstation")
# Every platform with a library sensor (what the summary's old games list
# covered), for checks over a player's whole library.
_ALL_LIBRARY_PLATFORMS = ("steam", "xbox", "playstation", "epic", "ubisoft", "gog")

# Extra config for general cards on the default layout. The slideshow stays
# visible (showing its idle placeholder) rather than hiding when nobody's
# playing, so the page doesn't shift around.
_GENERAL_CARD_CONFIG: dict[str, dict[str, Any]] = {
    "gaming-slideshow-card": {"auto_hide": False},
    # The card defaults to the top 3.
    "gaming-status-leaderboard-card": {"max_players": "10"},
    # Labels for cards that have no heading of their own by default.
    "gaming-status-donut-card": {"title": "Platform Split"},
    "gaming-status-weekly-activity-card": {"title": "Weekly Stats"},
    "gaming-status-calendar-card": {"title": "Year in Games"},
    "gaming-status-recent-achievements-card": {"title": "Recent Achievements"},
    "gaming-status-recent-sessions-card": {"title": "Recent Sessions"},
}

_LIBRARY_CARD = "gaming-status-library-card"
# Extra config for per-player cards on the default layout (the near
# completion card always shows as a list; its own default is 12 games).
# The Stats card's headings are off by default, and this layout has no
# setting to turn them on, so it does so itself.
_PLAYER_CARD_CONFIG: dict[str, dict[str, Any]] = {
    "gaming-status-near-completion-card": {"max_games": 5},
    "gaming-status-stats-card": {"show_group_headings": True},
}
# Cards that show gamertags when Show gamertags is on (default layout).
_GAMERTAG_CARDS = {"gaming-status-card", "gaming-status-gamercard-card"}

# Never allowed on a public page, even if it's on the mirrored view: it calls services
# that edit/delete history.
# The Parental Controls card shows nothing here, so its settings aren't sent.
_FORBIDDEN_CARD_TYPES = {
    "gaming-status-game-management-card",
    "gaming-status-parental-controls-card",
}

# Attribute keys never sent publicly. Pattern match catches credential-ish,
# account-id and parental-control fields, including any added later.
# Checked at every nesting level, not just top-level attribute names.
_DENY_ATTR_RE = re.compile(
    r"(token|npsso|oauth|password|secret|api_key|webhook|xuid|account|"
    r"config_entry|"
    r"discord_user|discord_data|user_id|steam_?id|online_id|"
    r"internal|blocked|limit|remaining|parental|snooze|"
    r"rating_exceeded|content_rating|game_rating|source_entit|debug|backup|"
    # The Agent's computer name and entity id (multi-PC trackers' active_*):
    # hostnames often include a real name.
    r"machine|hostname|active_source|"
    # Raw API error text (e.g. the library sensor's platform_errors) can
    # quote request URLs and messages containing account ids/XUIDs.
    r"error)",
    re.IGNORECASE,
)
# Real account names: removed unless Show gamertags is on.
_GAMERTAG_RE = re.compile(r"(gamertag|display_name|persona)", re.IGNORECASE)


@functools.lru_cache(maxsize=4096)
def _key_flags(key: str) -> tuple[bool, bool]:
    """(never public, is a gamertag) for an attribute key. Cached because the
    same few keys repeat on every game of every library list, and running
    both regexes per key made rebuilding a large snapshot block the event
    loop; the answer for a key never changes."""
    return bool(_DENY_ATTR_RE.search(key)), bool(_GAMERTAG_RE.search(key))


# Where the frontend integration keeps installed themes (themes: in
# configuration.yaml), keyed by theme name.
_FRONTEND_THEMES_KEY = "frontend_themes"
_FRONTEND_DEFAULT_THEME_KEY = "frontend_default_theme"
_HUB_ONLINE = "sensor.gaming_status_players_online"
_HUB_ANYONE = "binary_sensor.gaming_status_anyone_gaming"
_OFFLINE_STATES = {"offline", "unknown", "unavailable", "source missing", ""}


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@callback
def async_register_public_views(hass: HomeAssistant) -> None:
    if hass.data.get(_VIEWS_REGISTERED_KEY):
        return
    hass.http.register_view(GamingStatusPublicJsonView())
    hass.http.register_view(GamingStatusPublicPageView())
    hass.http.register_view(GamingStatusPublicIconView())
    hass.http.register_view(GamingStatusPublicAvatarView())
    hass.http.register_view(GamingStatusPublicScriptView())
    hass.data[_VIEWS_REGISTERED_KEY] = True


@callback
def async_invalidate_public_cache(hass: HomeAssistant) -> None:
    hass.data.pop(_CACHE_KEY, None)
    hass.data.pop(_CACHE_BODY_KEY, None)
    hass.data.pop(_FILTER_CACHE_KEY, None)


# ---------------------------------------------------------------------------
# Options helpers
# ---------------------------------------------------------------------------


def _loaded_entry(hass: HomeAssistant):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry
    return None


def _players(entry) -> dict:
    raw = entry.options.get(OPT_PLAYERS) or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else {}
        except (json.JSONDecodeError, TypeError):
            raw = {}
    return raw if isinstance(raw, dict) else {}


def public_players(entry) -> list[str]:
    return sorted(
        (
            name
            for name, data in _players(entry).items()
            if isinstance(data, dict) and data.get(PLAYER_OPT_PUBLIC)
        ),
        key=str.lower,
    )


def page_enabled(entry) -> bool:
    return bool(entry and entry.options.get(OPT_PUBLIC_PAGE_ENABLED)) and bool(
        public_players(entry)
    )


def key_required(entry) -> bool:
    return bool(
        entry.options.get(OPT_PUBLIC_PAGE_REQUIRE_KEY, DEFAULT_PUBLIC_PAGE_REQUIRE_KEY)
    )


def page_key(entry) -> str:
    """The private-link key, or "" when the page doesn't require one."""
    if not key_required(entry):
        return ""
    return entry.options.get(OPT_PUBLIC_PAGE_KEY) or ""


def new_page_key() -> str:
    return secrets.token_urlsafe(16)


def with_key(url: str, entry) -> str:
    key = page_key(entry)
    return f"{url}?key={key}" if key else url


def public_page_base(entry) -> str:
    """The configured Public page URL origin (no trailing "/"), or "" to
    use Home Assistant's own URL."""
    value = entry.options.get(OPT_PUBLIC_PAGE_BASE_URL) if entry else None
    return value.strip().rstrip("/") if isinstance(value, str) else ""


def normalize_public_base(value: str) -> str | None:
    """Validate a Public page URL entered in options.

    Returns the origin to store ("scheme://host[:port]"), "" for a blank
    field, or None when it isn't usable. A pasted full page link (ending in
    PUBLIC_PAGE_URL) is cut back to its origin; any other path, a query or a
    fragment is rejected, since the page path is appended to it."""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    if parts.query or parts.fragment or parts.username or parts.password:
        return None
    if parts.path.rstrip("/") not in ("", PUBLIC_PAGE_URL):
        return None
    return f"{parts.scheme.lower()}://{parts.netloc}"


# Per-IP request cap across the public views. The payload itself is cached
# (CACHE_SECONDS), so this only bounds a client hammering the endpoints --
# a visitor's page polls every ~30s, so a shared IP (tunnel, proxy without
# trusted_proxies) still fits dozens of visitors.
_RATE_LIMIT_KEY = "gaming_status_public_rate"
_RATE_PRUNED_KEY = "gaming_status_public_rate_pruned"
_RATE_LIMIT_WINDOW_SECONDS = 60
_RATE_LIMIT_MAX_REQUESTS = 120
_PROXY_WARNED_KEY = "gaming_status_public_proxy_warned"


def _rate_limited(hass: HomeAssistant, request: web.Request) -> bool:
    now = time.monotonic()
    hits = hass.data.setdefault(_RATE_LIMIT_KEY, {})
    if len(hits) > 1000 and now - hass.data.get(_RATE_PRUNED_KEY, 0) > 60:
        # Drop idle clients so the table can't grow without bound. Pruned at
        # most once a minute; a hard cap covers clients rotating addresses.
        for ip in [ip for ip, (start, _) in hits.items() if now - start > 60]:
            del hits[ip]
        if len(hits) > 10000:
            hits.clear()
        hass.data[_RATE_PRUNED_KEY] = now
    ip = _rate_limit_bucket(request.remote or "")
    start, count = hits.get(ip, (now, 0))
    if now - start > _RATE_LIMIT_WINDOW_SECONDS:
        start, count = now, 0
    hits[ip] = (start, count + 1)
    limited = count + 1 > _RATE_LIMIT_MAX_REQUESTS
    if limited:
        _warn_if_shared_proxy(hass, request.remote or "")
    return limited


def _warn_if_shared_proxy(hass: HomeAssistant, remote: str) -> None:
    """Logs once when the limit is hit for a loopback or private address.

    Behind a reverse proxy or tunnel that Home Assistant isn't told about,
    every visitor arrives from the proxy's own address, so they all share
    one limit and one busy visitor can lock everyone else out. Hitting the
    limit from such an address is the sign of that, so the warning names the
    fix rather than guessing at the setup.
    """
    if hass.data.get(_PROXY_WARNED_KEY):
        return
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return
    if not (addr.is_loopback or addr.is_private):
        return
    hass.data[_PROXY_WARNED_KEY] = True
    _LOGGER.warning(
        "The public page's request limit was reached for %s, a local address. "
        "If Home Assistant is behind a reverse proxy or tunnel, every visitor "
        "arrives from that address and shares one limit: add the proxy to "
        "http: trusted_proxies (with use_x_forwarded_for: true) so each "
        "visitor is counted separately",
        remote,
    )


def _rate_limit_bucket(remote: str) -> str:
    """Counts a public IPv6 client by its /64: one home or host is handed a
    whole /64 and can rotate through it freely, which would otherwise dodge
    the per-address cap. IPv4 and local/LAN addresses stay per address, so
    devices on your own network don't share a limit."""
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    if addr.version == 6 and addr.is_global:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return remote


def _request_allowed(request: web.Request, entry) -> bool:
    """Page enabled and, when a private link is required, the right key.
    Every failure is the same 404 so the page's existence isn't confirmed."""
    if not page_enabled(entry):
        return False
    if not key_required(entry):
        return True
    key = page_key(entry)
    # A required key that was never generated locks the page rather than
    # opening it (setup and the Public page switch generate one).
    # Compare bytes: compare_digest raises on non-ASCII str, which would turn
    # a bad key into a 500 instead of the uniform 404.
    return bool(key) and secrets.compare_digest(
        request.query.get("key", "").encode(), key.encode()
    )


def theme_mode(entry) -> str:
    mode = entry.options.get(OPT_PUBLIC_PAGE_THEME_MODE) if entry else None
    return mode if mode in PUBLIC_PAGE_THEME_MODES else DEFAULT_PUBLIC_PAGE_THEME_MODE


def hidden_parts(entry) -> str:
    """The parts of the page the owner turned off, for its data-hide
    attribute: any of "header" and "footer", separated by a space."""
    options = entry.options if entry else {}
    return " ".join(
        part
        for part, option in (
            ("header", OPT_PUBLIC_PAGE_SHOW_HEADER),
            ("footer", OPT_PUBLIC_PAGE_SHOW_FOOTER),
        )
        if not options.get(option, True)
    )


def installed_theme_names(hass) -> list[str]:
    return sorted(hass.data.get(_FRONTEND_THEMES_KEY) or {}, key=str.lower)


def _theme_vars(hass, name: str | None) -> dict | None:
    """An installed theme as CSS variables: {"base", "light", "dark"},
    each {"--var": value}. Mode sections come from the theme's own
    "modes:" block, applied over the base on top of the page's defaults."""
    if name == "Backend-selected":
        name = hass.data.get(_FRONTEND_DEFAULT_THEME_KEY)
    theme = (hass.data.get(_FRONTEND_THEMES_KEY) or {}).get(name) if name else None
    if not isinstance(theme, dict):
        return None

    def css(values) -> dict:
        if not isinstance(values, dict):
            return {}
        return {
            f"--{key}": str(value)
            for key, value in values.items()
            if key != "modes"
            # card-mod's styles can hold templates that name anything.
            and not str(key).startswith("card-mod")
            and isinstance(value, (str, int, float))
        }

    modes = theme.get("modes") or {}
    return {
        "base": css(theme),
        "light": css(modes.get("light")),
        "dark": css(modes.get("dark")),
    }


def _lovelace_dashboards(hass) -> dict:
    """url_path -> dashboard config object. Lovelace's hass.data shape has
    changed across HA versions (dict, then a LovelaceData dataclass), so
    both are handled; the default Overview dashboard is keyed None."""
    data = hass.data.get("lovelace")
    dashboards = getattr(data, "dashboards", None)
    if dashboards is None and isinstance(data, dict):
        dashboards = data.get("dashboards")
    return dashboards or {}


async def _load_dashboard(dash) -> dict | None:
    try:
        config = await dash.async_load(False)
    except Exception:
        return None
    return config if isinstance(config, dict) else None


async def async_list_dashboard_views(hass) -> list[tuple[str, str]]:
    """(option value, label) for every view of every dashboard."""
    out = []
    for url_path, dash in _lovelace_dashboards(hass).items():
        config = await _load_dashboard(dash)
        if not config:
            continue
        meta = getattr(dash, "config", None) or {}
        dash_title = meta.get("title") or (url_path or "Overview")
        for index, view in enumerate(config.get("views") or []):
            ref = view.get("path") or str(index)
            view_title = view.get("title") or view.get("path") or f"View {index + 1}"
            out.append((f"{url_path or ''}|{ref}", f"{dash_title} › {view_title}"))
    return sorted(out, key=lambda item: item[1].lower())


# Stacks that aren't simply one card above the next.
_STACKS = {"horizontal-stack": "horizontal", "grid": "grid"}
# Home Assistant's defaults: columns in a sections view and in a grid card.
_VIEW_COLUMNS = 4
_GRID_CARD_COLUMNS = 3


def _whole(value, default: int | None = None) -> int | None:
    """A size from a dashboard's config, which can hold anything."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return min(max(int(value), 1), 100)


def _card_size(card: dict) -> dict:
    """The size a card was given in its section: columns (12 to a section, or
    "full") and rows, leaving out what it wasn't given."""
    options, scale = card.get("grid_options"), 1
    if not isinstance(options, dict):
        # Before grid_options, a section had 4 columns.
        old = card.get("layout_options")
        old = old if isinstance(old, dict) else {}
        options = {"columns": old.get("grid_columns"), "rows": old.get("grid_rows")}
        scale = 3
    size: dict[str, Any] = {}
    if options.get("columns") == "full":
        size["columns"] = "full"
    elif columns := _whole(options.get("columns")):
        size["columns"] = columns * scale
    if rows := _whole(options.get("rows")):
        size["rows"] = rows
    return size


def _find_cards(cards) -> list[dict]:
    """The Gaming Status cards in a list of cards, each {"type", "card",
    "size"}. A stack is {"stack", "cards", "size"}, so its cards keep their
    arrangement; any other card holding a list of cards counts as a vertical
    one, and a card wrapping a single card (conditional) is looked through."""
    found: list[dict] = []
    for card in cards if isinstance(cards, list) else ():
        if not isinstance(card, dict):
            continue
        card_type = str(card.get("type", "")).removeprefix("custom:")
        if card_type.startswith("gaming-"):
            if card_type not in _FORBIDDEN_CARD_TYPES and not card_type.endswith(
                "-editor"
            ):
                found.append(
                    {"type": card_type, "card": card, "size": _card_size(card)}
                )
        elif inside := _find_cards(card.get("cards")):
            stack: dict[str, Any] = {
                "stack": _STACKS.get(card_type, "vertical"),
                "cards": inside,
                "size": _card_size(card),
            }
            if stack["stack"] == "grid":
                stack["columns"] = _whole(card.get("columns"), _GRID_CARD_COLUMNS)
                stack["square"] = card.get("square") is not False
            found.append(stack)
        elif inside := _find_cards([card.get("card")]):
            size = _card_size(card)
            found.extend({**item, "size": size or item["size"]} for item in inside)
    return found


def _layout_cards(groups: Iterable[list[dict]]) -> Iterator[dict]:
    """Every card in a layout, including those in stacks."""
    for group in groups:
        for item in group:
            if "stack" in item:
                yield from _layout_cards([item["cards"]])
            else:
                yield item


async def _load_view(hass, source: str) -> dict | None:
    """The mirrored view's config, or None if the dashboard or view no
    longer exists."""
    url_path, _, ref = source.partition("|")
    dash = _lovelace_dashboards(hass).get(url_path or None)
    if dash is None:
        return None
    config = await _load_dashboard(dash)
    if not config:
        return None
    views = config.get("views") or []
    return next(
        (v for i, v in enumerate(views) if v.get("path") == ref or str(i) == ref),
        None,
    )


def _view_card_groups(view: dict) -> tuple[list[list[dict]], dict | None]:
    """The mirrored view's cards, in one group per section (sections views)
    or per top-level card or stack (masonry and panel views), and how to
    arrange the groups: a sections view's columns and each section's width,
    or None to let them flow."""
    if not view.get("sections"):
        groups = [[item] for item in _find_cards(view.get("cards"))]
        return groups, {"panel": True} if view.get("type") == "panel" else None
    groups = []
    spans = []
    for section in view["sections"]:
        if isinstance(section, dict) and (cards := _find_cards(section.get("cards"))):
            groups.append(cards)
            spans.append(
                [_whole(section.get(f"{side}_span"), 1) for side in ("column", "row")]
            )
    return groups, {
        "columns": _whole(view.get("max_columns"), _VIEW_COLUMNS),
        "dense": view.get("dense_section_placement") is True,
        "spans": spans,
    }


# ---------------------------------------------------------------------------
# State snapshot
# ---------------------------------------------------------------------------


def _public_url_ok(value: str) -> bool:
    if value.startswith(("https://", "http://", "/local/", "/hacsfiles/")):
        return True
    # Image entities (the Xbox/PSN gamerpics) are served through
    # image_proxy with a short-lived per-entity token in the URL, which is
    # how HA's own frontend loads them without a login header. The token
    # only unlocks that one image and rotates every few minutes; the page
    # refreshes often enough to pick up the new one. Only player-device
    # entities ever reach this filter, so it can't expose other images.
    return value.startswith("/api/image_proxy/") and "token=" in value


# The Xbox/PlayStation integrations name their gamerpic image entities
# after the gamertag (image.<gamertag>_gamerpic / image.<online_id>_avatar),
# so an image_proxy URL would reveal it even with Show gamertags off. Those
# are swapped for an opaque /gaming_status/public/avatar/<alias> URL that
# GamingStatusPublicAvatarView serves the same image bytes from.
_IMAGE_PROXY_RE = re.compile(r"^/api/image_proxy/(image\.[a-z0-9_]+)\?")
_AVATAR_HMAC_DATA = "gaming_status_public_avatar_hmac"
_AVATAR_ALIASES_KEY = "gaming_status_public_avatar_aliases"
_AVATAR_TIMEOUT_SECONDS = 10
# A player's avatar only ever comes from these integrations' image entities
# (see the platform sensor's avatar discovery). Any other image_proxy URL in
# the attributes -- e.g. a game title a player set to look like one -- must
# not be served, or the page could publish any image entity in Home Assistant.
_AVATAR_IMAGE_PLATFORMS = frozenset({HA_XBOX_DOMAIN, HA_PLAYSTATION_NETWORK_DOMAIN})
# Attribute keys that hold image URLs. An image_proxy URL under any other key
# (a game title, a name) is dropped.
_IMAGE_KEY_RE = re.compile(
    r"(picture|avatar|gamerpic|image|art|cover|icon|logo|hero)", re.IGNORECASE
)
# What the avatar view serves: gamerpics are PNG or JPEG. Never SVG, which
# can carry script and would run on Home Assistant's own origin if opened.
_AVATAR_CONTENT_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp"}
)
# Discord avatar URLs name the account (and, for server avatars, the server)
# by numeric ID, which anyone can look up -- so with Show gamertags off
# they're served under an opaque alias too, fetched from Discord by Home
# Assistant. Default avatars (/embed/avatars/<n>.png) name nobody.
_DISCORD_AVATAR_RE = re.compile(
    r"^https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/"
    r"(?:avatars/\d+|guilds/\d+/users/\d+/avatars)/"
    r"[A-Za-z0-9_]+\.(?:png|jpe?g|webp|gif)(?:\?[A-Za-z0-9=&_]*)?$"
)
_REMOTE_AVATARS_KEY = "gaming_status_public_remote_avatars"
_REMOTE_AVATAR_CACHE_SECONDS = 300
_REMOTE_AVATAR_CACHE_MAX = 64


class _AvatarAliases:
    """Maps image entities seen while filtering to opaque aliases. Aliases
    are an HMAC of the entity id under a per-run secret, so they're stable
    across payload rebuilds (a page loaded earlier keeps working) but can't
    be reversed or guessed."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        secret = hass.data.get(_AVATAR_HMAC_DATA)
        if secret is None:
            secret = hass.data[_AVATAR_HMAC_DATA] = secrets.token_bytes(32)
        self._secret = secret
        self.entry = entry
        self._registry = er.async_get(hass)
        self.by_alias: dict[str, str] = {}

    def avatar_entity(self, proxy_url: str, key: str) -> str | None:
        """The image entity an image_proxy URL points at, if the page may
        show it: found under an image attribute, and an Xbox or PlayStation
        gamerpic."""
        match = _IMAGE_PROXY_RE.match(proxy_url)
        if not match or not _IMAGE_KEY_RE.search(key):
            return None
        entity_id = match.group(1)
        entry = self._registry.async_get(entity_id)
        if entry is None or entry.platform not in _AVATAR_IMAGE_PLATFORMS:
            return None
        return entity_id

    def url_for(self, target: str) -> str:
        """Alias for an image entity id, or for a remote (Discord) avatar
        URL -- the avatar view tells them apart by the https:// prefix."""
        alias = hmac.new(self._secret, target.encode(), hashlib.sha256).hexdigest()[:32]
        self.by_alias[alias] = target
        return with_key(f"{PUBLIC_AVATAR_URL}/{alias}", self.entry)


_DROP = object()


def _filter_value(
    value,
    show_gamertags: bool,
    avatars: _AvatarAliases | None = None,
    key: str = "",
):
    """Filters nested dicts/lists the same way as top-level attributes, so
    a sensitive field can't slip through inside another one. `key` is the
    attribute the value sits under (list items inherit their list's)."""
    if isinstance(value, dict):
        return _filter_attrs(value, show_gamertags, avatars)
    if isinstance(value, (list, tuple)):
        items = (_filter_value(v, show_gamertags, avatars, key) for v in value)
        return [v for v in items if v is not _DROP]
    if isinstance(value, str) and value.startswith("/"):
        if not _public_url_ok(value):
            # e.g. /api/camera_proxy/... needs a login; drop rather than
            # hand the card a URL that renders as a broken image.
            return _DROP
        if value.startswith("/api/image_proxy/"):
            entity_id = avatars.avatar_entity(value, key) if avatars else None
            if avatars is None or entity_id is None:
                return _DROP
            if not show_gamertags:
                return avatars.url_for(entity_id)
    elif (
        not show_gamertags
        and isinstance(value, str)
        and value.startswith("https://")
        and _DISCORD_AVATAR_RE.match(value)
    ):
        return avatars.url_for(value) if avatars else _DROP
    return value


def _filter_attrs(
    attrs: dict, show_gamertags: bool, avatars: _AvatarAliases | None = None
) -> dict:
    out = {}
    for key, value in attrs.items():
        key_str = str(key)
        denied, gamertag = _key_flags(key_str)
        if denied or (gamertag and not show_gamertags):
            continue
        filtered = _filter_value(value, show_gamertags, avatars, key_str)
        if filtered is not _DROP:
            out[key] = filtered
    return out


def _filtered_attrs_cached(
    cache: dict, new_cache: dict, st, show_gamertags: bool, avatars
) -> dict:
    """_filter_attrs for one entity, reused from the previous build while its
    State object, the gamertag option and the page key are the same. The
    avatar aliases filtering registers are kept with it and re-registered on
    reuse, since the avatar view serves only aliases from the current build.
    The result is shared between builds, so nothing may modify it."""
    key = (show_gamertags, page_key(avatars.entry))
    hit = cache.get(st.entity_id)
    if hit is not None and hit[0] is st and hit[1] == key:
        attrs, aliases = hit[2], hit[3]
    else:
        saved, avatars.by_alias = avatars.by_alias, {}
        try:
            attrs = _filter_attrs(dict(st.attributes), show_gamertags, avatars)
            aliases = avatars.by_alias
        finally:
            avatars.by_alias = saved
    avatars.by_alias.update(aliases)
    new_cache[st.entity_id] = (st, key, attrs, aliases)
    return attrs


def _state_dict(state, attrs) -> dict:
    return {
        "entity_id": state.entity_id,
        "state": state.state,
        "attributes": attrs,
        "last_changed": state.last_changed.isoformat(),
        "last_updated": state.last_updated.isoformat(),
    }


def _player_entity_ids(hass, name: str) -> list[str]:
    ent_reg = er.async_get(hass)
    device = async_get_player_device(hass, name)
    if device is None:
        return [resolve_master_entity_id(hass, name)]
    return [
        e.entity_id
        for e in er.async_entries_for_device(ent_reg, device.id)
        if e.domain in ("sensor", "binary_sensor") and not e.disabled_by
    ]


def _player_has(hass, name: str, requirement: str | None) -> bool:
    if requirement is None:
        return True
    slug = safe_owner_slug(name)
    if requirement in ("library", "library_complete", "library_near"):
        uid, guess = (
            f"gaming_status_{slug}_library_summary",
            f"sensor.gaming_status_{slug}_library_summary",
        )
        attr = "game_count"
    else:  # library_<platform>
        platform = requirement.split("_", 1)[1]
        uid, guess = (
            f"gaming_status_{slug}_library_{platform}",
            f"sensor.gaming_status_{slug}_library_{platform}",
        )
        attr = "game_count"
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, uid) or guess
    st = hass.states.get(entity_id)
    if requirement == "library_complete":
        # The completion tracker lists only 100% games, so it'd be empty.
        return bool(st) and any(
            (g.get("percent") or 0) >= 100 for g in _library_games(hass, slug)
        )
    if requirement == "library_near":
        # Started but unfinished games; without any, the card is empty.
        return bool(st) and any(
            0 < (g.get("percent") or 0) < 100 for g in _library_games(hass, slug)
        )
    return bool(st and st.attributes.get(attr))


def _library_games(hass, slug: str):
    """Every game in a player's per-platform library sensors (the summary
    sensor has no games list of its own)."""
    reg = er.async_get(hass)
    for platform in _ALL_LIBRARY_PLATFORMS:
        uid = f"gaming_status_{slug}_library_{platform}"
        entity_id = reg.async_get_entity_id("sensor", DOMAIN, uid) or f"sensor.{uid}"
        st = hass.states.get(entity_id)
        for g in (st.attributes.get("games") or []) if st else []:
            if isinstance(g, dict):
                yield g


def _library_earned(hass, name: str, platform: str | None = None) -> bool:
    """Whether the player's library (or one platform's) has any
    achievements earned -- the library sensors' state is that count."""
    slug = safe_owner_slug(name)
    suffix = f"library_{platform}" if platform else "library_summary"
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"gaming_status_{slug}_{suffix}"
    ) or (f"sensor.gaming_status_{slug}_{suffix}")
    st = hass.states.get(entity_id)
    try:
        return float(st.state) > 0
    except (AttributeError, TypeError, ValueError):
        return False


def _platform_flags(hass, name: str) -> dict:
    return {
        f"show_platform_{platform}": _player_has(hass, name, f"library_{platform}")
        for platform in _LIBRARY_PLATFORMS
    }


# Card options that list players (entity ids or player names). On a
# mirrored view these are cut down to public players, so a private
# player's name never appears in the page's data.
_ENTITY_LIST_KEYS = ("selected_entities", "manual_entities", "entities")
# The slideshow's Plex options, which can name people (avatar_name_map maps
# Plex usernames to labels). Plex entities never reach the public snapshot,
# so dropping these from a mirrored card changes nothing the page shows.
# visibility is Home Assistant's own, and can list its users. No card reads
# the tap actions or card-mod's styles, which can name scripts and entities.
_PRIVATE_CONFIG_KEYS = frozenset(
    {
        "avatar_name_map",
        "plex_source",
        "include_plex",
        "visibility",
        "tap_action",
        "hold_action",
        "double_tap_action",
        "card_mod",
    }
)


def _scrub_entity_lists(config: dict, allowed: set[str]) -> dict:
    out = dict(config)
    for key in _ENTITY_LIST_KEYS:
        value = out.get(key)
        if isinstance(value, str):
            tokens = [t.strip() for t in re.split(r"[,\n]", value) if t.strip()]
            out[key] = ", ".join(t for t in tokens if t.lower() in allowed)
        elif isinstance(value, list):
            out[key] = [
                item
                for item in value
                if str(
                    item.get("entity", "") if isinstance(item, dict) else item
                ).lower()
                in allowed
            ]
    return out


def _build_layout(
    hass,
    entry,
    names: list[str],
    masters: dict,
    mirrored: bool,
    view: dict | None,
    states: dict | None = None,
):
    """Returns (groups, grid, notice). Each group is a list of cards, {type,
    config}, and on a mirrored view also stacks of them (see _find_cards).
    grid is how to arrange the groups (see _view_card_groups)."""
    public_masters = set(masters.values())
    # Lower-cased entity ids, player names and friendly names of public
    # players -- everything a card's player list may legitimately name.
    allowed = {n.lower() for n in names}
    for entity_id, st in (states or {}).items():
        allowed.add(entity_id.lower())
        friendly = (st.get("attributes") or {}).get("friendly_name")
        if friendly:
            allowed.add(str(friendly).lower())

    if mirrored:
        if view is None:
            return [], None, "The dashboard view this page mirrors can’t be found."

        def public(items: list[dict]) -> list[dict]:
            kept = []
            for item in items:
                if "stack" in item:
                    if cards := public(item["cards"]):
                        kept.append({**item, "cards": cards})
                    continue
                config = {
                    k: v
                    for k, v in item["card"].items()
                    if k != "type" and k not in _PRIVATE_CONFIG_KEYS
                }
                target = config.get("single_entity") or config.get("entity")
                # Pinned to a specific player: only if that player is public.
                # Unpinned cards are safe as-is -- the snapshot only contains
                # public players, so "all"/"selected"/fallback modes can only
                # ever resolve to them.
                if target and target not in public_masters:
                    continue
                config = _scrub_entity_lists(config, allowed)
                kept.append(
                    {"type": item["type"], "config": config, "size": item["size"]}
                )
            return kept

        groups, grid = _view_card_groups(view)
        shown = [public(group) for group in groups]
        if grid and "spans" in grid:
            # A section with nothing left to show takes up no space.
            grid["spans"] = [
                span for span, group in zip(grid["spans"], shown, strict=True) if group
            ]
        return [group for group in shown if group], grid, None

    # Built-in default layout: the chosen general cards, then one group per
    # public player holding their chosen per-player cards, skipping any they
    # don't have the data for. Both follow the order the cards are listed in
    # the Public Page settings, so that order is the page's order.
    general = entry.options.get(
        OPT_PUBLIC_PAGE_GENERAL_CARDS, DEFAULT_PUBLIC_PAGE_GENERAL_CARDS
    )
    per_player_cards = entry.options.get(
        OPT_PUBLIC_PAGE_PLAYER_CARDS, DEFAULT_PUBLIC_PAGE_PLAYER_CARDS
    )
    hide_zero = entry.options.get(
        OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
        DEFAULT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
    )
    out = [
        [
            {
                "type": card_type,
                "config": {"mode": "all", **_GENERAL_CARD_CONFIG.get(card_type, {})},
            }
        ]
        for card_type in general
        if card_type in PUBLIC_CARD_CATALOG and not PUBLIC_CARD_CATALOG[card_type][1]
    ]
    for name in names:
        if name not in masters:
            continue
        flags = _platform_flags(hass, name)
        base = {
            # Hide platform tabs this player has no library for, and label
            # each copy.
            **flags,
            "title": name,
            "mode": "single",
            "single_entity": masters[name],
        }
        group = []
        for card_type in per_player_cards:
            _label, per_player, requirement = PUBLIC_CARD_CATALOG.get(
                card_type, ("", False, None)
            )
            if not per_player or not _player_has(hass, name, requirement):
                continue
            if card_type in _PER_PLATFORM_CARDS:
                group.extend(
                    {
                        "type": card_type,
                        # Kept compact: one recent game, and no Steam
                        # playtime or PlayStation trophy-tier row.
                        "config": {
                            **base,
                            "platform": platform,
                            "recent_games_count": 1,
                            "show_total_playtime": False,
                            "show_trophy_breakdown": False,
                        },
                    }
                    for platform in _LIBRARY_PLATFORMS
                    if flags[f"show_platform_{platform}"]
                )
            elif card_type == _LIBRARY_CARD and hide_zero:
                # Leave out games with nothing earned, and skip the card (or
                # a platform's tab) when that would leave it empty.
                if not _library_earned(hass, name):
                    continue
                tabs = {
                    f"show_platform_{p}": flags[f"show_platform_{p}"]
                    and _library_earned(hass, name, p)
                    for p in _LIBRARY_PLATFORMS
                }
                tabs["show_platform_epic"] = _library_earned(hass, name, "epic")
                tabs["show_platform_ubisoft"] = _library_earned(hass, name, "ubisoft")
                tabs["show_platform_gog"] = _library_earned(hass, name, "gog")
                group.append(
                    {
                        "type": card_type,
                        "config": {**base, **tabs, "exclude_zero_completion": True},
                    }
                )
            else:
                group.append(
                    {
                        "type": card_type,
                        "config": {**base, **_PLAYER_CARD_CONFIG.get(card_type, {})},
                    }
                )
        if group:
            out.append(group)
    if entry.options.get(OPT_PUBLIC_PAGE_SHOW_GAMERTAGS, False):
        # The setting only lets gamertags into the snapshot; the cards
        # that can show them each have their own opt-in switch too. Only
        # the player list and Gamercards turn it on -- elsewhere they
        # clutter the card.
        for group in out:
            for item in group:
                if item["type"] in _GAMERTAG_CARDS:
                    item["config"] = {**item["config"], "show_gamertags": True}
    return out, None, None


def _games_a_card_reads(card_type: str, config: dict) -> tuple[Iterable[str], bool]:
    """The platforms whose games list a card reads, and whether it uses only
    games with something earned. A card this doesn't know reads everything."""
    if card_type in _NO_GAMES_CARDS:
        return (), True
    if card_type == _LIBRARY_CARD:
        return _ALL_LIBRARY_PLATFORMS, config.get("exclude_zero_completion") is True
    if card_type == "gaming-status-completion-card" or (
        card_type == "gaming-status-completion-tracker-card"
        and config.get("filter") != "near"
    ):
        return _ALL_LIBRARY_PLATFORMS, True
    if card_type == "gaming-status-gamercard-card":
        platform = config.get("platform")
        if platform in _ALL_LIBRARY_PLATFORMS:
            return (platform,), False
    elif card_type == "gaming-status-playstation-trophies-card":
        # Only to find the game being played now.
        return ("playstation",) if config.get("show_active_game") else (), False
    elif card_type == _LEADERBOARD_CARD:
        steam = config.get("metric") == "steam_total_playtime"
        return ("steam",) if steam else (), False
    return _ALL_LIBRARY_PLATFORMS, False


def _trim_games(states: dict[str, dict], layout: list, masters: dict) -> None:
    """Leave out what no card on the page reads: a library sensor's games
    list, or its games with nothing earned. A library can list thousands of
    games, and anyone can read the page's data."""
    # The cards find a player's library sensors by the master's entity ID.
    libraries = {
        master: {
            platform: f"{master.removesuffix('_master')}_library_{platform}"
            for platform in _ALL_LIBRARY_PLATFORMS
        }
        for master in masters.values()
    }
    every_game: set[str] = set()
    earned_only: set[str] = set()
    for item in _layout_cards(layout):
        config = item["config"]
        platforms, earned = _games_a_card_reads(item["type"], config)
        target = config.get("single_entity") or config.get("entity")
        wanted = [target] if target in libraries else list(libraries)
        found = {libraries[master][p] for master in wanted for p in platforms}
        (earned_only if earned else every_game).update(found)
    for entity_id in {eid for ids in libraries.values() for eid in ids.values()}:
        state = states.get(entity_id)
        games = state["attributes"].get("games") if state else None
        if state is None or not isinstance(games, list) or entity_id in every_game:
            continue
        # A new dict: the filtered attributes are reused by the next build.
        attributes = {k: v for k, v in state["attributes"].items() if k != "games"}
        if entity_id in earned_only:
            attributes["games"] = [g for g in games if (g.get("percent") or 0) > 0]
        states[entity_id] = {**state, "attributes": attributes}


def _drop_unnamed(states: dict[str, dict], extra: set[str], layout: list) -> None:
    """Leave out the sensors in extra that no card on the page names: ones
    another integration added to a player's device, such as a utility meter."""

    def words(value) -> Iterator[str]:
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                yield from words(item)
        elif isinstance(value, str):
            yield from (word.strip().lower() for word in re.split(r"[,\n]", value))

    named = {w for item in _layout_cards(layout) for w in words(item["config"])}
    for entity_id in extra:
        name = str(states[entity_id]["attributes"].get("friendly_name") or "")
        if entity_id.lower() not in named and name.lower() not in named - {""}:
            del states[entity_id]


def _is_rolling(config: dict) -> bool:
    """A card's Rolling setting, as the cards read it: cards saved before it
    existed have it in their window's name."""
    value = config.get("rolling")
    if value is not None and value != "":
        return value in (True, "true")
    return config.get("window") not in ("calendar", "month", "year")


async def _layout_history(hass, layout: list, entity_ids: list[str]) -> dict:
    """{window: play history} for the longer windows the page's cards show or
    let a visitor pick, with "_rolling" after a rolling window's name. The
    Year Calendar card's year is "days". A card showing achievements needs its
    own, after "achievements_", for the week too. Only public players are ever
    asked for."""
    needed = set()
    for item in _layout_cards(layout):
        if item["type"] == _CALENDAR_CARD:
            # Off unless it's set: this card has no older window names.
            needed.add(
                (
                    "days",
                    item["config"].get("rolling") in (True, "true"),
                    item["config"].get("show") == "achievements",
                )
            )
            continue
        if item["type"] not in _WINDOW_CARDS:
            continue
        config = item["config"]
        achievements = (
            item["type"] in _ACHIEVEMENT_CARDS and config.get("show") == "achievements"
        ) or (
            item["type"] == _LEADERBOARD_CARD and config.get("metric") == "achievements"
        )
        window = config.get("window")
        windows = {window if window in RANGES else "week"}
        if config.get("show_window_picker") in (True, "true"):
            windows.update(("week", *RANGES))
        counts_sessions = item["type"] == _PLATFORMS_CARD or (
            item["type"] == _LEADERBOARD_CARD
            and config.get("metric") in ("sessions", "longest")
        )
        if not achievements and not counts_sessions:
            # This week's playtime comes from the sensors. They keep only the
            # last 20 sessions, which can be less than a week's.
            windows.discard("week")
        needed.update(
            (range_, range_ != "all" and _is_rolling(config), achievements)
            for range_ in windows
        )
    found = {}
    for range_, rolling, achievements in sorted(needed):
        daily = range_ == "days"
        answer = async_achievement_history if achievements else async_play_history
        result = await answer(
            hass, "year" if daily else range_, entity_ids, rolling, daily=daily
        )
        if result is not None:
            key = f"{range_}_rolling" if rolling else range_
            found[f"achievements_{key}" if achievements else key] = result
    return found


async def _dashboard_resources(hass) -> list[dict]:
    """The resources the owner's dashboards load, each {"type", "url"}."""
    try:
        lovelace = hass.data.get("lovelace")
        resources = getattr(lovelace, "resources", None)
        if resources is None and isinstance(lovelace, dict):
            resources = lovelace.get("resources")
        if resources is None:
            return []
        if getattr(resources, "loaded", True) is False:
            await resources.async_load()
            resources.loaded = True
        return [item for item in resources.async_items() or () if item.get("url")]
    except Exception:
        _LOGGER.debug("[Gaming Status] Couldn't read Lovelace resources", exc_info=True)
        return []


def _extra_module_urls(hass) -> list[str]:
    """The scripts in configuration.yaml's frontend: extra_module_url."""
    try:
        extra = hass.data.get(_EXTRA_MODULE_URL_KEY)
        return [str(url) for url in getattr(extra, "urls", None) or ()]
    except Exception:
        _LOGGER.debug("[Gaming Status] Couldn't read extra_module_url", exc_info=True)
        return []


def _cards_script_url(entry, resources: list[dict], extra: list[str]) -> str | None:
    """The Gaming Status Cards script the owner installed: the Cards script
    URL option, else a Lovelace resource, else a frontend extra_module_url
    from configuration.yaml. None if there isn't one."""
    override = (entry.options.get(OPT_PUBLIC_PAGE_CARDS_URL) or "").strip()
    if override:
        return override
    return next(
        (
            url
            for url in (*(item["url"] for item in resources), *extra)
            if "gaming-status-cards" in url
        ),
        None,
    )


def _font_resources(resources: list[dict], extra: list[str]) -> list[str]:
    """The dashboard files that could load a font: stylesheets, and the
    owner's own scripts rather than every installed card's."""
    return [
        url
        for url in (*(item["url"] for item in resources), *extra)
        if urlsplit(url).path.endswith(".css")
        or not url.startswith(("/hacsfiles/", "/local/community/"))
    ]


def _script_url(name: str, version: str, entry) -> str:
    """A file served by GamingStatusPublicScriptView: versioned, so
    browsers fetch it again when it changes, and keyed on a private page."""
    query = {"v": version}
    if key := page_key(entry):
        query["key"] = key
    return f"{PUBLIC_SCRIPT_URL}/{name}?{urlencode(query)}"


async def build_public_payload(hass: HomeAssistant) -> dict | None:
    cached = hass.data.get(_CACHE_KEY)
    if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    # One rebuild at a time: visitors arriving together when the cache
    # expires wait for it instead of each rebuilding the same payload.
    lock = hass.data.setdefault(_CACHE_LOCK_KEY, asyncio.Lock())
    async with lock:
        cached = hass.data.get(_CACHE_KEY)
        now = time.monotonic()
        if cached and now - cached[0] < CACHE_SECONDS:
            return cached[1]
        return await _build_public_payload(hass, now)


async def _build_public_payload(hass: HomeAssistant, now: float) -> dict | None:
    entry = _loaded_entry(hass)
    if not page_enabled(entry):
        return None
    names = public_players(entry)
    show_gamertags = entry.options.get(OPT_PUBLIC_PAGE_SHOW_GAMERTAGS, False)
    avatars = _AvatarAliases(hass, entry)
    filter_cache = hass.data.get(_FILTER_CACHE_KEY) or {}
    # Only entities in this build are kept, so removed ones don't linger.
    new_filter_cache: dict = {}

    registry = er.async_get(hass)
    states: dict[str, dict] = {}
    # Other integrations' sensors on a player's device.
    extra_sensors: set[str] = set()
    masters: dict[str, str] = {}
    online = 0
    active_games: list[str] = []
    for name in names:
        master_id = resolve_master_entity_id(hass, name)
        for entity_id in _player_entity_ids(hass, name):
            st = hass.states.get(entity_id)
            if st is None:
                continue
            states[entity_id] = _state_dict(
                st,
                _filtered_attrs_cached(
                    filter_cache, new_filter_cache, st, show_gamertags, avatars
                ),
            )
            registered = registry.async_get(entity_id)
            if registered is not None and registered.platform != DOMAIN:
                extra_sensors.add(entity_id)
            if entity_id == master_id:
                masters[name] = master_id
                if (st.state or "").lower() not in _OFFLINE_STATES:
                    online += 1
                    active_games.append(st.state)

    # Hub entities, recomputed over public players only.
    stamp = dt_util.utcnow().isoformat()
    for entity_id, value, attrs in (
        (
            _HUB_ONLINE,
            str(online),
            {
                "friendly_name": "Players Online",
                "active_games": ", ".join(active_games) if active_games else "None",
            },
        ),
        (
            _HUB_ANYONE,
            "on" if online else "off",
            {"friendly_name": "Anyone Gaming"},
        ),
    ):
        real = hass.states.get(entity_id)
        if real is None:
            continue
        # Only presentation attributes are copied from the real hub entity:
        # anything else on it (e.g. its active_games, which names private
        # players' games) covers every player, not just public ones.
        safe = {
            k: real.attributes[k]
            for k in ("icon", "unit_of_measurement", "device_class")
            if k in real.attributes
        }
        states[entity_id] = {
            "entity_id": entity_id,
            "state": value,
            "attributes": {**safe, **attrs},
            "last_changed": stamp,
            "last_updated": stamp,
        }

    source = entry.options.get(OPT_PUBLIC_PAGE_SOURCE_VIEW) or ""
    mirrored = bool(source) and source != PUBLIC_PAGE_DEFAULT_LAYOUT
    view = await _load_view(hass, source) if mirrored else None
    layout, grid, notice = _build_layout(
        hass, entry, names, masters, mirrored, view, states
    )
    _drop_unnamed(states, extra_sensors, layout)
    _trim_games(states, layout, masters)

    theme_name = entry.options.get(OPT_PUBLIC_PAGE_THEME) or PUBLIC_PAGE_THEME_DEFAULT
    if theme_name == PUBLIC_PAGE_THEME_DEFAULT:
        theme_name = (view or {}).get("theme")

    theme = _theme_vars(hass, theme_name)

    resources = await _dashboard_resources(hass)
    extra = _extra_module_urls(hass)
    cards_url = _cards_script_url(entry, resources, extra)
    cards_file = None
    if cards_url is None:
        notice = CARDS_MISSING_NOTICE
    else:
        cards_file = await hass.async_add_executor_job(
            local_file, hass, cards_url, (".js",)
        )
        if cards_file:
            cards_url = _script_url(_CARDS_SCRIPT_NAME, cards_file[1], entry)
    fonts = PageFonts()
    if theme:
        fonts = await hass.async_add_executor_job(
            find_page_fonts,
            hass,
            theme,
            _font_resources(resources, extra),
            lambda name, version: _script_url(name, version, entry),
        )
    font_urls = list(fonts.links)
    if fonts.css:
        version = hashlib.sha256(fonts.css.encode()).hexdigest()[:16]
        font_urls.append(_script_url(_FONTS_CSS_NAME, version, entry))
    payload = {
        "title": entry.options.get(OPT_PUBLIC_PAGE_TITLE) or DEFAULT_PUBLIC_PAGE_TITLE,
        "hide": hidden_parts(entry),
        "theme_mode": theme_mode(entry),
        "theme": theme,
        "font_urls": font_urls,
        "cards_url": cards_url,
        "generated_at": dt_util.now().isoformat(),
        # The cards group play history by Home Assistant's own days, so they
        # need its time zone rather than each visitor's.
        "time_zone": hass.config.time_zone,
        "refresh_seconds": CACHE_SECONDS * 2,
        "layout": layout,
        "grid": grid,
        "notice": notice,
        "states": states,
        "history": await _layout_history(hass, layout, list(masters.values())),
    }
    # Only images the current snapshot actually references can be served
    # by the avatar view; replaced together with the payload.
    hass.data[_AVATAR_ALIASES_KEY] = avatars.by_alias
    hass.data[_CARDS_FILE_KEY] = cards_file[0] if cards_file else None
    hass.data[_FONTS_KEY] = fonts
    hass.data[_CACHE_KEY] = (now, payload)
    hass.data[_FILTER_CACHE_KEY] = new_filter_cache
    return payload


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


class GamingStatusPublicJsonView(HomeAssistantView):
    url = PUBLIC_JSON_URL
    name = "api:gaming_status:public"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        if _rate_limited(hass, request):
            return web.Response(status=429, text="Too many requests")
        if not _request_allowed(request, _loaded_entry(hass)):
            return web.json_response({"error": "not_enabled"}, status=404)
        payload = await build_public_payload(hass)
        if payload is None:
            return web.json_response({"error": "not_enabled"}, status=404)
        body, gz = await _encoded_payload(hass, payload)
        headers = {
            # A key-protected snapshot must not sit in shared caches.
            "Cache-Control": (
                f"{'private' if page_key(_loaded_entry(hass)) else 'public'}, "
                f"max-age={CACHE_SECONDS}"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex",
            "X-Content-Type-Options": "nosniff",
            "Vary": "Accept-Encoding",
        }
        if _accepts_gzip(request):
            headers["Content-Encoding"] = "gzip"
            body = gz
        return web.Response(
            body=body,
            content_type="application/json",
            charset="utf-8",
            headers=headers,
        )


async def _encoded_payload(hass: HomeAssistant, payload: dict) -> tuple[bytes, bytes]:
    """The payload as JSON bytes and gzipped, made once per cache rebuild
    rather than once per visitor: library "games" lists can make it several
    MB and every open page polls it. Compression runs in the executor --
    aiohttp's enable_compression() would redo it per request, on the event
    loop. The payload is never mutated after it's built, so sharing the
    encoded bytes is safe."""
    cached = hass.data.get(_CACHE_BODY_KEY)
    if cached and cached[0] is payload:
        return cached[1], cached[2]
    lock = hass.data.setdefault(_CACHE_ENCODE_LOCK_KEY, asyncio.Lock())
    async with lock:
        cached = hass.data.get(_CACHE_BODY_KEY)
        if cached and cached[0] is payload:
            return cached[1], cached[2]
        body = json_bytes(payload)
        gz = await hass.async_add_executor_job(_gzip, body)
        # Keyed by payload identity, so if the cache is invalidated while
        # compressing, the next request just encodes the new payload.
        hass.data[_CACHE_BODY_KEY] = (payload, body, gz)
        return body, gz


def _gzip(body: bytes) -> bytes:
    # Level 6 (zlib's default) is far cheaper than gzip's 9 for a near-
    # identical size on JSON; mtime=0 keeps the output deterministic.
    return gzip.compress(body, compresslevel=6, mtime=0)


def _accepts_gzip(request: web.Request) -> bool:
    """Whether the client's Accept-Encoding allows gzip (every browser's
    fetch() sends it and decodes transparently)."""
    for part in request.headers.get("Accept-Encoding", "").split(","):
        coding, _, params = part.partition(";")
        if coding.strip().lower() not in ("gzip", "x-gzip", "*"):
            continue
        q = _QVALUE_RE.search(params)
        if q is None:
            return True
        try:
            return float(q.group(1)) > 0  # "gzip;q=0" means "not gzip"
        except ValueError:
            return False
    return False


# The cards' one inline image-fallback handler (onerror=...), allowed by
# hash so it keeps working under the CSP. If the cards change it, only that
# broken-image fallback stops working; nothing else depends on it.
_CARDS_INLINE_HANDLERS = (
    (
        "this.style.display='none'; "
        "this.previousElementSibling.style.removeProperty('display');"
    ),
)
_HANDLER_HASHES = " ".join(
    f"'sha256-{base64.b64encode(hashlib.sha256(h.encode()).digest()).decode()}'"
    for h in _CARDS_INLINE_HANDLERS
)


def _icon_set_script_tag(hass: HomeAssistant, entry) -> str:
    """The integration's "gaming-status:" icon set (Epic, Ubisoft, Discord,
    Playnite logos), which the cards use like MDI icons. Served by the page
    itself rather than from /gaming_status_static/, so it's same-origin
    (script-src 'self' allows it) and under the page's own address. Left
    out until the icon set is registered, as before."""
    from .frontend_icons import icon_set_url

    url = icon_set_url(hass)
    if not url:
        return ""
    # The registered URL carries the integration version; reuse it so the
    # icons are fetched again after an update.
    version = parse_qs(urlsplit(url).query).get("v", [""])[0]
    src = _script_url(_ICONS_SCRIPT_NAME, version, entry)
    return f'<script type="module" src="{html.escape(src)}"></script>'


# Characters that would end or split a CSP source expression.
_CSP_UNSAFE_RE = re.compile(r"[\s;,'\"]")


def _content_security_policy(
    nonce: str, cards_url: str, font_hosts: Iterable[str] = ()
) -> str:
    """Scripts only from this page (by nonce), Home Assistant, and the cards
    script itself -- the exact file, not its whole host, when it's off-site
    (a shared CDN like jsDelivr serves anyone's code). Images may come from
    anywhere (artwork hosts vary), and fonts from a font service only when
    the theme uses one; the page itself makes no requests except to HA."""
    script_hosts = {"'self'"}
    parts = urlsplit(cards_url)
    if parts.scheme in ("http", "https") and parts.netloc:
        source = f"{parts.scheme}://{parts.netloc}"
        if parts.path and not _CSP_UNSAFE_RE.search(parts.path):
            source += parts.path
        if not _CSP_UNSAFE_RE.search(source):
            script_hosts.add(source)
    fonts = "".join(f" {host}" for host in sorted(font_hosts))
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src 'nonce-{nonce}' 'unsafe-hashes' {_HANDLER_HASHES} "
            + " ".join(sorted(script_hosts)),
            f"style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net{fonts}",
            f"font-src 'self' https://cdn.jsdelivr.net data:{fonts}",
            "img-src * data: blob:",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


class GamingStatusPublicPageView(HomeAssistantView):
    url = PUBLIC_PAGE_URL
    name = "gaming_status:public_page"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        if _rate_limited(hass, request):
            return web.Response(status=429, text="Too many requests")
        entry = _loaded_entry(hass)
        if not _request_allowed(request, entry):
            return web.Response(status=404, text="Not found")
        # Link previews (Discord, iMessage, Slack...) read these server-side,
        # so they're filled in here rather than by the page's script. They
        # use the Public page URL when it's set: behind Gaming Status Server
        # or a proxy Home Assistant isn't told about, the request's own
        # address is the local one. Otherwise request.url, which reflects
        # the proxy's public host once trusted_proxies is set.
        payload = await build_public_payload(hass)
        nonce = secrets.token_urlsafe(16)
        # The cards address the page will load: its own script URL when the
        # file was found on disk, otherwise the original resource URL.
        fonts = hass.data.get(_FONTS_KEY) or PageFonts()
        csp = _content_security_policy(
            nonce, (payload or {}).get("cards_url") or "", fonts.hosts
        )
        title = entry.options.get(OPT_PUBLIC_PAGE_TITLE) or DEFAULT_PUBLIC_PAGE_TITLE
        online = int(
            ((payload or {}).get("states", {}).get(_HUB_ONLINE) or {}).get("state") or 0
        )
        origin = public_page_base(entry) or str(request.url.origin())
        return web.Response(
            text=PAGE_HTML.replace("__NONCE__", nonce)
            .replace("__PAGE_TITLE__", html.escape(title))
            .replace(
                "__DESCRIPTION__",
                f"{online} Player{'' if online == 1 else 's'} Online",
            )
            .replace(
                "__PAGE_URL__",
                html.escape(with_key(f"{origin}{PUBLIC_PAGE_URL}", entry)),
            )
            .replace(
                "__ICON_ABS_URL__",
                html.escape(with_key(f"{origin}{PUBLIC_ICON_URL}", entry)),
            )
            .replace("__JSON_URL__", html.escape(with_key(PUBLIC_JSON_URL, entry)))
            .replace("__ICON_URL__", html.escape(with_key(PUBLIC_ICON_URL, entry)))
            .replace("__MDI_CSS__", MDI_FONT_CSS)
            .replace("__ICON_SET_SCRIPT__", _icon_set_script_tag(hass, entry))
            .replace("__HIDE__", hidden_parts(entry))
            .replace("__THEME_MODE__", theme_mode(entry)),
            content_type="text/html",
            headers={
                # The HTML embeds the page key in its preview tags and
                # links, so a keyed page must not sit in shared caches.
                "Cache-Control": (
                    "private, no-cache" if page_key(entry) else "no-cache"
                ),
                "X-Robots-Tag": "noindex",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": csp,
                "X-Content-Type-Options": "nosniff",
            },
        )


class GamingStatusPublicIconView(HomeAssistantView):
    url = PUBLIC_ICON_URL
    name = "gaming_status:public_icon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        hass = request.app["hass"]
        if _rate_limited(hass, request):
            return web.Response(status=429, text="Too many requests")
        entry = _loaded_entry(hass)
        if not _request_allowed(request, entry):
            return web.Response(status=404, text="Not found")
        # A keyed page's icon URL carries the key: keep it out of shared caches.
        cache = "private" if page_key(entry) else "public"
        return web.FileResponse(
            _ICON_PATH, headers={"Cache-Control": f"{cache}, max-age=86400"}
        )


class GamingStatusPublicScriptView(HomeAssistantView):
    """The cards script, the icon set, and the theme's fonts, under the
    page's own address so a proxy or tunnel only has to pass
    /gaming_status/public and the data URL. Only those files: the cards and
    font files are the ones the current snapshot found in the owner's
    dashboard resources and theme, never a path from the request."""

    url = PUBLIC_SCRIPT_URL + "/{name}"
    name = "gaming_status:public_script"
    requires_auth = False

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        hass = request.app["hass"]
        if _rate_limited(hass, request):
            return web.Response(status=429, text="Too many requests")
        entry = _loaded_entry(hass)
        if not _request_allowed(request, entry):
            return web.Response(status=404, text="Not found")
        path: Path | None = None
        # Module scripts need a JavaScript type, and nosniff makes browsers
        # enforce it; don't leave it to the host's guess.
        content_type = "text/javascript; charset=utf-8"
        # The URL is versioned, so it can be cached; a keyed page's URL
        # carries the key, so it stays out of shared caches.
        cache = "private" if page_key(entry) else "public"
        headers = {
            "Cache-Control": f"{cache}, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex",
        }
        if name == _ICONS_SCRIPT_NAME:
            from .frontend_icons import icon_set_path

            path = icon_set_path()
        elif name == _CARDS_SCRIPT_NAME:
            # Refreshes a stale snapshot, so a cards update or a changed
            # Cards script URL is picked up (cached otherwise).
            if await build_public_payload(hass) is None:
                return web.Response(status=404, text="Not found")
            path = hass.data.get(_CARDS_FILE_KEY)
        elif name == _FONTS_CSS_NAME or name.endswith(tuple(FONT_TYPES)):
            if await build_public_payload(hass) is None:
                return web.Response(status=404, text="Not found")
            fonts = hass.data.get(_FONTS_KEY) or PageFonts()
            if name == _FONTS_CSS_NAME and fonts.css:
                return web.Response(
                    text=fonts.css, content_type="text/css", headers=headers
                )
            path = fonts.files.get(name)
            content_type = FONT_TYPES.get(Path(name).suffix, content_type)
        if path is None:
            return web.Response(status=404, text="Not found")
        return web.FileResponse(path, headers={**headers, "Content-Type": content_type})


class GamingStatusPublicAvatarView(HomeAssistantView):
    """Serves a gamerpic image entity's bytes under an opaque alias (see
    _AvatarAliases), so the page can show avatars without its image URLs
    naming the gamertag. Only images the current public snapshot
    references are served."""

    url = PUBLIC_AVATAR_URL + "/{alias}"
    name = "gaming_status:public_avatar"
    requires_auth = False

    async def get(self, request: web.Request, alias: str) -> web.Response:
        hass = request.app["hass"]
        if _rate_limited(hass, request):
            return web.Response(status=429, text="Too many requests")
        entry = _loaded_entry(hass)
        if not _request_allowed(request, entry):
            return web.Response(status=404, text="Not found")
        # Refreshes the alias map if the snapshot is stale, so a player who
        # just left the public page stops being served (cached otherwise).
        if await build_public_payload(hass) is None:
            return web.Response(status=404, text="Not found")
        target = (hass.data.get(_AVATAR_ALIASES_KEY) or {}).get(alias)
        if not target:
            return web.Response(status=404, text="Not found")
        if target.startswith("https://"):
            content, content_type = await _remote_avatar(hass, target)
        else:
            content, content_type = await _entity_avatar(hass, target)
        if not content or content_type not in _AVATAR_CONTENT_TYPES:
            return web.Response(status=404, text="Not found")
        return web.Response(
            body=content,
            content_type=content_type,
            headers={
                "Cache-Control": (
                    f"{'private' if page_key(entry) else 'public'}, "
                    f"max-age={CACHE_SECONDS}"
                ),
                "Referrer-Policy": "no-referrer",
                "X-Robots-Tag": "noindex",
                "X-Content-Type-Options": "nosniff",
                # Inert even if the image is opened directly instead of
                # shown in an <img> (which ignores this header).
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )


async def _entity_avatar(
    hass: HomeAssistant, entity_id: str
) -> tuple[bytes | None, str]:
    """An Xbox/PlayStation gamerpic image entity's bytes and content type."""
    component = hass.data.get("image")
    entity = component.get_entity(entity_id) if component else None
    if entity is None:
        return None, ""
    try:
        async with asyncio.timeout(_AVATAR_TIMEOUT_SECONDS):
            content = await entity.async_image()
    except Exception:
        _LOGGER.debug(
            "[Gaming Status] Public avatar %s failed", entity_id, exc_info=True
        )
        return None, ""
    return content, (entity.content_type or "").split(";")[0].strip().lower()


async def _remote_avatar(hass: HomeAssistant, url: str) -> tuple[bytes | None, str]:
    """A Discord avatar fetched by Home Assistant (so the page's own URLs
    never name the account), cached for a few minutes. Failures are cached
    too, so visitors can't make Home Assistant re-request Discord on every
    page load. The type comes from the bytes, not from what Discord says."""
    from . import utils

    cache: dict = hass.data.setdefault(_REMOTE_AVATARS_KEY, {})
    now = time.monotonic()
    hit = cache.get(url)
    if hit and now - hit[0] < _REMOTE_AVATAR_CACHE_SECONDS:
        return hit[1], hit[2]
    content = None
    try:
        if await utils.is_public_url(hass, url):
            async with asyncio.timeout(_AVATAR_TIMEOUT_SECONDS):
                content = await utils._fetch_public_image(
                    hass, async_get_clientsession(hass), url, _AVATAR_TIMEOUT_SECONDS
                )
    except Exception:
        _LOGGER.debug("[Gaming Status] Public Discord avatar failed", exc_info=True)
    content_type = _sniff_image_type(content) if content else ""
    if len(cache) >= _REMOTE_AVATAR_CACHE_MAX:
        for stale in [
            u
            for u, (at, _c, _t) in cache.items()
            if now - at >= _REMOTE_AVATAR_CACHE_SECONDS
        ]:
            del cache[stale]
        if len(cache) >= _REMOTE_AVATAR_CACHE_MAX:
            cache.clear()
    cache[url] = (now, content, content_type)
    return content, content_type


def _sniff_image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


# ---------------------------------------------------------------------------
# Page shell: theme variables + <ha-card>/<ha-icon> stand-ins + card host
# ---------------------------------------------------------------------------

PAGE_HTML = r"""<!doctype html>
<html lang="en" data-theme="__THEME_MODE__" data-hide="__HIDE__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<title>__PAGE_TITLE__</title>
<meta name="description" content="__DESCRIPTION__">
<meta property="og:type" content="website">
<meta property="og:title" content="__PAGE_TITLE__">
<meta property="og:description" content="__DESCRIPTION__">
<meta property="og:url" content="__PAGE_URL__">
<meta property="og:image" content="__ICON_ABS_URL__">
<meta name="twitter:card" content="summary">
<link rel="icon" type="image/png" href="__ICON_URL__">
<link rel="stylesheet" href="__MDI_CSS__">
__ICON_SET_SCRIPT__
<style>
/* Home Assistant's default theme variables, which the cards read. */
:root{
  --primary-font-family:Roboto,"Segoe UI",system-ui,-apple-system,sans-serif;
  --primary-color:#03a9f4; --text-primary-color:#ffffff;
  --primary-text-color:#212121; --secondary-text-color:#727272;
  --primary-background-color:#fafafa; --secondary-background-color:#e5e5e5;
  --card-background-color:#ffffff; --divider-color:rgba(0,0,0,.12);
  --error-color:#db4437; --success-color:#43a047;
  --ha-card-border-radius:12px; --ha-card-box-shadow:none;
  color-scheme:light;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
  --primary-text-color:#e1e1e1; --secondary-text-color:#9b9b9b;
  --primary-background-color:#111111; --secondary-background-color:#282828;
  --card-background-color:#1c1c1c; --divider-color:rgba(225,225,225,.12);
  color-scheme:dark}}
:root[data-theme="dark"]{
  --primary-text-color:#e1e1e1; --secondary-text-color:#9b9b9b;
  --primary-background-color:#111111; --secondary-background-color:#282828;
  --card-background-color:#1c1c1c; --divider-color:rgba(225,225,225,.12);
  color-scheme:dark}
*{box-sizing:border-box}
html{scroll-padding-top:env(safe-area-inset-top,0px)}
body{margin:0;background:var(--primary-background-color);color:var(--primary-text-color);
  font-family:var(--ha-font-family-body,var(--primary-font-family));
  padding:env(safe-area-inset-top,0px) 0 env(safe-area-inset-bottom,0px)}
header{max-width:1280px;margin:0 auto;padding:24px 16px 8px;
  display:flex;align-items:center;gap:12px}
/* Sized to the title + subtitle block beside it: both line heights plus
   the gap between them (kept in sync with h1/#sub below). */
header .icon{flex:none;display:block;object-fit:contain;
  width:calc(28px*1.2 + 4px + 14px*1.2);height:calc(28px*1.2 + 4px + 14px*1.2)}
h1{font-family:var(--ha-font-family-heading,inherit);font-size:28px;line-height:1.2;font-weight:400;margin:0}
#sub{color:var(--secondary-text-color);margin:4px 0 0;font-size:14px;line-height:1.2}
main{max-width:1280px;margin:0 auto;padding:8px 16px 32px;
  columns:3 420px;column-gap:16px}
main>*{break-inside:avoid;display:block;margin-bottom:16px}
.group{display:flex;flex-direction:column;gap:16px}
.group>*{display:block}
/* A card that hides itself (e.g. an auto-hiding slideshow) sets an inline
   display:none; hide its wrapper too so no empty gap is left behind. */
.group:not(:has(>:not([style*="display: none"]))){display:none}
/* A mirrored sections view, arranged as Home Assistant's hui-sections-view
   and hui-grid-section do, including the theme variables they read. The
   script sets --cols, the columns that fit. */
.sections{--gap:var(--ha-view-sections-column-gap,32px);
  --col-min:var(--ha-view-sections-column-min-width,320px);
  --page:calc(var(--cols)*(var(--ha-view-sections-column-max-width,500px) + var(--gap)) + var(--gap))}
@media (max-width:600px){.sections{--gap:var(--ha-view-sections-narrow-column-gap,8px)}}
.sections :is(header,main,#status){max-width:var(--page);padding-left:var(--gap);padding-right:var(--gap)}
.sections main{display:grid;align-items:start;grid-template-columns:repeat(var(--cols),minmax(0,1fr));
  gap:var(--ha-view-sections-row-gap,24px) var(--gap)}
.sections main.dense{grid-auto-flow:row dense}
.sections .group{--r:var(--ha-section-grid-row-height,56px);--rg:var(--ha-section-grid-row-gap,8px);
  --span:min(var(--want),var(--cols));margin:0;
  grid-column:span var(--span);grid-row:span var(--tall);display:grid;
  grid-template-columns:repeat(calc(12*var(--span)),minmax(0,1fr));
  gap:var(--rg) var(--ha-section-grid-column-gap,8px)}
.cell{min-width:0;grid-column:span min(var(--w),12*var(--span))}
.cell.full{grid-column:1/-1}
.cell.fit{grid-row:span var(--h);height:calc(var(--h)*(var(--r) + var(--rg)) - var(--rg))}
.cell>*{display:block}
.cell:not(:has(>:not([style*="display: none"]))){display:none}
/* A panel view is one card across the page. */
.panel main{columns:auto}
.stack{display:flex!important;flex-direction:column;gap:var(--vertical-stack-card-gap,var(--stack-card-gap,8px))}
.stack>*{display:block;min-width:0}
.stack.horizontal{display:grid!important;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);
  gap:var(--horizontal-stack-card-gap,var(--stack-card-gap,8px))}
.stack.grid{display:grid!important;grid-template-columns:repeat(var(--n),minmax(0,1fr));gap:var(--grid-card-gap,8px)}
.stack.square{grid-auto-rows:1fr}
.stack.square::before{content:"";width:0;padding-bottom:100%;grid-area:1/1}
.stack.square>:first-child{grid-area:1/1}
.stack:not(:has(>:not([style*="display: none"]))){display:none!important}
.fit>.stack{height:100%}
.msg{color:var(--secondary-text-color);column-span:all}
footer{text-align:center;color:var(--secondary-text-color);font-size:12px;padding-bottom:24px}
footer a{color:inherit}
/* The owner can turn off the header and footer. The header's status line
   (loading, or what went wrong) then shows here instead. */
#status{display:none;max-width:1280px;margin:0 auto;padding:16px 16px 0}
[data-hide~="header"] header,[data-hide~="footer"] footer{display:none}
[data-hide~="header"] #status:not(:empty){display:block}
[data-hide~="header"] main{padding-top:16px}
</style>
</head>
<body>
<header><img class="icon" src="__ICON_URL__" alt="">
<div><h1 id="title">__PAGE_TITLE__</h1><p id="sub">Loading…</p></div></header>
<p id="status" class="msg" role="status">Loading…</p>
<main id="cards" aria-live="polite"></main>
<footer><span id="updated"></span>Powered by <a href="https://github.com/adamjthompson/Gaming-Status/" target="_blank" rel="noopener noreferrer">Gaming Status</a> for Home Assistant</footer>
<script nonce="__NONCE__">
const JSON_URL="__JSON_URL__", MDI_CSS="__MDI_CSS__";

// --- Stand-ins for Home Assistant's own frontend elements -----------------
if(!customElements.get("ha-card")){
  customElements.define("ha-card",class extends HTMLElement{
    constructor(){super();this.attachShadow({mode:"open"}).innerHTML=
      `<style>:host{display:block;background:var(--ha-card-background,var(--card-background-color));
       border-radius:var(--ha-card-border-radius,12px);box-shadow:var(--ha-card-box-shadow,none);
       color:var(--primary-text-color);position:relative;overflow:hidden}
       .h{font-family:var(--ha-card-header-font-family,inherit);font-size:24px;padding:24px 16px 16px;line-height:1.3}</style><div class="h" hidden></div><slot></slot>`}
    static get observedAttributes(){return["header"]}
    attributeChangedCallback(_,__,v){const h=this.shadowRoot.querySelector(".h");h.hidden=!v;h.textContent=v||""}
    set header(v){v?this.setAttribute("header",v):this.removeAttribute("header")}
  });
}
// Icons drawn before the "gaming-status:" icon set registers wait here and
// are redrawn when it does: one listener for all of them, and a removed icon
// stops waiting, so nothing piles up if the icon set never loads.
const pendingIcons=new Set();
addEventListener("gaming-status-icons-registered",()=>{
  const waiting=[...pendingIcons];pendingIcons.clear();
  waiting.forEach(el=>el._set(el.getAttribute("icon")))});
if(!customElements.get("ha-icon")){
  customElements.define("ha-icon",class extends HTMLElement{
    constructor(){super();this.attachShadow({mode:"open"}).innerHTML=
      `<link rel="stylesheet" href="${MDI_CSS}"><style>:host{display:inline-flex;vertical-align:middle;
       width:var(--mdc-icon-size,24px);height:var(--mdc-icon-size,24px);align-items:center;justify-content:center}
       span{font-size:var(--mdc-icon-size,24px);line-height:1}</style><span class="mdi"></span>`}
    static get observedAttributes(){return["icon"]}
    attributeChangedCallback(_,__,v){this._set(v)}
    disconnectedCallback(){pendingIcons.delete(this)}
    set icon(v){this.setAttribute("icon",v||"")} get icon(){return this.getAttribute("icon")}
    _set(v){const s=this.shadowRoot.querySelector("span");v=v||"";
      // "prefix:name" icons other than mdi come from a registered custom
      // icon set (the integration's "gaming-status:" logos), drawn inline
      // in the current text color like Home Assistant does.
      const i=v.indexOf(":"),pre=i>0?v.slice(0,i):"mdi",name=i>0?v.slice(i+1):v;
      if(pre==="mdi"){s.innerHTML="";s.className=name?"mdi mdi-"+name:"mdi";return}
      s.className="";s.innerHTML="";
      const set=(window.customIcons||{})[pre];
      if(!set){pendingIcons.add(this);return}
      set.getIcon(name).then(ic=>{if(this.getAttribute("icon")!==v||!ic||!ic.path)return;
        const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
        svg.setAttribute("viewBox",ic.viewBox||"0 0 24 24");svg.setAttribute("fill","currentColor");
        svg.style.cssText="width:var(--mdc-icon-size,24px);height:var(--mdc-icon-size,24px);display:block";
        const path=document.createElementNS("http://www.w3.org/2000/svg","path");
        path.setAttribute("d",ic.path);svg.append(path);s.replaceChildren(svg)})}
  });
}

// --- Theme -----------------------------------------------------------------
const darkQuery=matchMedia("(prefers-color-scheme: dark)");
let theme=null, themeProps=[], lastStates=null;
function isDark(){const m=document.documentElement.dataset.theme;
  return m==="dark"||(m!=="light"&&darkQuery.matches)}
function applyTheme(){
  const root=document.documentElement.style;
  themeProps.forEach(p=>root.removeProperty(p)); themeProps=[];
  if(!theme)return;
  const vars={...theme.base,...(isDark()?theme.dark:theme.light)};
  // Home Assistant's font setting is --ha-font-family-body; the cards' chart
  // labels still read the older name, which newer themes don't set.
  const font=vars["--ha-font-family-body"];
  if(font&&!vars["--primary-font-family"]&&!font.includes("--primary-font-family"))
    vars["--primary-font-family"]=font;
  for(const[k,v]of Object.entries(vars)){root.setProperty(k,v);themeProps.push(k)}
}
// The stylesheets that load the theme's fonts, each added once.
const fontUrls=new Set();
function loadFonts(urls){for(const url of urls||[]){if(fontUrls.has(url))continue;
  fontUrls.add(url);document.head.append(Object.assign(document.createElement("link"),{rel:"stylesheet",href:url}))}}
darkQuery.addEventListener("change",()=>{applyTheme();
  if(lastStates){const h=makeHass(lastStates);cards.forEach(c=>{c.hass=h})}});

// --- Read-only hass stand-in ----------------------------------------------
let playHistory={};
function makeHass(states){
  const dark=isDark();
  const lang=navigator.language||"en";
  const nope=()=>Promise.reject(new Error("Read-only public page"));
  return{states,language:lang,locale:{language:lang,number_format:"language",time_format:"language"},
    themes:{darkMode:dark},selectedTheme:null,user:{is_admin:false,name:"Guest"},
    callService:nope,callApi:nope,connection:null,
    // The one request the cards may make, answered from the snapshot.
    callWS:m=>{const h=m.type==="gaming_status/play_history"&&playHistory[(m.achievements?"achievements_":"")+(m.daily?"days":m.range)+(m.rolling?"_rolling":"")];
      return h?Promise.resolve(h):nope()},
    // Home Assistant's time zone, so charts bucket days like the server does.
    config:{time_zone:timeZone},
    // Tells the cards there's no Home Assistant UI here (e.g. no more-info dialog).
    readOnly:true};
}

let cards=[], layoutKey="", scriptUrl=null, timeZone="";
function loadScript(url){return new Promise((ok,fail)=>{
  if(scriptUrl===url)return ok(); const s=document.createElement("script");
  s.type="module";s.src=url;s.onload=()=>{scriptUrl=url;ok()};s.onerror=()=>{s.remove();fail(new Error("cards script failed to load: "+url))};
  document.head.append(s)})}

function msg(text){arrange(null);document.getElementById("cards").replaceChildren(
  Object.assign(document.createElement("p"),{className:"msg",textContent:text}))}

async function makeCard(item,hass){
  await customElements.whenDefined(item.type);
  const Card=customElements.get(item.type);
  const el=document.createElement(item.type);
  el.setConfig({...(Card.getStubConfig?Card.getStubConfig():{}),...item.config});
  el.hass=hass; return el;
}
async function makeStack(item,hass,made){
  const el=document.createElement("div");
  el.className="stack "+item.stack+(item.square?" square":"");
  if(item.columns)el.style.setProperty("--n",item.columns);
  for(const child of item.cards)await add(el,child,hass,made);
  return el.childElementCount?el:null;
}
// Adds a card or a stack of cards; one that fails is left out.
async function add(box,item,hass,made){
  if(item.stack){const el=await makeStack(item,hass,made);if(el)box.append(el);return el}
  try{const el=await makeCard(item,hass);box.append(el);made.push(el);return el}
  catch(e){console.warn("Gaming Status: skipped card",item.type,e);return null}
}
// A card's place in its section: the size it was given, else its own
// default, within the smallest and largest it allows.
function sizeCell(cell,el,size){
  const o={columns:12,rows:"auto",...(el.getGridOptions?el.getGridOptions():{}),...size};
  const fit=(v,min,max)=>Math.min(Math.max(v,min||1),max||Infinity);
  if(o.columns==="full")cell.classList.add("full");
  else cell.style.setProperty("--w",fit(o.columns,o.min_columns,o.max_columns));
  if(typeof o.rows==="number"){cell.classList.add("fit");
    cell.style.setProperty("--h",fit(o.rows,o.min_rows,o.max_rows))}
}
async function build(groups,grid,hass){
  const box=document.getElementById("cards"); const blocks=[]; const made=[];
  const spans=grid&&grid.spans;
  for(const[i,group]of groups.entries()){
    const block=document.createElement("div"); block.className="group";
    if(spans){block.style.setProperty("--want",spans[i][0]);block.style.setProperty("--tall",spans[i][1])}
    for(const item of group){
      if(!spans){await add(block,item,hass,made);continue}
      const cell=document.createElement("div"); cell.className="cell";
      const el=await add(cell,item,hass,made);
      if(el){sizeCell(cell,el,item.size);block.append(cell)}
    }
    if(block.childElementCount)blocks.push(block);
  }
  box.replaceChildren(...blocks); cards=made; arrange(grid);
  if(!made.length)msg("No cards to show yet.");
}
// How many columns fit, counted as Home Assistant counts them. A dashboard
// has the sidebar beside it unless the window is narrow, so its width is left
// out: the page then has the columns the dashboard has in the same window.
const SIDEBAR=256, NARROW=870;
let currentGrid=null;
function arrange(grid){
  currentGrid=grid; const body=document.body, spans=grid&&grid.spans;
  body.classList.toggle("sections",!!spans); body.classList.toggle("panel",!!(grid&&grid.panel));
  document.getElementById("cards").classList.toggle("dense",!!(spans&&grid.dense));
  if(!spans)return;
  const style=getComputedStyle(body), px=n=>parseFloat(style.getPropertyValue(n))||0;
  const wide=innerWidth>NARROW?body.clientWidth-SIDEBAR:body.clientWidth, gap=px("--gap");
  const fits=Math.floor((wide-gap)/((px("--col-min")||320)+gap));
  const wanted=spans.reduce((sum,span)=>sum+span[0],0);
  body.style.setProperty("--cols",Math.max(1,Math.min(fits,grid.columns,wanted)));
}
addEventListener("resize",()=>{if(currentGrid)arrange(currentGrid)});

// Each step names what failed, so a visitor (or you, debugging a proxy or
// tunnel) can tell a blocked data request from a blocked cards script.
let timer=0, due=0, busy=false;
async function refresh(){
  busy=true;
  let next=60, step="data";
  const sub=document.getElementById("sub"), status=document.getElementById("status");
  try{
    let r;
    try{r=await fetch(JSON_URL,{cache:"no-store"})}
    catch(e){step="network";throw e}
    if(r.status===404){status.textContent="";msg("This page isn’t enabled right now.");return}
    if(!r.ok){step="status:"+r.status;throw new Error("HTTP "+r.status)}
    let d;
    try{d=await r.json()}catch(e){step="json";throw e}
    next=d.refresh_seconds||60;
    document.title=d.title; document.getElementById("title").textContent=d.title;
    document.documentElement.dataset.theme=d.theme_mode||"auto";
    document.documentElement.dataset.hide=d.hide||"";
    theme=d.theme||null; applyTheme(); loadFonts(d.font_urls); lastStates=d.states; playHistory=d.history||{}; timeZone=d.time_zone||"";
    const on=Object.values(d.states).filter(s=>s.entity_id.endsWith("_master")&&
      !["offline","unknown","unavailable","source missing"].includes(String(s.state).toLowerCase())).length;
    sub.textContent=`${on} Player${on===1?"":"s"} Online`;
    const at=new Date(d.generated_at);
    document.getElementById("updated").textContent=isNaN(at)?"":
      `Updated ${at.toLocaleTimeString([],{hour:"numeric",minute:"2-digit"})} · `;
    step="script";
    if(d.cards_url)await loadScript(d.cards_url);
    step="render";
    const hass=makeHass(d.states); const key=JSON.stringify([d.layout,d.grid]);
    if(d.notice){layoutKey="";cards=[];msg(d.notice)}
    else if(key!==layoutKey){layoutKey=key;await build(d.layout,d.grid,hass)}
    else cards.forEach(c=>{c.hass=hass});
    status.textContent="";
  }catch(e){
    const text=step==="network"?"Couldn’t reach the server."
      :step.startsWith("status:")?`The server returned an error (${step.slice(7)}).`
      :step==="json"?"The server sent something other than page data (a proxy or security page?)."
      :step==="script"?"Couldn’t load Gaming Status Cards."
      :step==="render"?"Couldn’t display the cards."
      :"Couldn’t load page data.";
    sub.textContent=status.textContent=text+" Retrying…";
    console.warn("Gaming Status:",text,e);
  }
  finally{busy=false; due=Date.now()+next*1000; later()}
}
// Nothing's asked for while the tab is hidden. Back in view, it's updated at
// once if it would have been by now.
function later(){
  clearTimeout(timer);
  if(!busy&&!document.hidden)timer=setTimeout(refresh,Math.max(0,due-Date.now()));
}
document.addEventListener("visibilitychange",later);
refresh();
</script>
</body>
</html>
"""
