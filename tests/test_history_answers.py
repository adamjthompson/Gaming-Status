"""Voice answers about a period, and the game pop-up's details."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.helpers import intent
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.gaming_status import utils
from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.game_details import async_game_details
from custom_components.gaming_status.intent import _find_game

MASTER = "sensor.gaming_status_maya_master"


@pytest.fixture(autouse=True)
async def _assist(hass):
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "intent", {})


@pytest.fixture
def _june(freezer):
    """A Wednesday in the middle of a month, away from the edges of periods."""
    freezer.move_to("2026-06-17 20:00:00+00:00")


async def _played(hass, game, day, minutes=60, platform="steam"):
    start = dt_util.start_of_local_day(datetime.fromisoformat(day)) + timedelta(hours=9)
    await hass.services.async_call(
        DOMAIN,
        "add_session",
        {
            "player": "Maya",
            "platform": platform,
            "game": game,
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(minutes=minutes)).isoformat(),
        },
        blocking=True,
    )
    await hass.async_block_till_done()


async def _ask(hass, period, game=None, player="Maya", assistant=None):
    slots = {"player": {"value": player}, "period": {"value": period}}
    if game:
        slots["game"] = {"value": game}
    response = await intent.async_handle(
        hass, "test", "GamingStatusPlaySummary", slots, assistant=assistant
    )
    return response.speech["plain"]["speech"]


@pytest.mark.usefixtures("_june")
async def test_periods(hass, entry):
    await _played(hass, "Hades", "2026-06-17", 90)
    await _played(hass, "Celeste", "2026-06-16", 30)
    await _played(hass, "Hades", "2026-06-10", 60)
    await _played(hass, "Hades", "2026-05-20", 120)
    today = await _ask(hass, "today")
    assert today.startswith(
        "Maya played for 1 hour and 30 minutes today. "
        'The top game was "Hades" (1 hour and 30 minutes).'
    )
    assert '"Celeste" (30 minutes)' in await _ask(hass, "yesterday")
    week = await _ask(hass, "this week")
    assert "2 hours this week, in 2 sessions" in week
    assert '"Hades" (1 hour and 30 minutes) and "Celeste" (30 minutes)' in week
    assert "1 hour last week, in 1 session" in await _ask(hass, "last week")
    assert "3 hours this month, in 3 sessions" in await _ask(hass, "This Month")
    assert "2 hours last month" in await _ask(hass, "last month")
    assert "no recorded play last year" in await _ask(hass, "last year")
    assert "5 hours in all, in 4 sessions" in await _ask(hass, "all time")


@pytest.mark.usefixtures("_june")
async def test_one_game(hass, entry):
    await _played(hass, "Halo: Combat Evolved", "2026-06-10", 60)
    await _played(hass, "Hades", "2026-06-10", 30)
    assert 'Maya played "Halo: Combat Evolved" for 1 hour this month.' in await _ask(
        hass, "this month", "halo"
    )
    assert 'no recorded play of "Doom" this month' in await _ask(
        hass, "this month", "Doom"
    )


@pytest.mark.usefixtures("_june")
async def test_says_when_history_began(hass, entry):
    await _played(hass, "Hades", "2026-06-10", 60)
    assert "The play history began on June 17, 2026." in await _ask(hass, "last month")


async def test_bad_period_and_player(hass, entry):
    with pytest.raises(intent.IntentError):
        await _ask(hass, "next week")
    assert await _ask(hass, "today", player="Nobody") == "I don't know that player."


async def test_only_exposed_players(hass, entry):
    with patch(
        "homeassistant.components.homeassistant.async_should_expose",
        return_value=False,
    ):
        answer = await _ask(hass, "today", assistant="conversation")
    assert answer.startswith("No Gaming Status players are exposed")


def test_find_game():
    games = {"Halo Infinite": 10, "Halo 3": 50, "Hades": 99}
    assert _find_game("halo 3", games) == "Halo 3"
    assert _find_game("Halo", games) == "Halo 3"
    assert _find_game("Doom", games) is None
    assert _find_game("  ", games) is None


@pytest.mark.usefixtures("_june")
async def test_game_details(hass, entry):
    await _played(hass, "Hades", "2026-04-10", 60)
    await _played(hass, "HADES", "2026-06-10", 150)
    await _played(hass, "Hades", "2026-06-16", 30)
    await _played(hass, "Hades II", "2026-06-16", 30)
    hass.data[DOMAIN]["play_archive"].record_unlocks(
        "maya",
        "steam",
        [
            {
                "name": name,
                "description": "",
                "unlocked_at": at,
            }
            for name, at in (
                ("Escaped", "2026-06-10T12:00:00+00:00"),
                ("Is There No Escape?", "2026-04-10T12:00:00+00:00"),
                ("Undated", None),
            )
        ],
        game="Hades",
        console=None,
        label="Steam",
    )
    found = await async_game_details(hass, MASTER, "hades")
    assert found["game"] == "HADES"
    assert found["total_seconds"] == 240 * 60
    assert found["session_count"] == 3
    assert found["first_session"]["start"].startswith("2026-04-10")
    assert found["last_session"]["seconds"] == 30 * 60
    assert found["longest_session"]["seconds"] == 150 * 60
    assert found["unit"] == "month"
    assert [(b["start"], b["seconds"]) for b in found["bars"]] == [
        ("2026-04-01", 3600),
        ("2026-05-01", 0),
        ("2026-06-01", 180 * 60),
    ]
    assert [a["name"] for a in found["achievements"]] == [
        "Escaped",
        "Is There No Escape?",
        "Undated",
    ]
    assert found["achievements"][2]["unlocked_at"] is None
    assert found["cover_art"] is None
    assert not found["playing_now"]


async def test_artwork_comes_from_what_is_saved(hass, entry):
    folder = Path(hass.config.path("www", "gaming_status_cache"))
    await hass.async_add_executor_job(lambda: folder.mkdir(parents=True))
    await hass.async_add_executor_job((folder / "hades_logo.png").write_bytes, b"x")
    found = await async_game_details(hass, MASTER, "Hades")
    assert found["logo_art"].startswith("/local/gaming_status_cache/hades_logo.png?v=")
    assert found["cover_art"] is None
    with patch.dict(utils.ASSET_URL_CACHE, {"hades": {"grid": "/local/a.png"}}):
        found = await async_game_details(hass, MASTER, "Hades")
    assert found["cover_art"] == "/local/a.png"


async def test_details_over_websocket(hass, entry, hass_ws_client):
    client = await hass_ws_client(hass)

    async def _get(entity_id):
        await client.send_json_auto_id(
            {
                "type": "gaming_status/game_details",
                "entity_id": entity_id,
                "game": "Hades",
            }
        )
        return await client.receive_json()

    assert (await _get(MASTER))["result"]["session_count"] == 0
    # A friend's player has no history here.
    assert (await _get("sensor.sam_master"))["error"]["code"] == "not_found"


async def test_details_need_permission(
    hass, entry, hass_ws_client, hass_read_only_access_token, hass_read_only_user
):
    assert isinstance(hass_read_only_user, MockUser)
    hass_read_only_user.mock_policy({"entities": {"entity_ids": {"light.x": True}}})
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id(
        {"type": "gaming_status/game_details", "entity_id": MASTER, "game": "Hades"}
    )
    assert (await client.receive_json())["error"]["code"] == "unauthorized"
