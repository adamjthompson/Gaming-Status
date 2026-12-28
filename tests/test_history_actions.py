"""Correcting play history with the actions, including older sessions."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.device import find_platform_sensor
from custom_components.gaming_status.play_archive import get_archive

from .conftest import times


async def call(hass, action, **data):
    await hass.services.async_call(DOMAIN, action, data, blocking=True)


@pytest.fixture
async def maya(hass, entry):
    """Maya's Steam sensor, with 30 sessions: 10 more than it keeps itself."""
    for days_ago in range(30, 0, -1):
        start, end = times(days_ago)
        await call(
            hass,
            "add_session",
            player="Maya",
            platform="steam",
            game=f"Game {days_ago}",
            start_time=start,
            end_time=end,
        )
    return find_platform_sensor(hass, "Maya", "steam")


async def saved(hass, player="maya") -> list[str]:
    found = await get_archive(hass).async_sessions(
        [player], dt_util.utc_from_timestamp(0), dt_util.utcnow()
    )
    return [session["game"] for session in found[player]]


async def test_an_older_session_can_be_deleted(hass, maya):
    start, _ = times(28)
    assert maya.get_session_entry("Game 28", start) is None
    before = maya._all_time_game_seconds["Game 27"]
    await call(hass, "delete_session", player="Maya", game="Game 28", start_time=start)
    assert "Game 28" not in await saved(hass)
    assert len(await saved(hass)) == 29
    assert "Game 28" not in maya._all_time_game_seconds
    assert maya._all_time_game_seconds["Game 27"] == before
    assert maya._all_time_session_count == 29
    assert len(maya._recent_sessions) == 20


async def test_a_time_written_another_way_still_matches(hass, maya):
    start, _ = times(2)
    utc = dt_util.as_utc(dt_util.parse_datetime(start)).isoformat()
    assert utc != start
    await call(hass, "delete_session", player="Maya", game="Game 2", start_time=utc)
    assert "Game 2" not in [s["game"] for s in maya._recent_sessions]
    assert "Game 2" not in await saved(hass)


async def test_a_time_without_seconds_matches_that_minute(hass, maya):
    start = dt_util.parse_datetime(times(20)[0]).replace(second=0)
    shown = start.strftime("%Y-%m-%d %H:%M")
    await call(hass, "delete_session", player="Maya", game="Game 20", start_time=shown)
    assert "Game 20" not in await saved(hass)
    earlier = (start - timedelta(days=5, minutes=1)).strftime("%Y-%m-%d %H:%M")
    with pytest.raises(ServiceValidationError):
        await call(
            hass, "delete_session", player="Maya", game="Game 25", start_time=earlier
        )


async def test_times_are_in_the_home_time_zone(hass, entry):
    await call(
        hass,
        "add_session",
        player="Maya",
        platform="steam",
        game="Hades",
        start_time="2026-11-03 19:42",
        end_time="2026-11-03 20:42",
    )
    session = find_platform_sensor(hass, "Maya", "steam")._recent_sessions[0]
    start = dt_util.parse_datetime(session["start_time"])
    assert start == dt_util.parse_datetime("2026-11-03T19:42:00-08:00")


async def test_an_older_session_can_be_reassigned(hass, maya):
    start, _ = times(25)
    await call(
        hass,
        "reassign_session",
        from_player="Maya",
        game="Game 25",
        start_time=start,
        to_player="Theo",
        to_platform="xbox",
    )
    theo = find_platform_sensor(hass, "Theo", "xbox")
    assert await saved(hass, "theo") == ["Game 25"]
    assert "Game 25" not in await saved(hass)
    assert [s["game"] for s in theo._recent_sessions] == ["Game 25"]
    assert (maya._all_time_session_count, theo._all_time_session_count) == (29, 1)


async def test_reassigning_to_the_same_sensor_changes_nothing(hass, maya):
    start, _ = times(5)
    await call(
        hass,
        "reassign_session",
        from_player="Maya",
        game="Game 5",
        start_time=start,
        to_player="Maya",
        to_platform="steam",
    )
    assert len(await saved(hass)) == 30
    assert maya._all_time_session_count == 30


async def test_an_added_session_goes_in_order(hass, maya):
    start, end = times(3.5)
    await call(
        hass,
        "add_session",
        player="Maya",
        platform="steam",
        game="Celeste",
        start_time=start,
        end_time=end,
    )
    names = [s["game"] for s in maya._recent_sessions]
    assert names[:5] == ["Game 1", "Game 2", "Game 3", "Celeste", "Game 4"]
    # One older than every session the sensor keeps is still saved.
    start, end = times(200)
    await call(
        hass,
        "add_session",
        player="Maya",
        platform="steam",
        game="Tetris",
        start_time=start,
        end_time=end,
    )
    assert "Tetris" not in [s["game"] for s in maya._recent_sessions]
    assert "Tetris" in await saved(hass)


@pytest.mark.parametrize(
    ("action", "data", "key"),
    [
        ("delete_session", {"game": "Game 1", "start_time": "x"}, "session_not_found"),
        ("delete_session", {"game": "No", "start_time": None}, "session_not_found"),
        ("rename_game", {"old_name": "No", "new_name": "B"}, "game_not_found"),
        ("delete_game", {"game": "No"}, "game_not_found"),
    ],
)
async def test_nothing_to_change_is_an_error(hass, maya, action, data, key):
    if data.get("start_time", "") is None:
        data = {**data, "start_time": times(1)[0]}
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, action, player="Maya", **data)
    assert err.value.translation_key == key
    assert len(await saved(hass)) == 30


async def test_an_unknown_player_is_an_error(hass, entry):
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "delete_game", player="Nobody", game="Hades")
    assert err.value.translation_key == "player_not_found"
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "delete_game", player="Maya", platform="xbox", game="Hades")
    assert err.value.translation_key == "platform_not_found"


async def test_times_the_wrong_way_around_are_an_error(hass, entry):
    start, end = times(1)
    with pytest.raises(ServiceValidationError) as err:
        await call(
            hass,
            "add_session",
            player="Maya",
            platform="steam",
            game="Hades",
            start_time=end,
            end_time=start,
        )
    assert err.value.translation_key == "bad_session_times"


async def test_renaming_and_deleting_reach_older_sessions(hass, maya):
    await call(
        hass, "rename_game", player="Maya", old_name="Game 29", new_name="Celeste"
    )
    assert "Celeste" in await saved(hass)
    await call(hass, "delete_game", player="Maya", game="Celeste")
    assert "Celeste" not in await saved(hass)
