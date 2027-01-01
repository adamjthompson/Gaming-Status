"""How much a library scan asks of Steam, Xbox, and SteamGridDB."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.gaming_status import library_scan, utils
from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.library_scan import LibraryScanCoordinator

NO_ART = {"grid": None, "hero": None, "logo": None, "icon": None}


@pytest.fixture
def coordinator(hass, entry):
    def _make(player="Maya", **kwargs):
        made = LibraryScanCoordinator(hass, player, {}, 12, **kwargs)
        hass.data[DOMAIN].setdefault("library_coordinators", {})[player] = made
        return made

    with patch.object(library_scan, "_target_sensor", return_value=None):
        yield _make


# --- Steam ---------------------------------------------------------------------


@pytest.fixture
def steam(coordinator):
    """Scans a Steam library, and returns the games that were asked for."""
    owned = {
        appid: {"appid": appid, "name": f"Game {appid}", "playtime_forever": 60}
        for appid in range(1, 141)
    }
    scans = SimpleNamespace(owned=owned, total=10)

    async def _scan(player, owner):
        lookup = AsyncMock(
            side_effect=lambda *_a, skip_earned=False: {
                "earned": None if skip_earned else 5,
                "total": scans.total,
                "last_achievement_at": None,
            }
        )
        with (
            patch.object(
                utils, "resolve_steam_credentials", return_value=("key", "1", owner)
            ),
            patch.object(
                utils,
                "fetch_steam_owned_games",
                AsyncMock(return_value=(list(owned.values()), None)),
            ),
            patch.object(utils, "fetch_steam_achievements", lookup),
            patch.object(player, "_async_art_for", AsyncMock(return_value=NO_ART)),
        ):
            result = await player._scan_steam("sensor.steam_maya")
        player.data = {"platforms": {"steam": result}}
        scans.games = {g["id"]: g for g in result["games"]}
        return {call.args[3] for call in lookup.call_args_list}

    scans.scan = _scan
    return scans


async def test_another_accounts_totals_are_looked_up_now_and_then(steam, coordinator):
    player = coordinator(multi_steam_account_household=True)
    assert await steam.scan(player, owner=False) == set(steam.owned)
    steam.total = 12
    asked = [await steam.scan(player, owner=False) for _ in range(14)]
    assert {len(games) for games in asked} == {10}
    assert set().union(*asked) == set(steam.owned)
    assert all(
        game["achievements_total"] == 12 and game["achievements_earned"] is None
        for game in steam.games.values()
    )


async def test_new_and_played_games_are_looked_up_at_once(steam, coordinator):
    player = coordinator(multi_steam_account_household=True)
    await steam.scan(player, owner=False)
    steam.owned[100]["playtime_forever"] += 60
    steam.owned[999] = {"appid": 999, "name": "New", "playtime_forever": 0}
    asked = await steam.scan(player, owner=False)
    assert {100, 999} <= asked
    assert len(asked) <= 13


async def test_another_accounts_count_never_stays(steam, coordinator):
    """One from before a second Steam account was added."""
    player = coordinator(multi_steam_account_household=True)
    await steam.scan(player, owner=True)
    assert steam.games["1"]["achievements_earned"] == 5
    await steam.scan(player, owner=False)
    assert {g["achievements_earned"] for g in steam.games.values()} == {None}


async def test_half_the_budget_goes_to_games_that_were_played(steam, coordinator):
    player = coordinator(steam_scan_budget=20)
    first = await steam.scan(player, owner=True)
    assert first == set(range(1, 140)) & first
    assert len(first) == 20
    for number, appid in enumerate(range(101, 121)):
        steam.owned[appid]["playtime_forever"] += 60
        steam.owned[appid]["rtime_last_played"] = number
    asked = await steam.scan(player, owner=True)
    # The latest ten, and the rotation goes on with the rest.
    assert set(range(111, 121)) <= asked
    assert len(asked) == 20
    asked = [await steam.scan(player, owner=True) for _ in range(7)]
    assert {len(games) for games in asked} == {20}


async def test_a_total_alone_takes_one_request(hass):
    utils.STEAM_SCHEMA_CACHE.clear()
    utils.STEAM_SCHEMA_TOTALS.clear()
    schema = {
        "total_achievements": 3,
        "display_names": {"a": "A", "b": "B"},
        "icons": {},
        "descriptions": {"a": "Only one"},
    }
    client = SimpleNamespace(
        async_get_schema_for_game=AsyncMock(return_value=schema),
        async_get_game_achievement_descriptions=AsyncMock(return_value={"b": "x"}),
        async_get_player_achievements=AsyncMock(return_value=[]),
    )
    with patch.object(utils, "_get_steam_client", return_value=client):
        found = await utils.fetch_steam_achievements(
            hass, "1", "key", 7, skip_earned=True
        )
        assert (found["total"], found["earned"]) == (3, None)
        client.async_get_game_achievement_descriptions.assert_not_awaited()
        # What the owner's own lookup needs is still fetched in full.
        await utils.fetch_steam_achievements(hass, "1", "key", 7)
        client.async_get_game_achievement_descriptions.assert_awaited_once()
    utils.STEAM_SCHEMA_CACHE.clear()
    utils.STEAM_SCHEMA_TOTALS.clear()


# --- Xbox ----------------------------------------------------------------------


async def test_a_wrong_xbox_total_is_looked_up_once(coordinator):
    player = coordinator()
    achievement = SimpleNamespace(
        current_achievements=20,
        total_achievements=0,
        current_gamerscore=0,
        total_gamerscore=0,
    )
    played = SimpleNamespace(last_time_played=datetime(2026, 6, 1, tzinfo=UTC))
    title = SimpleNamespace(
        name="Hades", title_id="7", achievement=achievement, title_history=played
    )
    lookup = AsyncMock(return_value={"earned": 20, "total": 50})

    async def _scan():
        with (
            patch.object(
                utils,
                "resolve_xbox_entry_and_session",
                AsyncMock(return_value=(object(), object(), "1")),
            ),
            patch.object(
                utils,
                "fetch_xbox_title_history",
                AsyncMock(return_value=([title], None)),
            ),
            patch.object(utils, "fetch_xbox_title_achievement_counts", lookup),
            patch.object(player, "_async_art_for", AsyncMock(return_value=NO_ART)),
        ):
            result = await player._scan_xbox("sensor.xbox")
        player.data = {"platforms": {"xbox": result}}
        [game] = result["games"]
        return game["achievements_earned"], game["achievements_total"]

    for _ in range(4):
        assert await _scan() == (20, 50)
    assert lookup.await_count == 1
    # An unlock, with or without a new time, is looked up.
    achievement.current_achievements = 21
    lookup.return_value = {"earned": 21, "total": 50}
    assert await _scan() == (21, 50)
    assert lookup.await_count == 2
    played.last_time_played = datetime(2026, 6, 2, tzinfo=UTC)
    await _scan()
    assert lookup.await_count > 2


# --- Artwork -------------------------------------------------------------------


async def test_players_share_artwork_lookups(coordinator):
    maya, theo = coordinator("Maya"), coordinator("Theo")
    found = {**NO_ART, "grid": "https://example.com/grid.png"}
    lookup = AsyncMock(side_effect=lambda *_a: (dict(found), False))
    with patch.object(utils, "fetch_game_grid_urls_remote", lookup):
        assert await maya._async_art_for("Hades") == found
        assert not theo._art_needs_lookup("Hades")
        art = await theo._async_art_for("Hades")
        assert art == found
        # Each has its own copy.
        art["grid"] = None
        assert await maya._async_art_for("Hades") == found
        assert lookup.await_count == 1
        await theo._async_art_for("Celeste")
        assert lookup.await_count == 2


async def test_an_old_nothing_found_isnt_shared(coordinator):
    maya, theo = coordinator("Maya"), coordinator("Theo")
    maya._art_cache["hades"] = {"art": dict(NO_ART), "overridden": [], "checked_at": 1}
    assert theo._art_needs_lookup("Hades")
    assert "hades" not in theo._art_cache
