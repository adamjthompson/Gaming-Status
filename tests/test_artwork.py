"""Artwork files, where they came from, and lookups that fail."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from custom_components.gaming_status import epic_client, utils
from custom_components.gaming_status.rate_limiter import parse_retry_after
from custom_components.gaming_status.shared_art import OutgoingArt, is_local_art

# Before conftest's stand-in, which finds nothing.
fetch_game_assets = utils.fetch_game_assets
SOURCE = "https://cdn2.steamgriddb.com/grid.png"


@pytest.fixture(autouse=True)
def _fresh():
    def _clear():
        for cache in (
            utils.ASSET_URL_CACHE,
            utils._ASSET_REMOTE_URLS,
            utils._ASSET_NOT_FOUND_CHECKED_AT,
            utils.ART_SOURCES,
            utils._COLOR_FAILURES,
        ):
            cache.clear()

    _clear()
    yield
    _clear()


# --- File names ----------------------------------------------------------------


def test_every_game_has_its_own_file():
    names = ["原神", "崩坏", "원신", "ゼルダ"]
    prefixes = {utils.cache_file_prefix(name) for name in names}
    assert len(prefixes) == len(names)
    assert all(
        is_local_art(f"/local/gaming_status_cache/{p}_grid.png") for p in prefixes
    )


@pytest.mark.parametrize(
    ("name", "prefix"),
    [
        ("Marvel's Guardians of the Galaxy", "marvels_guardians_of_the_galaxy"),
        ("NieR: Automata 原", "nier_automata"),
        ("", ""),
    ],
)
def test_other_files_keep_their_names(name, prefix):
    assert utils.cache_file_prefix(name) == prefix


def test_art_found_on_disk_can_be_shared(tmp_path):
    (tmp_path / "hades_grid.png").write_bytes(b"x")
    found = utils.saved_art_files(tmp_path, "Hades")
    assert is_local_art(found["grid"])


# --- Very large pictures -------------------------------------------------------


def test_a_picture_with_too_many_pixels_isnt_opened(tmp_path):
    path = tmp_path / "hades_hero.png"
    Image.new("RGB", (400, 300), "red").save(path)
    assert utils.extract_vibrant_color(str(path))
    with (
        patch.object(utils, "MAX_IMAGE_PIXELS", 100_000),
        patch.object(Image.Image, "convert", side_effect=AssertionError),
    ):
        other = tmp_path / "other_hero.png"
        path.rename(other)
        utils._COLOR_FAILURES.clear()
        color = utils.extract_vibrant_color(str(other))
        utils.write_hero_thumb(other)
    assert color in (None, "#333333")
    assert not utils.hero_thumb_path(other).exists()
    utils.write_hero_thumb(other)
    assert utils.hero_thumb_path(other).exists()


# --- Where files came from -----------------------------------------------------


async def test_sources_are_still_known_after_a_restart(hass, hass_storage):
    path = "/local/gaming_status_cache/hades_grid.png"
    await utils.async_load_art_sources(hass)
    utils._remember_art_sources(
        hass, {"grid": f"{path}?v=5", "hero": SOURCE}, {"grid": SOURCE, "hero": SOURCE}
    )
    await hass.data["gaming_status_art_sources"].async_save(dict(utils.ART_SOURCES))

    utils.ART_SOURCES.clear()
    del hass.data["gaming_status_art_sources"]
    await utils.async_load_art_sources(hass)
    out = OutgoingArt(hass, AsyncMock())
    art = await out.art_map({"history": [{"cover": f"{path}?v=5"}]})
    assert art == {path: {"source": SOURCE}}

    await utils.async_forget_art_sources(hass)
    assert not utils.ART_SOURCES
    assert "gaming_status.art_sources" not in hass_storage


# --- Errors --------------------------------------------------------------------


class _Response:
    def __init__(self, status, data):
        self.headers = {}
        self.status = status
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return {"data": self._data}


@pytest.fixture
def steamgriddb(hass):
    """SteamGridDB: a status for each kind of request, and what was asked."""
    fake = SimpleNamespace(search=200, grids=200, heroes=200, asked=[])

    def _get(url, **_kwargs):
        kind = url.split("/api/v2/")[1].split("/")[0]
        fake.asked.append(kind)
        status = getattr(fake, kind, 200)
        data = [{"id": 1}] if kind == "search" else [{"url": SOURCE}]
        if kind in ("logos", "icons"):
            data = []
        return _Response(status, data if status == 200 else None)

    with (
        patch.object(
            utils, "async_get_clientsession", return_value=SimpleNamespace(get=_get)
        ),
        patch.object(utils, "STEAMGRIDDB_API_KEY", "key"),
        patch.object(utils, "USE_LOCAL_CACHE", False),
        patch.object(utils, "_get_rate_limiter", return_value=AsyncMock()),
    ):
        yield fake


@pytest.mark.parametrize("part", ["search", "heroes"])
async def test_an_error_is_tried_again_soon(hass, steamgriddb, part):
    setattr(steamgriddb, part, 503)
    art = await fetch_game_assets(hass, "Hades")
    assert art["hero"] is None
    asked = len(steamgriddb.asked)
    assert await fetch_game_assets(hass, "Hades") == art
    assert len(steamgriddb.asked) == asked

    setattr(steamgriddb, part, 200)
    later = time.time() + utils.ASSET_FAILED_RECHECK_SECONDS + 1
    with patch.object(utils.time, "time", return_value=later):
        art = await fetch_game_assets(hass, "Hades")
    assert art["grid"] == art["hero"] == SOURCE


async def test_an_error_later_keeps_what_was_found(hass, steamgriddb):
    steamgriddb.heroes = 503
    await fetch_game_assets(hass, "Hades")
    steamgriddb.search = 503
    later = time.time() + utils.ASSET_FAILED_RECHECK_SECONDS + 1
    with patch.object(utils.time, "time", return_value=later):
        art = await fetch_game_assets(hass, "Hades")
    assert art["grid"] == SOURCE


async def test_nothing_found_is_remembered_for_a_day(hass, steamgriddb):
    steamgriddb.search = 404
    await fetch_game_assets(hass, "Hades")
    later = time.time() + utils.ASSET_NOT_FOUND_RECHECK_SECONDS - 60
    with patch.object(utils.time, "time", return_value=later):
        await fetch_game_assets(hass, "Hades")
    assert steamgriddb.asked == ["search"]


@pytest.mark.parametrize(("errors", "keeps"), [(None, 86400), (["busy"], 3600)])
async def test_epics_errors_arent_no_achievements_for_long(errors, keeps):
    client = epic_client.EpicClient.__new__(epic_client.EpicClient)
    client._definitions_cache = {}
    record = {"productAchievementsRecordBySandbox": None}
    body = {"data": {"Achievement": record}, "errors": errors}
    client._post = AsyncMock(return_value=body)
    with (
        patch.object(epic_client.time, "monotonic") as clock,
        patch.object(epic_client, "EPIC_DEFINITIONS_CACHE_SECONDS", 86400),
    ):
        clock.return_value = 1e6
        await client.async_get_definitions("x")
        clock.return_value += keeps - 1
        await client.async_get_definitions("x")
        assert client._post.await_count == 1
        clock.return_value += 2
        await client.async_get_definitions("x")
        assert client._post.await_count == 2


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("30", 30),
        ("1e30", 86400),
        ("inf", 86400),
        ("nan", 0),
        ("-5", 0),
        ("Fri, 31 Dec 9999 23:59:59 GMT", 86400),
        ("soon", None),
        (None, None),
    ],
)
def test_retry_after_is_never_more_than_a_day(value, seconds):
    assert parse_retry_after(value) == seconds
