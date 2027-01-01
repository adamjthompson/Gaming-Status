"""Players in the same game are announced once, and again when one joins."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from homeassistant.components.device_automation import DeviceAutomationType
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_get_device_automations,
    async_mock_service,
)

from custom_components.gaming_status import async_migrate_entry, shared_players
from custom_components.gaming_status.config_flow import GamingStatusOptionsFlow
from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.device import async_get_hub_device
from custom_components.gaming_status.notifier import GamingNotifier

EVENT = "gaming_status_playing_together"


@pytest.fixture
def changed():
    """Options that a test needs to start with."""
    return {}


@pytest.fixture
def options(options, changed):
    return {
        **options,
        "enable_notifications": True,
        "notification_endpoints": json.dumps(
            {
                "phone": {
                    "name": "Phone",
                    "type": "Mobile App",
                    "service": "notify.phone",
                },
                "tablet": {
                    "name": "Tablet",
                    "type": "Mobile App",
                    "service": "notify.tablet",
                },
            }
        ),
        "play_together_notifications": True,
        "players": json.dumps(
            {
                "Maya": {
                    "steam": "sensor.steam_maya",
                    "notify_together_destinations": ["phone"],
                },
                "Theo": {
                    "steam": "sensor.steam_theo",
                    "notify_together_destinations": ["phone", "tablet", "deleted"],
                },
                "Juno": {"steam": "sensor.steam_juno"},
                "Wren": {"steam": "sensor.steam_wren"},
            }
        ),
        **changed,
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


async def _together(hass, freezer, *players):
    await _wait(hass, freezer, 61)
    for player in players:
        await _plays(hass, player, "Hades")
    await _wait(hass, freezer, 61)


@pytest.mark.parametrize(
    ("players", "phone", "tablet"),
    [
        # Theo's methods and Maya's, and the phone they share only once.
        (("maya", "theo"), 1, 1),
        (("maya", "juno"), 1, 0),
        (("juno", "wren"), 0, 0),
    ],
)
async def test_sent_where_the_players_chose(
    hass, entry, freezer, players, phone, tablet
):
    sent = {m: async_mock_service(hass, "notify", m) for m in ("phone", "tablet")}
    events = async_capture_events(hass, EVENT)
    await _together(hass, freezer, *players)
    assert (len(sent["phone"]), len(sent["tablet"])) == (phone, tablet)
    # Automations work either way.
    assert len(events) == 1


async def test_someone_joining_is_sent_to_their_methods_too(hass, entry, freezer):
    sent = {m: async_mock_service(hass, "notify", m) for m in ("phone", "tablet")}
    await _together(hass, freezer, "maya", "juno")
    await _plays(hass, "theo", "Hades")
    await _wait(hass, freezer, 61)
    assert (len(sent["phone"]), len(sent["tablet"])) == (2, 1)
    assert "Theo" in sent["tablet"][0].data["message"]


@pytest.mark.parametrize(
    "changed", [{"play_together_notifications": False}, {"enable_notifications": False}]
)
async def test_nothing_is_sent_while_off(hass, entry, freezer):
    sent = async_mock_service(hass, "notify", "phone")
    events = async_capture_events(hass, EVENT)
    await _together(hass, freezer, "maya", "theo")
    assert not sent
    assert len(events) == 1


async def test_a_friends_player_has_its_own_methods(hass, entry, freezer, monkeypatch):
    class _Shared:
        def players(self):
            return {
                "sensor.gaming_status_friend_sam_master": {
                    "name": "Sam (Alex)",
                    "player": "Sam",
                    "key": "sam",
                }
            }

        def settings(self, _key):
            return {"notify_together_destinations": ["tablet"]}

    monkeypatch.setitem(hass.data[DOMAIN], shared_players.INSTANCE_KEY, _Shared())
    async_dispatcher_send(hass, shared_players.SIGNAL_SHARED_PLAYERS)
    sent = {m: async_mock_service(hass, "notify", m) for m in ("phone", "tablet")}
    await _together(hass, freezer, "juno", "friend_sam")
    assert (len(sent["phone"]), len(sent["tablet"])) == (0, 1)


# --- Settings ---
def _old_entry(hass, **options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        minor_version=5,
        options={
            "players": json.dumps({"Maya": {"steam": "a"}, "Theo": {}}),
            **options,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_the_old_setting_moves_to_every_player(hass):
    entry = _old_entry(hass, play_together_destinations=["phone", "tablet"])
    assert await async_migrate_entry(hass, entry)
    assert entry.minor_version == 6
    assert "play_together_destinations" not in entry.options
    assert entry.options["play_together_notifications"] is True
    assert json.loads(entry.options["players"]) == {
        "Maya": {
            "steam": "a",
            "notify_together_destinations": ["phone", "tablet"],
        },
        "Theo": {"notify_together_destinations": ["phone", "tablet"]},
    }


@pytest.mark.parametrize("options", [{}, {"play_together_destinations": []}])
async def test_it_stays_off_if_it_was(hass, options):
    entry = _old_entry(hass, **options)
    before = entry.options["players"]
    assert await async_migrate_entry(hass, entry)
    assert dict(entry.options) == {"players": before}


@pytest.fixture
def window(hass, entry):
    flow = GamingStatusOptionsFlow(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._editing_player = "Maya"
    return flow


def _names(result):
    return [str(key) for key in result["data_schema"].schema]


async def test_turned_on_in_the_notification_menu(window):
    form = await window.async_step_notifications()
    assert _names(form) == [
        "enable_notifications",
        "play_together_notifications",
        "endpoint_choice",
    ]
    await window.async_step_notifications(
        {"enable_notifications": True, "endpoint_choice": "__save__"}
    )
    assert window._options["play_together_notifications"] is False


async def test_a_players_methods_come_after_achievements(window):
    window._options["enable_achievement_tracking"] = True
    names = _names(await window.async_step_player_details())
    at = names.index("notify_together_destinations")
    assert names[at - 1] == "notify_achievement_destinations"


async def test_a_players_methods_are_kept_while_hidden(window):
    window._options["play_together_notifications"] = False
    form = await window.async_step_player_details()
    assert "notify_together_destinations" not in _names(form)
    await window.async_step_player_details({})
    maya = json.loads(window._options["players"])["Maya"]
    assert maya["notify_together_destinations"] == ["phone"]


async def test_a_players_methods_are_saved(window):
    await window.async_step_player_details({"notify_together_destinations": ["tablet"]})
    maya = json.loads(window._options["players"])["Maya"]
    assert maya["notify_together_destinations"] == ["tablet"]


async def test_deleting_a_method_removes_it_from_players(window):
    window._cleanup_endpoint_refs("phone")
    players = json.loads(window._options["players"])
    assert players["Maya"]["notify_together_destinations"] == []
    assert "phone" not in players["Theo"]["notify_together_destinations"]


@pytest.mark.parametrize("shown", [True, False])
async def test_a_friends_players_methods(window, monkeypatch, shown):
    saved = {}

    class _Shared:
        def known_players(self):
            return {"sam": "Sam (Alex)"}

        def settings(self, _key):
            return {"notify_together_destinations": ["phone"]}

        def set_settings(self, _key, _name, values):
            saved.update(values)

    monkeypatch.setattr(shared_players, "get_shared", lambda _hass: _Shared())
    window._options["play_together_notifications"] = shown
    window._editing_shared = "sam"
    names = _names(await window.async_step_shared_player())
    assert ("notify_together_destinations" in names) is shown
    await window.async_step_shared_player({})
    # Left alone while it's hidden.
    assert ("notify_together_destinations" in saved) is shown
