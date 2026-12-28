"""Players in the same game are announced once, and again when one joins."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from homeassistant.components.device_automation import DeviceAutomationType
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_get_device_automations,
    async_mock_service,
)

from custom_components.gaming_status import shared_players
from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.device import async_get_hub_device
from custom_components.gaming_status.notifier import GamingNotifier

EVENT = "gaming_status_playing_together"


@pytest.fixture
def options(options):
    return {
        **options,
        "enable_notifications": True,
        "notification_endpoints": json.dumps(
            {
                "phone": {
                    "name": "Phone",
                    "type": "Mobile App",
                    "service": "notify.phone",
                }
            }
        ),
        "play_together_destinations": ["phone"],
    }


@pytest.fixture(autouse=True)
def _no_session_alerts(monkeypatch):
    """Their wait for artwork is in real time, which a frozen clock never ends."""

    async def _nothing(*_args):
        return None

    monkeypatch.setattr(GamingNotifier, "_handle_state_change", _nothing)


async def _wait(hass, freezer, seconds):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def _plays(hass, player, game):
    hass.states.async_set(f"sensor.gaming_status_{player}_master", game)
    await hass.async_block_till_done()


async def test_announced_once(hass, entry, freezer):
    sent = async_mock_service(hass, "notify", "phone")
    events = async_capture_events(hass, EVENT)
    await _wait(hass, freezer, 61)
    await _plays(hass, "maya", "Hades")
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 30)
    assert not events
    await _wait(hass, freezer, 31)
    assert len(events) == 1
    data = events[0].data
    assert data["players"] == data["joined"] == ["Maya", "Theo"]
    assert data["message"] == "Maya and Theo are both playing Hades"
    assert data["device_id"] == async_get_hub_device(hass).id
    assert [c.data for c in sent] == [
        {"message": "Maya and Theo are both playing", "title": "Hades"}
    ]

    # A short break isn't news.
    await _plays(hass, "theo", "offline")
    await _wait(hass, freezer, 120)
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 61)
    assert len(events) == 1

    # Coming back much later is.
    await _plays(hass, "theo", "offline")
    await _wait(hass, freezer, 1200)
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 61)
    assert len(events) == 2


async def test_passing_through_does_not_count(hass, entry, freezer):
    events = async_capture_events(hass, EVENT)
    await _wait(hass, freezer, 61)
    await _plays(hass, "maya", "Hades")
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 30)
    await _plays(hass, "theo", "Celeste")
    await _wait(hass, freezer, 61)
    assert not events


async def test_already_playing_at_startup(hass, entry, freezer):
    events = async_capture_events(hass, EVENT)
    await _plays(hass, "maya", "Hades")
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 300)
    assert not events


async def test_friends_count_but_not_alone(hass, entry, freezer, monkeypatch):
    friends = {
        f"sensor.gaming_status_friend_{name}_master": {
            "name": f"{name.capitalize()} (Alex)",
            "player": name.capitalize(),
            "key": name,
        }
        for name in ("sam", "robin")
    }

    class _Shared:
        def players(self):
            return friends

        def settings(self, _key):
            return {}

    monkeypatch.setitem(hass.data[DOMAIN], shared_players.INSTANCE_KEY, _Shared())
    events = async_capture_events(hass, EVENT)
    async_dispatcher_send(hass, shared_players.SIGNAL_SHARED_PLAYERS)
    await _wait(hass, freezer, 61)
    await _plays(hass, "friend_sam", "Hades")
    await _plays(hass, "friend_robin", "Hades")
    await _wait(hass, freezer, 61)
    assert not events
    await _plays(hass, "maya", "Hades")
    await _wait(hass, freezer, 61)
    assert len(events) == 1
    assert events[0].data["message"] == (
        "Maya, Sam (Alex), and Robin (Alex) are all playing Hades"
    )
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 61)
    assert events[1].data["joined"] == ["Theo"]
    assert len(events[1].data["players"]) == 4


async def test_hub_offers_the_trigger(hass, entry):
    found = await async_get_device_automations(
        hass, DeviceAutomationType.TRIGGER, async_get_hub_device(hass).id
    )
    assert "playing_together" in {t["type"] for t in found if t["domain"] == DOMAIN}
