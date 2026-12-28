"""Notices when two or more players are in the same game.

At least one has to be from this household; friends' players shared through
Gaming Status Server count too. Whether they're in the same match can't be
known, so nothing here says so.

A group is announced once it has lasted a minute, and again when someone new
joins. A player who drops out for a few minutes and comes back isn't new.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import EVENT_PLAYING_TOGETHER
from .device import async_get_hub_device
from .messages import event_message
from .shared_players import all_masters, async_track_masters
from .utils import _normalize_game_name

# How long a group has to last, so that passing through a launcher or
# switching games doesn't count.
CONFIRM_SECONDS = 60
# How long a player can be gone and still not be news when they return.
REJOIN_MINUTES = 10
_NOT_PLAYING = {"offline", "unknown", "unavailable", "source missing", ""}


class PlayTogether:
    """Watches every master sensor and announces groups."""

    def __init__(
        self,
        hass: HomeAssistant,
        own: dict[str, str],
        name_for: Callable[[str], str | None],
        excluded: Callable[[str], bool],
        announced: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self.hass = hass
        # Household master sensors, and their players.
        self._own = own
        self._name_for = name_for
        self._excluded = excluded
        self._announced = announced
        # {game: {master sensor: when they left it, or None while in it}}
        self._known: dict[str, dict[str, datetime | None]] = {}
        # {game: cancels its wait}
        self._waiting: dict[str, Callable[[], None]] = {}
        self._quiet_until = dt_util.utcnow()
        self._unsub: Callable[[], None] | None = None

    @callback
    def async_start(self) -> None:
        # Groups that were already playing when Home Assistant started, or
        # this was reloaded, aren't news.
        self._quiet_until = dt_util.utcnow() + timedelta(seconds=CONFIRM_SECONDS)
        self._unsub = async_track_masters(self.hass, list(self._own), self._changed)
        self._check()

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        while self._waiting:
            self._waiting.popitem()[1]()

    def _groups(self) -> dict[str, list[str]]:
        """{game: the master sensors in it}, where that's a group."""
        games: dict[str, list[str]] = {}
        for entity_id in all_masters(self.hass, list(self._own)):
            state = self.hass.states.get(entity_id)
            if state is None or state.state.lower() in _NOT_PLAYING:
                continue
            if self._excluded(state.state) or self._name_for(entity_id) is None:
                continue
            games.setdefault(_normalize_game_name(state.state), []).append(entity_id)
        return {
            game: playing
            for game, playing in games.items()
            if len(playing) > 1 and any(entity_id in self._own for entity_id in playing)
        }

    @callback
    def _changed(self, event: Event | None) -> None:
        if event is not None:
            old, new = event.data.get("old_state"), event.data.get("new_state")
            if old is not None and new is not None and old.state == new.state:
                return
        self._check()

    @callback
    def _check(self) -> None:
        now = dt_util.utcnow()
        groups = self._groups()
        for game, members in list(self._known.items()):
            playing = groups.get(game, [])
            for entity_id, left in list(members.items()):
                if entity_id not in playing:
                    members[entity_id] = left or now
                elif left is not None:
                    if now - left > timedelta(minutes=REJOIN_MINUTES):
                        del members[entity_id]
                    else:
                        members[entity_id] = None
            if all(
                left is not None and now - left > timedelta(minutes=REJOIN_MINUTES)
                for left in members.values()
            ):
                del self._known[game]

        if now < self._quiet_until:
            for game, playing in groups.items():
                self._known.setdefault(game, {}).update(dict.fromkeys(playing))
            return
        for game, playing in groups.items():
            if game not in self._waiting and self._new(game, playing):
                self._wait(game)
        for game in [g for g in self._waiting if g not in groups]:
            self._waiting.pop(game)()

    def _new(self, game: str, playing: list[str]) -> list[str]:
        return [e for e in playing if e not in self._known.get(game, {})]

    @callback
    def _wait(self, game: str) -> None:
        async def _confirmed(_now: datetime) -> None:
            self._waiting.pop(game, None)
            await self._announce(game)

        self._waiting[game] = async_call_later(self.hass, CONFIRM_SECONDS, _confirmed)

    async def _announce(self, game: str) -> None:
        playing = self._groups().get(game, [])
        joined = self._new(game, playing)
        if not joined:
            return
        before = self._known.get(game)
        self._known.setdefault(game, {}).update(dict.fromkeys(playing))
        # Those who were there first are named first.
        playing.sort(key=lambda entity_id: entity_id in joined)
        states = [s for e in playing if (s := self.hass.states.get(e))]
        art = next((s for s in states if s.attributes.get("game_cover_art")), states[0])
        hub = async_get_hub_device(self.hass)
        data = {
            "game": states[0].state,
            "players": [self._name_for(e) for e in playing],
            # Everyone, unless the group was already announced.
            "joined": [self._name_for(e) for e in (joined if before else playing)],
            "entity_ids": playing,
            "device_id": hub.id if hub else None,
            "game_cover_art": art.attributes.get("game_cover_art"),
            "game_color": art.attributes.get("game_dominant_color"),
        }
        data["message"] = event_message(EVENT_PLAYING_TOGETHER, data)
        self.hass.bus.async_fire(EVENT_PLAYING_TOGETHER, data)
        await self._announced(data)
