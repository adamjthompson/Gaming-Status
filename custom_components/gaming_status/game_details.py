"""Everything saved about one player and one game, for the cards' game pop-up.

It only reads what's already here: the play history, the last library scan,
and artwork that's already been found. Opening the pop-up never asks a store
or SteamGridDB for anything.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .device import safe_owner_slug
from .history_api import _bar_unit, _bars, _known_players, _per_bar, _unsaved
from .play_archive import get_archive
from .utils import _normalize_game_name, get_cached_remote_url, saved_art_files

# Some games have thousands. The newest are listed, and all are counted.
_MAX_ACHIEVEMENTS = 500
# {what the answer calls it: (library field, saved artwork's name)}
_ARTWORK = {
    "cover_art": ("game_cover_art", "grid"),
    "logo_art": ("game_logo_art", "logo"),
}


def _library_games(hass: HomeAssistant, owner: str, key: str) -> list[dict[str, Any]]:
    """The game's entries in the player's last library scan, one per store."""
    coordinator = hass.data.get(DOMAIN, {}).get("library_coordinators", {}).get(owner)
    data = getattr(coordinator, "data", None) or {}
    return [
        game
        for platform in (data.get("platforms") or {}).values()
        for game in platform.get("games") or []
        if _normalize_game_name(game.get("title") or "") == key
    ]


async def _artwork(
    hass: HomeAssistant, game: str, library: list[dict[str, Any]]
) -> dict[str, str | None]:
    """The game's cover and logo, from wherever they're already saved."""
    found: dict[str, str | None] = {}
    for name, (field, kind) in _ARTWORK.items():
        found[name] = get_cached_remote_url(
            game, kind, require_remote_host=False
        ) or next((g[field] for g in library if g.get(field)), None)
    if not all(found.values()):
        files = await hass.async_add_executor_job(
            saved_art_files,
            Path(hass.config.path("www", "gaming_status_cache")),
            game,
        )
        for name, (_field, kind) in _ARTWORK.items():
            found[name] = found[name] or files.get(kind)
    return found


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return dt_util.utc_from_timestamp(timestamp).isoformat()


async def async_game_details(
    hass: HomeAssistant, entity_id: str, game: str
) -> dict[str, Any] | None:
    """None if the play history can't be read. Raises KeyError for a player
    who has none here, such as a friend's."""
    sensor = _known_players(hass, [entity_id])[entity_id]
    owner = safe_owner_slug(sensor.player_name)
    key = _normalize_game_name(game)
    archive = get_archive(hass)
    saved = await archive.async_game(owner, key) if archive else None
    if saved is None:
        return None

    days: dict[str, float] = defaultdict(float)
    platforms: dict[str, float] = defaultdict(float)
    names: dict[str, float] = defaultdict(float)
    by_platform: dict[str, dict[str, dict[str, float]]] = defaultdict(dict)
    sessions = saved["sessions"]
    for session in sessions:
        platforms[session["label"]] += session["seconds"]
        names[session["game"]] += session["seconds"]
        for day, seconds in session["days"].items():
            days[day] += seconds
            total = by_platform[session["platform"]].setdefault(day, {key: 0.0})
            total[key] += seconds
    # A session that's still running is only on its sensor so far.
    labels = {session["platform"]: session["label"] for session in sessions}
    for platform_id, platform in sensor.platform_sensors.items():
        state = hass.states.get(platform_id)
        if state is None:
            continue
        for day, name, seconds in _unsaved(
            state.attributes, by_platform[platform], "", "9999"
        ):
            if _normalize_game_name(name) == key:
                days[day] += seconds
                names[name] += seconds
                platforms[labels.get(platform, platform.capitalize())] += seconds

    bars = []
    unit = None
    if days:
        start = date.fromisoformat(min(days))
        end = dt_util.now().date()
        unit = _bar_unit("all", start, end)
        spans = _bars(unit, start.replace(day=1), end)
        totals = _per_bar(spans, {day: {key: s} for day, s in days.items()})
        bars = [
            {
                "start": first.isoformat(),
                "end": last.isoformat(),
                "seconds": t.get(key, 0),
            }
            for (first, last), t in zip(spans, totals, strict=True)
        ]

    library = _library_games(hass, owner, key)
    title = max(names, key=names.__getitem__) if names else None
    longest = max(sessions, key=lambda s: s["seconds"], default=None)
    last = sessions[-1] if sessions else None
    master = hass.states.get(entity_id)
    return {
        "entity_id": entity_id,
        "game": title or next((g["title"] for g in library), game),
        # When saving started: play from before this isn't counted.
        "saved_since": saved["started"],
        "playing_now": bool(master) and _normalize_game_name(master.state) == key,
        "total_seconds": round(sum(days.values())),
        "session_count": len(sessions),
        "platforms": {name: round(seconds) for name, seconds in platforms.items()},
        "first_session": (
            {"start": _iso(sessions[0]["start_ts"]), "platform": sessions[0]["label"]}
            if sessions
            else None
        ),
        "last_session": (
            {
                "start": _iso(last["start_ts"]),
                "seconds": last["seconds"],
                "platform": last["label"],
            }
            if last
            else None
        ),
        "longest_session": (
            {"start": _iso(longest["start_ts"]), "seconds": longest["seconds"]}
            if longest
            else None
        ),
        "unit": unit,
        "bars": bars,
        "achievement_count": len(saved["unlocks"]),
        "achievements": [
            {
                **{
                    field: unlock[field]
                    for field in ("name", "description", "platform", "tier", "icon_url")
                },
                "unlocked_at": _iso(unlock["unlocked_ts"]),
            }
            for unlock in saved["unlocks"][:_MAX_ACHIEVEMENTS]
        ],
        # The store's own numbers, which can go back further than this does.
        "library": [
            {
                field: entry.get(field)
                for field in (
                    "platform",
                    "achievements_earned",
                    "achievements_total",
                    "percent",
                    "playtime_hours",
                )
            }
            for entry in library
        ],
        **await _artwork(hass, title or game, library),
    }


@callback
def async_register_game_details(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _ws_game_details)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/game_details",
        vol.Required("entity_id"): str,
        vol.Required("game"): vol.All(str, vol.Length(min=1, max=256)),
    }
)
@websocket_api.async_response
async def _ws_game_details(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entity_id = msg["entity_id"]
    # Like the sensors themselves: only for players this user can see.
    if not connection.user.permissions.check_entity(entity_id, POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Unauthorized")
        return
    try:
        details = await async_game_details(hass, entity_id, msg["game"])
    except KeyError:
        connection.send_error(
            msg["id"], "not_found", "This player's play history isn't saved here"
        )
        return
    if details is None:
        connection.send_error(
            msg["id"], "not_available", "The play history can't be read right now"
        )
        return
    connection.send_result(msg["id"], details)
