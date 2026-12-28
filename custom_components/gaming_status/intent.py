"""Assist intents: "Who's playing games?", "What is <player> playing?" and
"How long has <player> played?", answered from the master sensors, and "How
much did <player> play last month?", answered from the play history.

AI-backed assistants get these as tools via llm.py. Home Assistant's
built-in Assist only matches sentences from the user's own
custom_sentences folder, so the README ships a ready-made sentence file.
"""

from __future__ import annotations

import json
import re
from datetime import date

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, intent

from .const import DOMAIN, OPT_PLAYERS
from .device import resolve_master_entity_id
from .history_api import async_play_totals
from .utils import _normalize_game_name

INTENT_WHO_IS_PLAYING = "GamingStatusWhoIsPlaying"
INTENT_WHAT_IS_PLAYING = "GamingStatusWhatIsPlaying"
INTENT_PLAY_TIME = "GamingStatusPlayTime"
INTENT_PLAY_SUMMARY = "GamingStatusPlaySummary"
INTENTS = (
    INTENT_WHO_IS_PLAYING,
    INTENT_WHAT_IS_PLAYING,
    INTENT_PLAY_TIME,
    INTENT_PLAY_SUMMARY,
)

# {what can be asked for: (range, how many periods back)}, as history_api.py
# names them. Weeks start on Sunday, as they do on the cards.
PERIODS = {
    "today": ("today", 0),
    "yesterday": ("today", 1),
    "this week": ("week", 0),
    "last week": ("week", 1),
    "this month": ("month", 0),
    "last month": ("month", 1),
    "this year": ("year", 0),
    "last year": ("year", 1),
    "all time": ("all", 0),
}
_TOP_GAMES = 3

_OFFLINE = {"offline", "unknown", "unavailable", "source missing", ""}
# Game titles come from outside Home Assistant (Discord Rich Presence, Agent
# and Nintendo MQTT payloads), and these responses can be handed to an AI
# agent as tool output: keep a title to one short, quoted line so it reads as
# data, not instructions.
_MAX_TITLE_CHARS = 100
_NOBODY = "Nobody is playing games right now."
_NONE_EXPOSED = (
    "No Gaming Status players are exposed to this assistant. Expose a "
    "player's master sensor under Settings, Voice assistants, Expose."
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


async def async_setup_intents(hass: HomeAssistant) -> None:
    intent.async_register(hass, WhoIsPlayingIntent())
    intent.async_register(hass, WhatIsPlayingIntent())
    intent.async_register(hass, PlayTimeIntent())
    intent.async_register(hass, PlaySummaryIntent())


def player_names(hass: HomeAssistant) -> list[str]:
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        return []
    raw = entries[0].options.get(OPT_PLAYERS) or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else {}
        except ValueError:
            return []
    return list(raw) if isinstance(raw, dict) else []


def master_entity_ids(hass: HomeAssistant) -> list[str]:
    return [resolve_master_entity_id(hass, name) for name in player_names(hass)]


def _visible_players(intent_obj: intent.Intent) -> list[str]:
    """Players the asking assistant may talk about: those whose master
    sensor is exposed to it, possibly none. Only a request with no assistant
    at all (e.g. a custom sentence or script) can ask about every player.
    llm.py also hides these tools from an AI when nothing is exposed, but
    Home Assistant versions without the LLM tools platform hand every
    registered intent to AI agents, so this check is the one that holds."""
    hass = intent_obj.hass
    names = player_names(hass)
    if not intent_obj.assistant:
        return names
    from homeassistant.components.homeassistant import async_should_expose

    return [
        name
        for name in names
        if async_should_expose(
            hass, intent_obj.assistant, resolve_master_entity_id(hass, name)
        )
    ]


def _master_state(hass: HomeAssistant, name: str):
    return hass.states.get(resolve_master_entity_id(hass, name))


def _is_playing(state) -> bool:
    return bool(state) and str(state.state).lower() not in _OFFLINE


def _one_line(value, limit: int) -> str:
    text = " ".join(_CONTROL_RE.sub(" ", str(value)).split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "\u2026"
    return text


def _title(value) -> str:
    return '"' + _one_line(value, _MAX_TITLE_CHARS).replace('"', "'") + '"'


def _now_playing(name: str, state) -> str:
    platform = state.attributes.get("active_platform")
    return f"{name} is playing {_title(state.state)}" + (
        # An Agent reports its launcher's name, which comes from MQTT too.
        f" on {_one_line(platform, 40)}" if platform else ""
    )


def _hours(value) -> str:
    try:
        total_minutes = round(float(value) * 60)
    except (TypeError, ValueError):
        total_minutes = 0
    hours, minutes = divmod(total_minutes, 60)
    h = f"{hours} hour{'s' if hours != 1 else ''}"
    m = f"{minutes} minute{'s' if minutes != 1 else ''}"
    if hours and minutes:
        return f"{h} and {m}"
    return h if hours else m


class _PlayerIntent(intent.IntentHandler):
    """Base for intents that take one player name."""

    @property
    def slot_schema(self) -> dict | None:
        return {"player": cv.string}

    def _resolve_player(self, intent_obj: intent.Intent) -> str | None:
        spoken = str(intent_obj.slots["player"]["value"]).strip().casefold()
        for name in _visible_players(intent_obj):
            if name.casefold() == spoken:
                return name
        return None

    def _unknown_player(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        if (
            intent_obj.assistant
            and player_names(intent_obj.hass)
            and not _visible_players(intent_obj)
        ):
            return self._respond(intent_obj, _NONE_EXPOSED)
        return self._respond(intent_obj, "I don't know that player.")

    def _respond(self, intent_obj: intent.Intent, speech: str) -> intent.IntentResponse:
        response = intent_obj.create_response()
        response.async_set_speech(speech)
        return response


class WhoIsPlayingIntent(_PlayerIntent):
    intent_type = INTENT_WHO_IS_PLAYING
    description = (
        "Lists which Gaming Status players are playing a game right now, and what"
    )

    @property
    def slot_schema(self) -> dict | None:
        return None

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        hass = intent_obj.hass
        playing = [
            _now_playing(name, state)
            for name in _visible_players(intent_obj)
            if _is_playing(state := _master_state(hass, name))
        ]
        if not playing and intent_obj.assistant and not _visible_players(intent_obj):
            speech = _NONE_EXPOSED if player_names(hass) else _NOBODY
        elif not playing:
            speech = _NOBODY
        elif len(playing) == 1:
            speech = f"{playing[0]}."
        else:
            speech = f"{', '.join(playing[:-1])}, and {playing[-1]}."
        return self._respond(intent_obj, speech)


class WhatIsPlayingIntent(_PlayerIntent):
    intent_type = INTENT_WHAT_IS_PLAYING
    description = "Tells what game a Gaming Status player is playing right now"

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        name = self._resolve_player(intent_obj)
        if name is None:
            return self._unknown_player(intent_obj)
        state = _master_state(intent_obj.hass, name)
        if _is_playing(state):
            return self._respond(intent_obj, f"{_now_playing(name, state)}.")
        last = state.attributes.get("last_played_game") if state else None
        speech = f"{name} isn't playing anything right now." + (
            f" The last game was {_title(last)}." if last else ""
        )
        return self._respond(intent_obj, speech)


class PlayTimeIntent(_PlayerIntent):
    intent_type = INTENT_PLAY_TIME
    description = "Tells how long a Gaming Status player has played today and this week"

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        name = self._resolve_player(intent_obj)
        if name is None:
            return self._unknown_player(intent_obj)
        state = _master_state(intent_obj.hass, name)
        attrs = state.attributes if state else {}
        return self._respond(
            intent_obj,
            f"{name} has played {_hours(attrs.get('total_daily_hours'))} today "
            f"and {_hours(attrs.get('total_weekly_hours'))} this week.",
        )


def _list(items: list[str]) -> str:
    if len(items) < 3:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def _find_game(asked: str, games: dict[str, int]) -> str | None:
    """The played game someone means: the same name, or the one they've
    played most of those that contain what was said ("Halo")."""
    key = _normalize_game_name(asked)
    if not key:
        return None
    by_key = {_normalize_game_name(name): name for name in games}
    if key in by_key:
        return by_key[key]
    close = [name for k, name in by_key.items() if key in k]
    return max(close, key=games.__getitem__) if close else None


class PlaySummaryIntent(_PlayerIntent):
    intent_type = INTENT_PLAY_SUMMARY
    description = (
        "Tells how long a Gaming Status player played during a day, week, month, "
        "year, or all time, how many sessions they had, and their top games. "
        "Give a game to ask about only that one"
    )

    @property
    def slot_schema(self) -> dict | None:
        return {
            "player": cv.string,
            vol.Required(
                "period", description="One of: " + ", ".join(PERIODS)
            ): vol.All(cv.string, vol.Lower, vol.Strip, vol.In(list(PERIODS))),
            vol.Optional("game"): cv.string,
        }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        name = self._resolve_player(intent_obj)
        if name is None:
            return self._unknown_player(intent_obj)
        period = slots["period"]["value"]
        found = await async_play_totals(
            intent_obj.hass,
            resolve_master_entity_id(intent_obj.hass, name),
            *PERIODS[period],
        )
        if found is None:
            return self._respond(
                intent_obj, "The play history can't be read right now."
            )
        when = "in all" if period == "all time" else period
        games = found["games"]
        asked = str(slots.get("game", {}).get("value") or "").strip()
        if asked:
            game = _find_game(asked, games)
            speech = (
                f"{name} has no recorded play of {_title(asked)} {when}."
                if game is None
                else f"{name} played {_title(game)} for "
                f"{_hours(games[game] / 3600)} {when}."
            )
        elif not games:
            speech = f"{name} has no recorded play {when}."
        else:
            sessions = found["sessions"]
            top = sorted(games, key=games.__getitem__, reverse=True)[:_TOP_GAMES]
            speech = f"{name} played for {_hours(sum(games.values()) / 3600)} {when}"
            if sessions:
                speech += f", in {sessions} session{'s' if sessions != 1 else ''}"
            speech += (
                f". The top game{'s were' if len(top) > 1 else ' was'} "
                + _list([f"{_title(g)} ({_hours(games[g] / 3600)})" for g in top])
                + "."
            )
        # Play from before saving began may be missing.
        if found["partial"]:
            speech += f" The play history began on {_spoken_day(found['saved_since'])}."
        return self._respond(intent_obj, speech)


def _spoken_day(day: str) -> str:
    value = date.fromisoformat(day)
    return f"{value.strftime('%B')} {value.day}, {value.year}"
