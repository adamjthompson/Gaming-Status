"""Looking up a game's age rating, and what's remembered about it."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.gaming_status import utils, xbox_client
from custom_components.gaming_status.psn_client import NetworkError, PsnClient
from custom_components.gaming_status.steam_client import SteamClient

GAME = "Hades"
MASTER = "sensor.gaming_status_maya_master"
STEAM = {"appid": 1145360}
MATURE = {"ratings": {"esrb": {"rating": "m"}}, "required_age": 17}
NO_RATING = {"ratings": {}, "required_age": 0}


@pytest.fixture(autouse=True)
def _ratings_on():
    """Nothing remembered from the last test."""
    utils.RATING_CACHE.clear()
    with patch.object(utils, "ENABLE_NATIVE_RATINGS", True):
        yield
    utils.RATING_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_waiting():
    """Nothing really sleeps, since the clock may be frozen."""
    real_sleep = asyncio.sleep
    with patch.object(asyncio, "sleep", lambda _seconds: real_sleep(0)):
        yield


@pytest.fixture
def steam():
    """What Steam says about a game: set return_value, or side_effect."""
    client = SimpleNamespace(async_get_appdetails=AsyncMock(return_value=MATURE))
    with patch.object(utils, "_get_steam_client", return_value=client):
        yield client.async_get_appdetails


# --- What's remembered ---------------------------------------------------------


async def test_a_platform_that_cant_look_doesnt_hide_the_rating(hass, steam):
    """Discord and the Agent have nowhere to look, and often ask first."""
    rating = await utils.fetch_game_rating(hass, GAME)
    assert rating["unrated"]
    assert utils.rating_is_unknown(rating)
    rating = await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
    assert rating["age_floor"] == 17
    # And now they know it too.
    assert (await utils.fetch_game_rating(hass, GAME))["age_floor"] == 17
    assert steam.await_count == 1


async def test_a_failed_lookup_isnt_remembered(hass, steam):
    steam.return_value = None
    rating = await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
    assert rating["unrated"]
    assert utils.rating_is_unknown(rating)
    steam.return_value = MATURE
    rating = await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
    assert rating["age_floor"] == 17


@pytest.mark.parametrize("answer", [{}, NO_RATING], ids=["no page", "no rating"])
async def test_no_rating_is_remembered_for_a_day(hass, steam, freezer, answer):
    steam.return_value = answer
    for _ in range(3):
        rating = await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
        assert rating["unrated"]
        assert not utils.rating_is_unknown(rating)
    assert steam.await_count == 1
    freezer.tick(utils.RATING_RECHECK_SECONDS + 1)
    steam.return_value = MATURE
    rating = await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
    assert rating["age_floor"] == 17


async def test_no_rating_on_one_platform_doesnt_hide_anothers(hass, steam):
    steam.return_value = {}
    await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
    rating = await utils.fetch_game_rating(hass, GAME, "xbox", {"min_age": 17})
    assert rating["age_floor"] == 17


async def test_an_override_comes_first(hass, steam):
    key = utils._normalize_game_name(GAME)
    with patch.dict(utils.RATING_OVERRIDES, {key: 13}):
        rating = await utils.fetch_game_rating(hass, GAME, "steam", STEAM)
    assert rating["source"] == "override"
    assert not utils.rating_is_unknown(rating)
    steam.assert_not_awaited()


# --- What the platforms answer -------------------------------------------------


class _Response:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self, **_kwargs):
        return self._body


_LIMITER = SimpleNamespace(async_acquire=AsyncMock())


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"1145360": {"success": False}}, {}),
        (200, {"1145360": {"success": True, "data": {}}}, "rating"),
        (200, None, None),
        (200, {}, None),
        (429, None, None),
        (503, None, None),
    ],
)
async def test_steam_tells_not_found_from_failed(status, body, expected):
    session = SimpleNamespace(get=lambda *_a, **_k: _Response(status, body))
    answer = await SteamClient(session, "", _LIMITER).async_get_appdetails(1145360)
    if expected == "rating":
        assert set(answer) == {"ratings", "content_descriptors", "required_age"}
    else:
        assert answer == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((404, None), {}),
        ((200, []), {}),
        ((200, [{"minimumAge": 17}]), {"contentRating": {}, "minimumAge": 17}),
        ((200, {"error": "no"}), None),
        ((503, None), None),
        (NetworkError("no"), None),
    ],
    ids=str,
)
async def test_playstation_tells_not_found_from_failed(answer, expected):
    client = PsnClient(None, "npsso", _LIMITER)
    request = AsyncMock(side_effect=[answer])
    with patch.object(client, "_authenticated_request", request):
        assert await client.async_get_title_concepts("CUSA00001_00") == expected


def _catalog(**answer):
    get = AsyncMock(**answer)
    return SimpleNamespace(catalog=SimpleNamespace(get_product_from_alternate_id=get))


async def test_xbox_tells_not_found_from_failed():
    get = xbox_client.async_get_catalog_content_ratings
    missing = SimpleNamespace(products=[])
    assert await get(_catalog(return_value=missing), "1") == []
    assert await get(_catalog(side_effect=TimeoutError), "1") is None


@pytest.fixture
def xbox():
    """The Xbox catalog's ratings: set return_value."""
    ratings = AsyncMock(return_value=[])
    with (
        patch.object(xbox_client, "get_xbox_client"),
        patch.object(
            xbox_client, "async_get_current_title_id", AsyncMock(return_value="1")
        ),
        patch.object(xbox_client, "async_get_catalog_content_ratings", ratings),
    ):
        yield ratings


XBOX = {"xbox_config_entry": object(), "oauth_session": object(), "xuid": "1"}


def _esrb(rating_id):
    return [{"rating_system": "ESRB", "rating_id": rating_id, "descriptors": []}]


async def test_xbox_gets_the_age_from_the_label(hass, xbox):
    """The now-playing sensor's own age is missing at times."""
    xbox.return_value = _esrb("ESRB:M")
    rating = await utils.fetch_game_rating(hass, GAME, "xbox", XBOX)
    assert (rating["esrb"], rating["age_floor"]) == ("Mature", 17)


async def test_xboxs_own_age_comes_first(hass, xbox):
    xbox.return_value = _esrb("ESRB:M")
    context = {**XBOX, "min_age": 18}
    rating = await utils.fetch_game_rating(hass, GAME, "xbox", context)
    assert rating["age_floor"] == 18


@pytest.mark.parametrize(
    ("ratings", "context", "unknown"),
    [
        ([], {"min_age": None}, False),
        ([], {}, True),
        (None, {"min_age": None}, True),
    ],
    ids=["none", "sensor not there yet", "failed"],
)
async def test_xbox_without_a_rating(hass, xbox, ratings, context, unknown):
    xbox.return_value = ratings
    rating = await utils.fetch_game_rating(hass, GAME, "xbox", {**XBOX, **context})
    assert rating["unrated"]
    assert utils.rating_is_unknown(rating) is unknown


# --- While someone's playing ---------------------------------------------------


@pytest.fixture
def options(options, hass_storage):
    rule = {"enabled": True, "max_age_floor": 13}
    return {
        **options,
        "enable_native_ratings": True,
        "enable_parental": True,
        "parental_controls": json.dumps({"Maya": {"ratings": rule}}),
    }


@pytest.fixture
def play(hass, freezer, entry):
    """Lets time pass, after starting a game if there is one."""

    async def _play(minutes, game=None):
        if game:
            attrs = {"game": game, "game_id": "1145360"}
            hass.states.async_set("sensor.steam_maya", "online", attrs)
            await hass.async_block_till_done()
        for _ in range(int(minutes * 2)):
            freezer.tick(30)
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()

    return _play


def _exceeded(hass):
    return hass.states.get(MASTER).attributes.get("rating_exceeded")


async def test_the_limit_applies_after_a_failed_lookup(hass, steam, play):
    steam.return_value = None
    await play(2, GAME)
    assert steam.await_count == 1
    assert not _exceeded(hass)
    steam.return_value = MATURE
    await play(5)
    assert steam.await_count == 2
    assert _exceeded(hass)
    await play(20)
    assert steam.await_count == 2


async def test_a_real_answer_isnt_asked_for_again(hass, steam, play):
    steam.return_value = NO_RATING
    await play(20, GAME)
    assert steam.await_count == 1
    assert not _exceeded(hass)


async def test_a_reload_with_steam_down_keeps_the_limit(hass, steam, play, entry):
    await play(2, GAME)
    assert _exceeded(hass)
    utils.RATING_CACHE.clear()
    steam.return_value = None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await play(7)
    assert steam.await_count > 1
    assert _exceeded(hass)
