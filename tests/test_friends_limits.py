"""What a friend's Server can make this Home Assistant do."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.gaming_status import shared_art, shared_players, utils
from custom_components.gaming_status.const import EVENT_ACHIEVEMENT_UNLOCKED
from custom_components.gaming_status.shared_art import (
    FRIEND_ART_PREFIX,
    SHARED_URL,
    IncomingArt,
)

PNG = b"\x89PNG\r\n\x1a\n"
COVER = "/local/gaming_status_cache/hades_grid.jpg"
REF = "a1"


def _address(number=1):
    return f"https://example.com/{number}.png"


@pytest.fixture
def make_art(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)

    def _make(**fetch):
        return IncomingArt(hass, AsyncMock(**fetch))

    return _make


async def _shown(art, source=_address(), ref=REF):
    """What a friend's sensor gets for its cover."""
    attributes = {"cover": f"{COVER}?v=1"}
    resolved = await art.resolve(ref, attributes, {COVER: {"source": source}})
    return resolved["cover"]


# --- Pictures ------------------------------------------------------------------


async def test_a_picture_is_downloaded_once(make_art):
    art = make_art(return_value=PNG)
    for _ in range(5):
        assert (await _shown(art)).startswith(SHARED_URL)
    assert art._fetch.await_count == 1


@pytest.mark.parametrize(
    ("answer", "wait"),
    [
        ({"side_effect": utils.ImageTooLargeError}, 86400),
        ({"side_effect": TimeoutError}, 900),
        ({"return_value": None}, 900),
        ({"return_value": b"<html>"}, 900),
    ],
    ids=["too large", "no answer", "not found", "not a picture"],
)
async def test_one_that_cant_be_saved_waits(make_art, answer, wait):
    """It still shows, from its own address."""
    art = make_art(**answer)
    with patch.object(shared_art.time, "monotonic") as clock:
        clock.return_value = 1000.0
        for _ in range(20):
            assert await _shown(art) == _address()
        clock.return_value += wait - 1
        # A reload makes a new one, which goes on from there.
        art = make_art(return_value=PNG)
        assert await _shown(art) == _address()
        art._fetch.assert_not_awaited()
        clock.return_value += 2
        assert (await _shown(art)).startswith(SHARED_URL)


async def test_a_reload_doesnt_start_the_days_limit_over(make_art):
    with patch.object(shared_art, "DOWNLOADS_PER_DAY", 3):
        for number in range(6):
            await _shown(make_art(return_value=PNG), _address(number))
        art = make_art(return_value=PNG)
        assert await _shown(art, _address(7)) == _address(7)
        assert (await _shown(art, _address(7), "b2")).startswith(SHARED_URL)


async def test_only_a_few_at_once(make_art):
    running = most = 0

    async def _fetch(_url):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.001)
        running -= 1
        return PNG

    art = make_art(side_effect=_fetch)
    shown = await asyncio.gather(*(_shown(art, _address(n)) for n in range(40)))
    assert most == shared_art.DOWNLOADS_AT_ONCE
    assert all(url.startswith(SHARED_URL) for url in shown)


async def test_a_friends_pictures_take_up_only_so_much(make_art):
    art = make_art(side_effect=[PNG + b"1", PNG + b"2", PNG + b"3"])
    with patch.object(shared_art, "MAX_FRIEND_BYTES", 18):
        first = await _shown(art, _address(1))
        await _shown(art, _address(2))
        assert await _shown(art, _address(3)) == _address(3)
        await art.received(f"{FRIEND_ART_PREFIX}{REF}/{'0' * 64}", PNG)
        assert (await _shown(art, _address(1))) == first
        await art.remove_files({first.removeprefix(SHARED_URL)})
        assert (await _shown(art, _address(3))).startswith(SHARED_URL)


async def test_a_removed_picture_is_downloaded_again(make_art):
    art = make_art(return_value=PNG)
    name = (await _shown(art)).removeprefix(SHARED_URL)
    await art.remove_files({name})
    assert not (art.folder / name).exists()
    await _shown(art)
    assert (art.folder / name).exists()


class _Response:
    status = 200
    content_length = None

    def __init__(self, chunks):
        self.read = 0
        self._chunks = chunks
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def iter_chunked(self, _size):
        for _ in range(self._chunks):
            self.read += 1
            yield b"x" * 65536


async def test_a_download_stops_at_the_limit(hass):
    response = _Response(chunks=300)
    session = SimpleNamespace(get=lambda *_a, **_k: response)
    with patch.object(utils, "public_fetch_session", return_value=session):
        with pytest.raises(utils.ImageTooLargeError):
            await utils._fetch_public_image(hass, None, _address(), 15, 2 * 1024 * 1024)
        assert response.read == 33
        # Everything else still gets up to 25 MB, and None past that.
        response = _Response(chunks=300)
        data = await utils._fetch_public_image(hass, None, _address(), 15)
        assert len(data) == 300 * 65536
        response = _Response(chunks=500)
        assert await utils._fetch_public_image(hass, None, _address(), 15) is None


# --- The clean-up --------------------------------------------------------------


@pytest.fixture
def players(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    return shared_players.SharedPlayers(hass, SimpleNamespace(entry_id="1"))


async def test_a_busy_friend_cant_hold_off_the_clean_up(players):
    players._in_art = SimpleNamespace(sweep=AsyncMock())
    players._resolving = {(REF, "Sam", "sensor.master"): None}
    for _ in range(6):
        await players._sweep_art()
    assert players._in_art.sweep.await_count == 2
    players._resolving = {}
    await players._sweep_art()
    assert players._in_art.sweep.await_count == 3


# --- Unlocks -------------------------------------------------------------------


@pytest.fixture
def unlock(hass, players):
    """Takes in a list of unlocks, and returns how many were announced."""
    events = async_capture_events(hass, EVENT_ACHIEVEMENT_UNLOCKED)
    entity = SimpleNamespace(entity_id="sensor.friend_sam")

    async def _unlock(entries, player="Sam"):
        events.clear()
        key = (REF, player, "sensor.master")
        attributes = {"recent_achievements": entries}
        players._check_unlocks(key, entity, {"label": "Sam's house"}, attributes)
        await hass.async_block_till_done()
        return len(events)

    return _unlock


def _entries(count, start=0):
    now = dt_util.utcnow().isoformat()
    return [
        {"game": "Hades", "name": f"Unlock {start + n}", "unlocked_at": now}
        for n in range(count)
    ]


async def test_a_normal_update_announces_its_unlocks(unlock):
    assert await unlock([]) == 0
    assert await unlock(_entries(30)) == 30
    assert await unlock(_entries(30)) == 0


async def test_too_many_unlocks_are_left_out(unlock, freezer):
    await unlock([])
    await unlock([], "Alex")
    assert await unlock(_entries(500)) == 100
    assert await unlock(_entries(50, start=500)) == 0
    assert await unlock(_entries(5), "Alex") == 5
    freezer.tick(3601)
    assert await unlock(_entries(50, start=600)) == 50


async def test_unlocks_that_arent_text_dont_stop_the_others(unlock):
    await unlock([])
    [good] = _entries(1)
    bad = [{**good, "name": ["x"]}, {**good, "game": {}}, {**good, "name": 5}, "x"]
    assert await unlock([*bad, good]) == 1
