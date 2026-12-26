"""Playtime for a month, a year, or all time, for the dashboard cards.

The cards ask over Home Assistant's WebSocket API, because this much history
would be too large for a sensor's attributes. The public page, which has no
login, gets the same answers inside its own snapshot instead.

Most of it comes from the play history file. The sensors fill in what the file
can't have yet, such as a session that's still running, so a longer window
never shows less than the weekly one.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .device import safe_owner_slug
from .play_archive import get_archive
from .utils import _normalize_game_name

RANGES = ("month", "year", "all")
# Above this many months, All Time groups by year.
_MAX_MONTHS = 36
# A rolling month is four full weeks, so every bar covers 7 days.
_ROLLING_MONTH_DAYS = 28
# A difference this small is only rounding.
_ROUNDING_SECONDS = 1


def _bucket(platform: str | None) -> str:
    """The groups the Platforms card shows."""
    name = str(platform or "").lower()
    if "xbox" in name:
        return "Xbox"
    if any(word in name for word in ("playstation", "ps4", "ps5")):
        return "PlayStation"
    if "nintendo" in name:
        return "Nintendo"
    return "PC"


def _next_month(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def _range_start(range_: str, today: date, rolling: bool) -> date | None:
    """None for all time, which starts with the first day played. A rolling
    year is this month and the 11 before it."""
    if range_ == "month":
        if rolling:
            return today - timedelta(days=_ROLLING_MONTH_DAYS - 1)
        return today.replace(day=1)
    if range_ == "year":
        if rolling:
            return _next_month(today.replace(year=today.year - 1, day=1))
        return today.replace(month=1, day=1)
    return None


def _bar_unit(range_: str, start: date, today: date) -> str:
    if range_ == "month":
        return "week"
    months = (today.year - start.year) * 12 + today.month - start.month + 1
    return "year" if range_ == "all" and months > _MAX_MONTHS else "month"


def _bars(
    unit: str, start: date, today: date, rolling: bool = False
) -> list[tuple[date, date]]:
    """The first and last day of each bar. Weeks start on Sunday, or on the
    window's own first weekday if it's rolling. The first and last bars can be
    partial, since nothing outside the window counts."""
    bars = []
    first = start
    while first <= today:
        if unit == "week":
            weekday = 0 if rolling else first.isoweekday() % 7
            following = first + timedelta(days=7 - weekday)
        elif unit == "year":
            following = date(first.year + 1, 1, 1)
        else:
            following = _next_month(first)
        bars.append((first, min(following - timedelta(days=1), today)))
        first = following
    return bars


def _unsaved(
    attrs: Any, saved: dict[str, dict[str, float]], first: str, last: str
) -> list[tuple[str, str, float]]:
    """(day, game, seconds) a platform sensor has that the file doesn't.

    Each game's total is compared over the days the sensor keeps, not day by
    day: the sensor can credit a session that crosses midnight to one day,
    where the play history splits it.
    """
    days: dict[str, dict[str, float]] = {}
    by_game: dict[str, float] = defaultdict(float)
    names: dict[str, str] = {}
    for day, games in (attrs.get("play_history") or {}).items():
        if not first <= day <= last or not isinstance(games, dict):
            continue
        totals = days.setdefault(day, defaultdict(float))
        for name, seconds in games.items():
            key = _normalize_game_name(name)
            names[key] = name
            totals[key] += float(seconds or 0)
            by_game[key] += float(seconds or 0)
    if not days:
        return []

    recent = [games for day, games in saved.items() if day >= min(days)]
    found = []
    for key, seconds in by_game.items():
        missing = seconds - sum(games.get(key, 0) for games in recent)
        # A session that's still running is on the newest days.
        for day in sorted(days, reverse=True):
            if missing <= _ROUNDING_SECONDS:
                break
            more = days[day].get(key, 0) - saved.get(day, {}).get(key, 0)
            if more > 0:
                found.append((day, names[key], min(more, missing)))
                missing -= more
    return found


def _player_totals(
    hass: HomeAssistant,
    sensors: dict[str, str],
    saved: dict[str, dict[str, Any]],
    range_: str,
    first: str,
    last: str,
) -> dict[str, Any]:
    """One player's playtime, combined over their platforms."""
    days: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    spellings: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    platforms: dict[str, float] = defaultdict(float)
    longest = None
    sessions = 0

    by_platform = {platform: entity_id for entity_id, platform in sensors.items()}
    # A platform that was removed from the player still has its history.
    for platform in {**by_platform, **saved}:
        record = saved.get(platform) or {}
        for key, names in record.get("spellings", {}).items():
            for name, seconds in names.items():
                spellings[key][name] += seconds
        labels = record.get("labels", {})
        for label, seconds in labels.items():
            platforms[_bucket(label)] += seconds
        sessions += record.get("sessions", 0)
        best = record.get("longest")
        if best and (longest is None or best["seconds"] > longest["seconds"]):
            longest = best

        state = hass.states.get(by_platform.get(platform, ""))
        if state is not None:
            extra = 0.0
            for day, name, seconds in _unsaved(
                state.attributes, record.get("days", {}), first, last
            ):
                key = _normalize_game_name(name)
                days[day][key] += seconds
                spellings[key][name] += seconds
                extra += seconds
            if range_ == "all":
                # The sensor's own lifetime total goes back further than the
                # play history does.
                lifetime = (
                    float(state.attributes.get("all_time_total_hours") or 0) * 3600
                )
                extra = max(extra, lifetime - sum(labels.values()))
            if extra > 0:
                usual = max(labels, key=labels.__getitem__) if labels else platform
                platforms[_bucket(usual)] += extra

        for day, games in record.get("days", {}).items():
            for key, seconds in games.items():
                days[day][key] += seconds

    names = {
        key: max(options.items(), key=lambda item: item[1])[0]
        for key, options in spellings.items()
    }
    return {
        "days": days,
        "names": names,
        "platforms": {name: round(seconds) for name, seconds in platforms.items()},
        "longest": (
            {"game": names.get(longest["key"], ""), "seconds": longest["seconds"]}
            if longest
            else None
        ),
        "sessions": sessions,
    }


async def async_play_history(
    hass: HomeAssistant,
    range_: str,
    entity_ids: Iterable[str],
    rolling: bool = False,
) -> dict[str, Any] | None:
    """The answer for the cards, or None if the play history can't be read.
    Friends' players have none here, so they're listed as unavailable."""
    archive = get_archive(hass)
    if archive is None:
        return None
    masters = hass.data.get(DOMAIN, {}).get("master_sensors", {})
    # By the entity ID Home Assistant uses now, in case one was renamed.
    known = {sensor.entity_id: sensor for sensor in masters.values()}
    wanted = {
        entity_id: known[entity_id] for entity_id in entity_ids if entity_id in known
    }
    today = dt_util.now().date()
    start = _range_start(range_, today, rolling)
    owners = {eid: safe_owner_slug(s.player_name) for eid, s in wanted.items()}
    saved = await archive.async_play_by_day(
        set(owners.values()),
        dt_util.start_of_local_day(start) if start else None,
        dt_util.start_of_local_day(today + timedelta(days=1)),
    )
    if saved is None:
        return None

    first = start.isoformat() if start else ""
    totals = {
        entity_id: _player_totals(
            hass,
            sensor.platform_sensors,
            saved["players"].get(owners[entity_id], {}),
            range_,
            first,
            today.isoformat(),
        )
        for entity_id, sensor in wanted.items()
    }
    if start is None:
        played = [day for player in totals.values() for day in player["days"]]
        start = date.fromisoformat(min(played)) if played else today

    unit = _bar_unit(range_, start, today)
    bars = _bars(unit, start, today, rolling)
    players = {}
    for entity_id, player in totals.items():
        games: list[dict[str, float]] = [defaultdict(float) for _ in bars]
        index = 0
        for day in sorted(player["days"]):
            while index < len(bars) - 1 and day > bars[index][1].isoformat():
                index += 1
            for key, seconds in player["days"][day].items():
                if seconds > 0:
                    games[index][player["names"].get(key, key)] += seconds
        players[entity_id] = {
            "bars": [{name: round(s) for name, s in bar.items()} for bar in games],
            "platforms": player["platforms"],
            "longest": player["longest"],
            "sessions": player["sessions"],
        }
    return {
        "range": range_,
        "start": start.isoformat(),
        # When saving started: play from before this may be missing.
        "saved_since": saved["started"],
        "unit": unit,
        "bars": [
            {"start": first.isoformat(), "end": last.isoformat()}
            for first, last in bars
        ],
        "players": players,
        "unavailable": [eid for eid in entity_ids if eid not in wanted],
    }


@callback
def async_register_history_api(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _ws_play_history)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/play_history",
        vol.Required("range"): vol.In(RANGES),
        # Up to today, rather than the calendar month or year. All time has
        # no such difference.
        vol.Optional("rolling", default=False): bool,
        vol.Required("entity_ids"): vol.All(cv.ensure_list, [str], vol.Length(max=200)),
    }
)
@websocket_api.async_response
async def _ws_play_history(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    # Like the sensors themselves: only for players this user can see.
    check = connection.user.permissions.check_entity
    entity_ids = [eid for eid in msg["entity_ids"] if check(eid, POLICY_READ)]
    result = await async_play_history(hass, msg["range"], entity_ids, msg["rolling"])
    if result is None:
        connection.send_error(
            msg["id"], "not_available", "The play history can't be read right now"
        )
        return
    connection.send_result(msg["id"], result)
