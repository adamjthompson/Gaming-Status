"""Playtime and achievements for a week, a month, a year, or all time, for the
dashboard cards.

The cards ask over Home Assistant's WebSocket API, because this much history
would be too large for a sensor's attributes. The public page, which has no
login, gets the same answers inside its own snapshot instead.

Most of it comes from the play history file. The sensors fill in what the file
can't have yet, such as a session that's still running, so a longer window
never shows less than the weekly one.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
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
from .play_archive import PlayArchive, get_archive
from .utils import _normalize_game_name

RANGES = ("month", "year", "all")
# The cards read the current week from the sensors, and ask only for past ones.
_WS_RANGES = ("week", *RANGES)
_MAX_BACK = 1000
_DAY = vol.All(cv.date, vol.Range(min=date(2000, 1, 1), max=date(2100, 1, 1)))
_ENTITY_IDS = vol.All(cv.ensure_list, [str], vol.Length(max=200))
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


def _add_months(day: date, months: int) -> date:
    """The 1st of the month that many months from `day`'s."""
    years, month = divmod(day.month - 1 + months, 12)
    return date(day.year + years, month + 1, 1)


def _period(
    range_: str, today: date, rolling: bool, back: int
) -> tuple[date | None, date]:
    """The first and last day of a period, `back` periods before the current
    one. The current one ends today. All time has no first day here: it starts
    with the first day played."""
    if range_ == "week":
        start = today - timedelta(days=6 if rolling else today.isoweekday() % 7)
        start -= timedelta(days=7 * back)
        end = start + timedelta(days=6)
    elif range_ == "month" and rolling:
        end = today - timedelta(days=_ROLLING_MONTH_DAYS * back)
        start = end - timedelta(days=_ROLLING_MONTH_DAYS - 1)
    elif range_ == "month":
        start = _add_months(today, -back)
        end = _add_months(start, 1) - timedelta(days=1)
    elif range_ == "year":
        # A rolling year is 12 whole months, and the current one ends with
        # this month so far.
        first = _add_months(today, -11) if rolling else today.replace(month=1)
        start = _add_months(first, -12 * back)
        end = _add_months(start, 12) - timedelta(days=1)
    else:
        return None, today
    return start, min(end, today)


def _bar_unit(range_: str, start: date, end: date) -> str:
    if range_ == "week":
        return "day"
    if range_ == "month":
        return "week"
    months = (end.year - start.year) * 12 + end.month - start.month + 1
    return "year" if range_ == "all" and months > _MAX_MONTHS else "month"


def _bars(
    unit: str, start: date, end: date, rolling: bool = False
) -> list[tuple[date, date]]:
    """The first and last day of each bar. Weeks start on Sunday, or on the
    window's own first weekday if it's rolling. The first and last bars can be
    partial, since nothing outside the window counts."""
    bars = []
    first = start
    while first <= end:
        if unit == "day":
            following = first + timedelta(days=1)
        elif unit == "week":
            weekday = 0 if rolling else first.isoweekday() % 7
            following = first + timedelta(days=7 - weekday)
        elif unit == "year":
            following = date(first.year + 1, 1, 1)
        else:
            following = _add_months(first, 1)
        bars.append((first, min(following - timedelta(days=1), end)))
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


def _sensor_attributes(
    hass: HomeAssistant, sensors: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """{platform: what _player_totals reads} from a player's sensors. Copied,
    since the sums are done in another thread."""
    found = {}
    for entity_id, platform in sensors.items():
        state = hass.states.get(entity_id)
        if state is None:
            continue
        days = state.attributes.get("play_history") or {}
        found[platform] = {
            "play_history": {
                day: dict(games)
                for day, games in days.items()
                if isinstance(games, dict)
            },
            "launcher": state.attributes.get("launcher"),
            "all_time_total_hours": state.attributes.get("all_time_total_hours"),
        }
    return found


def _player_totals(
    sensors: dict[str, dict[str, Any]],
    saved: dict[str, dict[str, Any]],
    range_: str,
    first: str,
    last: str,
) -> dict[str, Any]:
    """One player's playtime, combined over their platforms."""
    days: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    spellings: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    platforms: dict[str, float] = defaultdict(float)
    # What the PC group is made of, by launcher.
    launchers: dict[str, float] = defaultdict(float)
    platform_days: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    longest = None
    sessions = 0

    # A platform that was removed from the player still has its history.
    for platform in {**sensors, **saved}:
        record = saved.get(platform) or {}
        for key, names in record.get("spellings", {}).items():
            for name, seconds in names.items():
                spellings[key][name] += seconds
        labels = record.get("labels", {})
        for label, seconds in labels.items():
            platforms[_bucket(label)] += seconds
            if _bucket(label) == "PC":
                launchers[label] += seconds
        for day, by_label in record.get("label_days", {}).items():
            for label, seconds in by_label.items():
                platform_days[day][_bucket(label)] += seconds
        sessions += record.get("sessions", 0)
        best = record.get("longest")
        if best and (longest is None or best["seconds"] > longest["seconds"]):
            longest = best

        attributes = sensors.get(platform)
        if attributes is not None:
            label = max(labels, key=labels.__getitem__) if labels else platform
            usual = _bucket(label)
            current = label
            if platform == "gsa":
                # The Agent covers many launchers. It says which one it's on
                # now, but not which ones its older time was on.
                label = "gsa"
                current = attributes.get("launcher") or label
                if _bucket(current) != "PC":
                    current = label
            extra = 0.0
            for day, name, seconds in _unsaved(
                attributes, record.get("days", {}), first, last
            ):
                key = _normalize_game_name(name)
                days[day][key] += seconds
                spellings[key][name] += seconds
                platform_days[day][usual] += seconds
                extra += seconds
            unsaved = extra
            if range_ == "all":
                # The sensor's own lifetime total goes back further than the
                # play history does.
                lifetime = float(attributes.get("all_time_total_hours") or 0) * 3600
                extra = max(extra, lifetime - sum(labels.values()))
            if extra > 0:
                platforms[usual] += extra
                if usual == "PC":
                    launchers[current] += unsaved
                    launchers[label] += extra - unsaved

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
        "launchers": {
            name: round(seconds) for name, seconds in launchers.items() if seconds > 0
        },
        "platform_days": platform_days,
        "longest": (
            {"game": names.get(longest["key"], ""), "seconds": longest["seconds"]}
            if longest
            else None
        ),
        "sessions": sessions,
    }


def _game_colors(
    hass: HomeAssistant, sensors: Iterable[str], games: set[str]
) -> dict[str, str]:
    """{game: its artwork's main color}, for those of `games` that have one."""
    platform_sensors = hass.data.get(DOMAIN, {}).get("platform_sensors", {})
    known = {
        _normalize_game_name(name): color
        for entity_id in sensors
        if (sensor := platform_sensors.get(entity_id)) is not None
        for name, color in sensor.game_colors.items()
    }
    return {
        game: known[key]
        for game in games
        if (key := _normalize_game_name(game)) in known
    }


def _known_players(hass: HomeAssistant, entity_ids: Iterable[str]) -> dict[str, Any]:
    """{entity ID: master sensor} for the players that have a history here."""
    masters = hass.data.get(DOMAIN, {}).get("master_sensors", {})
    # By the entity ID Home Assistant uses now, in case one was renamed.
    known = {sensor.entity_id: sensor for sensor in masters.values()}
    return {eid: known[eid] for eid in entity_ids if eid in known}


def _per_bar(
    bars: list[tuple[date, date]],
    days: dict[str, dict[str, float]],
    names: dict[str, str] | None = None,
) -> list[dict[str, int]]:
    """Each bar's totals, from each day's."""
    totals: list[dict[str, float]] = [defaultdict(float) for _ in bars]
    index = 0
    for day in sorted(days):
        while index < len(bars) - 1 and day > bars[index][1].isoformat():
            index += 1
        for key, amount in days[day].items():
            if amount > 0:
                totals[index][(names or {}).get(key, key)] += amount
    return [{name: round(amount) for name, amount in bar.items()} for bar in totals]


def _colors_for(
    hass: HomeAssistant, wanted: dict[str, Any], players: dict[str, Any]
) -> dict[str, str]:
    """_game_colors for every game in the players' bars."""
    return _game_colors(
        hass,
        {eid for sensor in wanted.values() for eid in sensor.platform_sensors},
        {game for player in players.values() for bar in player["bars"] for game in bar},
    )


def _play_bars(
    sensors: dict[str, dict[str, dict[str, Any]]],
    owners: dict[str, str],
    saved: dict[str, dict[str, dict[str, Any]]],
    range_: str,
    start: date | None,
    end: date,
    rolling: bool,
    daily: bool,
) -> tuple[date, str, list[tuple[date, date]], dict[str, dict[str, Any]]]:
    """(first day, bar unit, bars, players) of async_play_history's answer."""
    first = start.isoformat() if start else ""
    totals = {
        entity_id: _player_totals(
            attributes,
            saved.get(owners[entity_id], {}),
            range_,
            first,
            end.isoformat(),
        )
        for entity_id, attributes in sensors.items()
    }
    if start is None:
        played = [day for player in totals.values() for day in player["days"]]
        start = date.fromisoformat(min(played)) if played else end

    unit = "day" if daily else _bar_unit(range_, start, end)
    bars = _bars(unit, start, end, rolling)
    players = {}
    for entity_id, player in totals.items():
        players[entity_id] = {
            "bars": _per_bar(bars, player["days"], player["names"]),
            "platforms": player["platforms"],
            "launchers": player["launchers"],
            "longest": player["longest"],
            "sessions": player["sessions"],
        }
        if daily:
            players[entity_id]["platform_bars"] = [
                {
                    name: round(seconds)
                    for name, seconds in player["platform_days"]
                    .get(day.isoformat(), {})
                    .items()
                }
                for day, _ in bars
            ]
    return start, unit, bars, players


async def async_play_history(
    hass: HomeAssistant,
    range_: str,
    entity_ids: Iterable[str],
    rolling: bool = False,
    back: int = 0,
    daily: bool = False,
) -> dict[str, Any] | None:
    """The answer for the cards, or None if the play history can't be read.
    `daily` gives a bar for each day, and what the Year Calendar card colors
    them by. All time could have too many days, so it never does.
    Friends' players have none here, so they're listed as unavailable."""
    archive = get_archive(hass)
    if archive is None:
        return None
    wanted = _known_players(hass, entity_ids)
    start, end = _period(range_, dt_util.now().date(), rolling, back)
    owners = {eid: safe_owner_slug(s.player_name) for eid, s in wanted.items()}
    saved = await archive.async_play_by_day(
        set(owners.values()),
        dt_util.start_of_local_day(start) if start else None,
        dt_util.start_of_local_day(end + timedelta(days=1)),
    )
    if saved is None:
        return None

    daily = daily and range_ != "all"
    # Only the current period can have play that isn't saved yet.
    sensors = {
        eid: {} if back else _sensor_attributes(hass, sensor.platform_sensors)
        for eid, sensor in wanted.items()
    }
    # In the executor: a long history is a lot of sums.
    start, unit, bars, players = await hass.async_add_executor_job(
        _play_bars,
        sensors,
        owners,
        saved["players"],
        range_,
        start,
        end,
        rolling,
        daily,
    )
    extras = {}
    if daily:
        extras["game_colors"] = _colors_for(hass, wanted, players)
    return {
        "range": range_,
        "start": start.isoformat(),
        # When saving started: play from before this may be missing.
        "saved_since": saved["started"],
        # Whether these players have anything before this period.
        "has_earlier": saved["earlier"],
        "unit": unit,
        "bars": [
            {"start": first.isoformat(), "end": last.isoformat()}
            for first, last in bars
        ],
        "players": players,
        "unavailable": [eid for eid in entity_ids if eid not in wanted],
        **extras,
    }


async def async_play_totals(
    hass: HomeAssistant, entity_id: str, range_: str, back: int = 0
) -> dict[str, Any] | None:
    """One player's seconds for each game in a period, for voice assistants,
    or None if the play history can't be read. `range_` can also be "today",
    and then `back` counts days."""
    if range_ == "today":
        # The week it's in, with a bar for each day.
        today = dt_util.now().date()
        day = today - timedelta(days=back)
        weeks = _period("week", today, False, 0)[0] != _period("week", day, False, 0)[0]
        found = await async_play_history(
            hass, "week", [entity_id], False, int(weeks), True
        )
    else:
        day = None
        found = await async_play_history(hass, range_, [entity_id], False, back)
    if found is None:
        return None
    player = found["players"].get(entity_id)
    games: dict[str, int] = defaultdict(int)
    for bar, played in zip(
        found["bars"], player["bars"] if player else [], strict=False
    ):
        if day is None or bar["start"] == day.isoformat():
            for name, seconds in played.items():
                games[name] += seconds
    since = found["saved_since"]
    first = day.isoformat() if day else found["start"]
    return {
        "games": dict(games),
        # Counted for the whole period only, not for one day of it.
        "sessions": player["sessions"] if player and day is None else 0,
        "saved_since": since,
        "partial": bool(since) and (range_ == "all" or first < since),
    }


def _achievement_bars(
    owners: dict[str, str],
    saved: dict[str, dict[str, Any]],
    range_: str,
    start: date | None,
    end: date,
    rolling: bool,
    daily: bool,
) -> tuple[date, str, list[tuple[date, date]], dict[str, dict[str, Any]]]:
    """_play_bars for async_achievement_history."""
    if start is None:
        days = [day for player in saved.values() for day in player["games"]]
        start = date.fromisoformat(min(days)) if days else end

    unit = "day" if daily else _bar_unit(range_, start, end)
    bars = _bars(unit, start, end, rolling)
    players = {}
    for entity_id, owner in owners.items():
        found = saved[owner]
        names = {
            key: max(options, key=options.__getitem__)
            for key, options in found["spellings"].items()
        }
        players[entity_id] = {
            "bars": _per_bar(bars, found["games"], names),
            "platform_bars": _per_bar(bars, found["platforms"]),
            "tier_bars": _per_bar(bars, found["tiers"]),
        }
    return start, unit, bars, players


async def async_achievement_history(
    hass: HomeAssistant,
    range_: str,
    entity_ids: Iterable[str],
    rolling: bool = False,
    back: int = 0,
    daily: bool = False,
) -> dict[str, Any] | None:
    """async_play_history for achievements: the bars count unlocks. Each
    player's are also split by platform and by trophy tier."""
    archive = get_archive(hass)
    if archive is None:
        return None
    wanted = _known_players(hass, entity_ids)
    start, end = _period(range_, dt_util.now().date(), rolling, back)
    owners = {eid: safe_owner_slug(s.player_name) for eid, s in wanted.items()}
    saved = await archive.async_unlocks_by_day(
        set(owners.values()),
        dt_util.start_of_local_day(start) if start else None,
        dt_util.start_of_local_day(end + timedelta(days=1)),
    )
    if saved is None:
        return None
    daily = daily and range_ != "all"
    start, unit, bars, players = await hass.async_add_executor_job(
        _achievement_bars, owners, saved["players"], range_, start, end, rolling, daily
    )
    return {
        "range": range_,
        "start": start.isoformat(),
        "saved_since": saved["started"],
        "has_earlier": saved["earlier"],
        "unit": unit,
        "bars": [
            {"start": first.isoformat(), "end": last.isoformat()}
            for first, last in bars
        ],
        "players": players,
        "unavailable": [eid for eid in entity_ids if eid not in wanted],
        **({"game_colors": _colors_for(hass, wanted, players)} if daily else {}),
    }


async def async_day_achievements(
    hass: HomeAssistant, day: date, entity_ids: Iterable[str]
) -> list[dict[str, Any]] | None:
    """Every achievement unlocked on a day, oldest first, or None if the play
    history can't be read."""
    archive = get_archive(hass)
    if archive is None:
        return None
    owners = {
        eid: safe_owner_slug(sensor.player_name)
        for eid, sensor in _known_players(hass, entity_ids).items()
    }
    found = await archive.async_unlocks(
        set(owners.values()),
        dt_util.start_of_local_day(day),
        dt_util.start_of_local_day(day + timedelta(days=1)),
    )
    if found is None:
        return None
    unlocks = sorted(
        ((eid, unlock) for eid, owner in owners.items() for unlock in found[owner]),
        key=lambda item: item[1]["unlocked_ts"],
    )
    return [
        {
            "entity_id": eid,
            **{
                key: unlock[key]
                for key in (
                    "name",
                    "description",
                    "game",
                    "platform",
                    "tier",
                    "icon_url",
                )
            },
            "unlocked_at": dt_util.utc_from_timestamp(
                unlock["unlocked_ts"]
            ).isoformat(),
        }
        for eid, unlock in unlocks
    ]


async def async_day_sessions(
    hass: HomeAssistant, day: date, entity_ids: Iterable[str]
) -> list[dict[str, Any]] | None:
    """Every saved session on a day, oldest first, or None if the play history
    can't be read."""
    archive = get_archive(hass)
    if archive is None:
        return None
    wanted = {
        eid: safe_owner_slug(sensor.player_name)
        for eid, sensor in _known_players(hass, entity_ids).items()
    }
    found = await archive.async_sessions(
        set(wanted.values()),
        dt_util.start_of_local_day(day),
        dt_util.start_of_local_day(day + timedelta(days=1)),
    )
    if found is None:
        return None
    return sorted(
        (
            {"entity_id": eid, **session}
            for eid, owner in wanted.items()
            for session in found[owner]
        ),
        key=lambda session: session["start"],
    )


@callback
def async_register_history_api(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _ws_play_history)
    websocket_api.async_register_command(hass, _ws_play_sessions)
    websocket_api.async_register_command(hass, _ws_play_achievements)
    websocket_api.async_register_command(hass, _ws_saved_games)
    websocket_api.async_register_command(hass, _ws_game_sessions)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/play_history",
        vol.Required("range"): vol.In(_WS_RANGES),
        # Up to today, rather than the calendar month or year. All time has
        # no such difference.
        vol.Optional("rolling", default=False): bool,
        # How many periods before the current one. All time has only one.
        vol.Optional("back", default=0): vol.All(int, vol.Range(0, _MAX_BACK)),
        # A bar for each day, for the Year Calendar card.
        vol.Optional("daily", default=False): bool,
        # Count achievements instead of playtime.
        vol.Optional("achievements", default=False): bool,
        vol.Required("entity_ids"): _ENTITY_IDS,
    }
)
@websocket_api.async_response
async def _ws_play_history(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    # Like the sensors themselves: only for players this user can see.
    check = connection.user.permissions.check_entity
    entity_ids = [eid for eid in msg["entity_ids"] if check(eid, POLICY_READ)]
    answer = async_achievement_history if msg["achievements"] else async_play_history
    result = await answer(
        hass, msg["range"], entity_ids, msg["rolling"], msg["back"], msg["daily"]
    )
    if result is None:
        connection.send_error(
            msg["id"], "not_available", "The play history can't be read right now"
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/play_sessions",
        vol.Required("day"): _DAY,
        vol.Required("entity_ids"): _ENTITY_IDS,
    }
)
@websocket_api.async_response
async def _ws_play_sessions(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    check = connection.user.permissions.check_entity
    entity_ids = [eid for eid in msg["entity_ids"] if check(eid, POLICY_READ)]
    sessions = await async_day_sessions(hass, msg["day"], entity_ids)
    if sessions is None:
        connection.send_error(
            msg["id"], "not_available", "The play history can't be read right now"
        )
        return
    connection.send_result(msg["id"], {"sessions": sessions})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/play_achievements",
        vol.Required("day"): _DAY,
        vol.Required("entity_ids"): _ENTITY_IDS,
    }
)
@websocket_api.async_response
async def _ws_play_achievements(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    check = connection.user.permissions.check_entity
    entity_ids = [eid for eid in msg["entity_ids"] if check(eid, POLICY_READ)]
    achievements = await async_day_achievements(hass, msg["day"], entity_ids)
    if achievements is None:
        connection.send_error(
            msg["id"], "not_available", "The play history can't be read right now"
        )
        return
    connection.send_result(msg["id"], {"achievements": achievements})


async def _async_saved_for(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    read: Callable[[PlayArchive, str], Awaitable[list[dict[str, Any]] | None]],
) -> list[dict[str, Any]] | None:
    """What the play history has for one player, on the platforms they still
    have: the actions that change it can't reach the others. None after telling
    whoever asked what's wrong."""
    entity_id = msg["entity_id"]
    if not connection.user.permissions.check_entity(entity_id, POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Unauthorized")
        return None
    sensor = _known_players(hass, [entity_id]).get(entity_id)
    if sensor is None:
        connection.send_error(
            msg["id"], "not_found", "This player's play history isn't saved here"
        )
        return None
    archive = get_archive(hass)
    found = (
        await read(archive, safe_owner_slug(sensor.player_name)) if archive else None
    )
    if found is None:
        connection.send_error(
            msg["id"], "not_available", "The play history can't be read right now"
        )
        return None
    platforms = set(sensor.platform_sensors.values())
    return [item for item in found if item["platform"] in platforms]


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/saved_games",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def _ws_saved_games(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Every game a player has sessions of, for the Game Management card."""
    games = await _async_saved_for(
        hass, connection, msg, lambda archive, owner: archive.async_saved_games(owner)
    )
    if games is not None:
        connection.send_result(msg["id"], {"games": games})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "gaming_status/game_sessions",
        vol.Required("entity_id"): str,
        vol.Required("game"): vol.All(str, vol.Length(min=1, max=256)),
    }
)
@websocket_api.async_response
async def _ws_game_sessions(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """All of a player's sessions of one game, newest first."""

    async def _read(archive: PlayArchive, owner: str) -> list[dict[str, Any]] | None:
        saved = await archive.async_game(owner, _normalize_game_name(msg["game"]))
        return saved["sessions"] if saved else None

    sessions = await _async_saved_for(hass, connection, msg, _read)
    if sessions is not None:
        fields = ("game", "platform", "label", "start_time", "seconds")
        connection.send_result(
            msg["id"],
            {"sessions": [{f: s[f] for f in fields} for s in reversed(sessions)]},
        )
