"""Evidence that an Xbox session really happened.

Every sensor of Home Assistant's Xbox integration comes from one presence
response, and Xbox Live can answer the same question differently from one
poll to the next: a real session and a phantom one both flicker between the
game and "Last seen 2h ago". This module holds what tells them apart, and an
opt-in log of two other Xbox sources (each game's last time played and its
minutes played) to find out whether they can be trusted for this too.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from .utils import _format_game_name_for_display, _normalize_game_name

# The test log's own logger: switched on by setting it to "info" (see
# docs/setup/troubleshooting.md). While it's off, nothing is requested.
_LOGGER = logging.getLogger(__name__)

# The Now playing sensor's "platform" attribute for a game on a Windows PC:
# "Windows" is HA's name for WindowsOneCore, and a device type HA has no name
# for arrives as Xbox sent it.
_PC_DEVICES = frozenset({"windows", "windowsonecore", "win32", "pc"})

_LAST_SEEN_RE = re.compile(r"^\s*last seen (\d+)\s*([smhd])", re.IGNORECASE)
_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
}

# After a session ends, Xbox is asked again this many minutes later, to see
# how long its own numbers take to catch up.
FOLLOW_UP_MINUTES = (15, 60)
_RECENT_TITLES = 25


def is_pc_device(device: Any) -> bool:
    """Whether a Now playing "platform" value means a Windows PC."""
    return str(device or "").strip().lower() in _PC_DEVICES


def seen_since(status: Any, start: datetime, now: datetime) -> bool:
    """Whether a "Last seen 5m ago: Hades" status puts the player online
    after `start`. The text is rounded down, so "1h ago" can be nearly two
    hours: only the earliest time it can mean counts."""
    match = _LAST_SEEN_RE.match(str(status or ""))
    if match is None:
        return False
    unit = _UNITS[match.group(2).lower()]
    return now - unit * (int(match.group(1)) + 1) > start


def log_enabled() -> bool:
    return _LOGGER.isEnabledFor(logging.INFO)


def _display_key(name: Any) -> str:
    return _normalize_game_name(_format_game_name_for_display(str(name or "")))


def find_title(data: dict, game: str) -> dict | None:
    """The title-history entry for `game`, matched by its displayed name."""
    wanted = _display_key(game)
    return next(
        (
            title
            for title in data.get("titles") or []
            if _display_key(title.get("name")) == wanted
        ),
        None,
    )


def find_minutes_played(data: dict) -> str | None:
    """The MinutesPlayed value in a user-stats answer, wherever it's nested.
    None when the game doesn't have the stat or the player has no value."""
    groups = [data, *(data.get("groups") or [])]
    for group in groups:
        for collection in group.get("statlistscollection") or []:
            for stat in collection.get("stats") or []:
                if stat.get("name") == "MinutesPlayed" and stat.get("value"):
                    return str(stat["value"])
    return None


def _failure(err: Exception) -> str:
    status = getattr(getattr(err, "response", None), "status_code", None)
    return f"unavailable ({f'HTTP {status}' if status else type(err).__name__})"


async def _async_sample(client, xuid: str, game: str) -> tuple[str, str]:
    """(last time played, minutes played) for one game, as text to log.
    Reads the raw answers: python-xbox's models reject a whole answer when a
    field they require is missing."""
    titlehub = client.titlehub
    try:
        resp = await client.session.get(
            f"{titlehub.TITLEHUB_URL}/users/xuid({xuid})"
            "/titles/titlehistory/decoration/scid",
            params={"maxItems": _RECENT_TITLES},
            headers=titlehub._headers,
        )
        resp.raise_for_status()
        title = find_title(resp.json(), game)
    except Exception as err:
        return _failure(err), "not requested"
    if title is None:
        return f"not among the {_RECENT_TITLES} most recent games", "not requested"
    history = title.get("titleHistory") or {}
    last_played = str(history.get("lastTimePlayed") or "no value")

    stats = client.userstats
    title_id = str(title.get("titleId"))
    try:
        resp = await client.session.post(
            f"{stats.USERSTATS_URL}/batch",
            json={
                "arrangebyfield": "xuid",
                "groups": [{"name": "Hero", "titleId": title_id}],
                "stats": [{"name": "MinutesPlayed", "titleId": title_id}],
                "xuids": [xuid],
            },
            headers=stats.HEADERS_USERSTATS,
            rate_limits=stats.rate_limit_read,
        )
        resp.raise_for_status()
        minutes = find_minutes_played(resp.json()) or "no value"
    except Exception as err:
        minutes = _failure(err)
    return last_played, minutes


async def async_log_sample(
    hass, source_entity_id: str, entity_id: str, game: str, moment: str, details: str
) -> None:
    """Log what Xbox itself says about `game` at one moment of a session.
    Only reads and logs; nothing about tracking depends on it."""
    from . import utils
    from .xbox_client import get_xbox_client

    try:
        entry, session, xuid = await utils.resolve_xbox_entry_and_session(
            hass, source_entity_id
        )
        if entry is None or not xuid:
            last_played = minutes = "unavailable (no Xbox sign-in found)"
        else:
            client = get_xbox_client(hass, entry, session)
            last_played, minutes = await _async_sample(client, xuid, game)
    except Exception as err:
        last_played = minutes = _failure(err)
    _LOGGER.info(
        "Xbox evidence | %s | %s | %r | last time played: %s | minutes played: %s | %s",
        moment,
        entity_id,
        game,
        last_played,
        minutes,
        details,
    )
