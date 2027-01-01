"""Play time and parental alerts when Gaming Status reloads or Home Assistant
restarts while someone is playing."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

import pytest
from homeassistant.const import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CoreState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.gaming_status.const import DOMAIN, EVENT_SCREEN_TIME_EXCEEDED

GAME = "Hades"
LIMIT = 30
MAYA = "sensor.gaming_status_maya_steam"
THEO_STEAM = "sensor.gaming_status_theo_steam"
THEO_XBOX = "sensor.gaming_status_theo_xbox"


@pytest.fixture(autouse=True)
def _clock(freezer):
    """A Wednesday morning, and nothing really sleeps while it's frozen."""
    freezer.move_to(datetime(2026, 3, 4, 18, 0, tzinfo=dt_util.UTC))
    real_sleep = asyncio.sleep
    with patch.object(asyncio, "sleep", lambda _seconds: real_sleep(0)):
        yield


def _rules(limit):
    rule = {"enabled": True, "weekday_minutes": limit, "weekend_minutes": limit}
    return json.dumps({"Maya": {"screen_time": rule}})


@pytest.fixture
def options(options, hass_storage):
    """hass_storage has to be there before the sensors load their history."""
    return {**options, "enable_parental": True, "parental_controls": _rules(LIMIT)}


class House:
    def __init__(self, hass, freezer, entry, storage):
        self.hass = hass
        self.storage = storage
        self.freezer = freezer
        self.entry = entry
        self.alerts = async_capture_events(hass, EVENT_SCREEN_TIME_EXCEEDED)
        self.passed = 0

    async def steam(self, game, player="maya"):
        attrs = {"game": game, "game_id": "1145360"} if game else {}
        self.hass.states.async_set(
            f"sensor.steam_{player}", "online" if game else "offline", attrs
        )
        await self.hass.async_block_till_done()

    async def xbox(self, game):
        self.hass.states.async_set("sensor.theo_xbox", game or "offline")
        await self.hass.async_block_till_done()

    async def wait(self, minutes, reload_every=None):
        """Let time pass in steps short enough for the 30-second updates."""
        step = reload_every or 30
        for _ in range(int(minutes * 60 / step)):
            self.freezer.tick(step)
            self.passed += step
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done()
            if reload_every:
                await self.reload()

    async def reload(self):
        assert await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()

    async def change_options(self, **options):
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, **options}
        )
        await self.hass.async_block_till_done()

    def sensor(self, entity_id=MAYA):
        return self.hass.data[DOMAIN]["platform_sensors"][entity_id]

    def today(self, *entity_ids):
        """Minutes played today, as the sensors show it."""
        return (
            sum(
                self.hass.states.get(entity_id).attributes["daily_play_time"]
                for entity_id in entity_ids or (MAYA,)
            )
            / 60
        )

    def saved(self):
        """What's in Maya's history file."""
        return deepcopy(self.storage["gaming_status.maya_steam_history"]["data"])


@pytest.fixture
def house(hass, freezer, entry, hass_storage):
    return House(hass, freezer, entry, hass_storage)


# --- Reloading -----------------------------------------------------------------


@pytest.mark.parametrize("reloads", [(), (25,), (10, 20, 29)], ids=str)
async def test_the_limit_is_noticed_on_time(house, reloads):
    await house.steam(GAME)
    for minute in reloads:
        await house.wait(minute - house.passed / 60)
        await house.reload()
        assert house.today() == pytest.approx(minute, abs=1)
    await house.wait(LIMIT - 1 - house.passed / 60)
    assert not house.alerts
    await house.wait(3)
    assert len(house.alerts) == 1


async def test_reloading_all_the_time_doesnt_stop_the_clock(house):
    """Each reload starts the 30-second updates over."""
    await house.steam(GAME)
    await house.wait(LIMIT + 2, reload_every=20)
    assert house.today() == pytest.approx(LIMIT + 2, abs=1)
    assert len(house.alerts) == 1


async def test_a_reload_after_the_session_changes_nothing(house):
    await house.steam(GAME)
    await house.wait(20)
    await house.reload()
    await house.steam(None)
    await house.wait(10)
    [session] = house.sensor()._recent_sessions
    assert session["duration_seconds"] == pytest.approx(1200, abs=30)
    before = house.today()
    await house.reload()
    assert house.today() == before == pytest.approx(20, abs=1)
    assert house.sensor()._recent_sessions == [session]


async def test_the_time_is_saved_when_home_assistant_stops(house, hass):
    await house.steam(GAME)
    await house.wait(20.5)
    house.freezer.tick(10)
    hass.set_state(CoreState.stopping)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    saved = house.saved()["internal_state"]
    hass.set_state(CoreState.running)
    assert saved["daily_play_time"] == saved["session_ticks"][GAME] == 1240


# --- What must not happen ------------------------------------------------------


async def test_a_sensor_that_never_loaded_doesnt_save(house):
    await house.steam(GAME)
    await house.wait(10)
    await house.reload()
    saved = house.saved()
    sensor = house.sensor()
    sensor._history_loaded = False
    sensor._play_history, sensor._all_time_game_seconds = {}, {}
    await sensor.async_will_remove_from_hass()
    assert house.saved() == saved


async def test_a_removed_sensor_doesnt_save(house):
    await house.steam(GAME)
    await house.wait(10)
    old = house.sensor()
    await house.reload()
    assert house.sensor() is not old
    saved = house.saved()
    old._daily_play_time = 5
    old._store.async_delay_save(old._get_store_data)
    await old._store.async_save(old._get_store_data())
    await house.wait(0.5)
    assert house.saved() == saved


@pytest.mark.parametrize("reload_after", [None, 2, 4, 5.5], ids=str)
async def test_a_takeover_neither_adds_nor_removes_time(house, reload_after):
    """Theo's Steam sensor takes the game over from the Xbox one, which stops
    counting at once and ends its session 5 minutes later."""
    await house.xbox(GAME)
    await house.wait(20)
    await house.steam(GAME, "theo")
    if reload_after:
        await house.wait(reload_after)
        await house.reload()
    await house.wait(20 - (reload_after or 0))
    assert house.hass.states.get(THEO_XBOX).state == "Offline"
    assert house.today(THEO_XBOX) == pytest.approx(20, abs=1)
    assert house.today(THEO_XBOX, THEO_STEAM) == pytest.approx(40, abs=1.5)


async def test_a_new_title_override_takes_the_session_along(house):
    await house.steam(GAME)
    await house.wait(20)
    override = {GAME: "Hades (Steam Deck)"}
    await house.change_options(game_title_overrides=json.dumps(override))
    assert house.today() == pytest.approx(20, abs=1)
    await house.wait(5)
    await house.steam(None)
    await house.wait(10)
    [session] = house.sensor()._recent_sessions
    assert session["game"] == override[GAME]
    assert house.today() == pytest.approx(25, abs=1)
    [(name, seconds)] = house.sensor()._weekly_game_breakdown.items()
    assert name == override[GAME]
    assert seconds == pytest.approx(1500, abs=60)
    assert set(house.sensor()._all_time_game_seconds) == {override[GAME]}


async def test_another_spelling_isnt_counted_twice(house):
    await house.steam("Diablo: Immortal")
    await house.wait(20)
    await house.steam("Diablo Immortal")
    await house.wait(5)
    await house.steam(None)
    await house.wait(10)
    assert len(house.sensor()._recent_sessions) == 1
    assert house.today() == pytest.approx(25, abs=1)
    assert list(house.sensor()._weekly_game_breakdown) == ["Diablo Immortal"]


# --- Alerts already sent -------------------------------------------------------


@pytest.fixture
async def over(house):
    """Maya is past the limit, and it's been said once."""
    await house.steam(GAME)
    await house.wait(LIMIT + 2)
    assert len(house.alerts) == 1
    return house


async def test_a_reload_doesnt_repeat_an_alert(over):
    for _ in range(3):
        await over.reload()
        await over.wait(2)
    assert len(over.alerts) == 1


async def test_new_rules_start_over(over):
    await over.change_options(parental_controls=_rules(LIMIT - 5))
    await over.wait(2)
    assert len(over.alerts) == 2


async def test_another_players_rules_dont(over):
    rules = json.loads(_rules(LIMIT))
    rules["Theo"] = rules["Maya"]
    await over.change_options(parental_controls=json.dumps(rules))
    await over.wait(2)
    assert len(over.alerts) == 1


async def test_turning_it_off_for_a_while_starts_over(over, hass):
    await hass.config_entries.async_unload(over.entry.entry_id)
    await over.wait(15)
    await hass.config_entries.async_setup(over.entry.entry_id)
    await hass.async_block_till_done()
    await over.wait(2)
    assert len(over.alerts) == 2
