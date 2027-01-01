"""A Home Assistant with Gaming Status set up for two made-up players."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)

from custom_components.gaming_status.const import DOMAIN

STARTED = dt_util.utcnow().replace(microsecond=0)
PLAYERS = {
    "Maya": {"steam": "sensor.steam_maya", "show_on_public_page": True},
    "Theo": {"steam": "sensor.steam_theo", "xbox": "sensor.theo_xbox"},
}


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components."""


@pytest.fixture(autouse=True)
def _no_internet():
    """Artwork lookups find nothing, without asking anyone."""

    async def _none(*_args, **_kwargs):
        return {}

    with patch("custom_components.gaming_status.utils.fetch_game_assets", _none):
        yield


@pytest.fixture
def options():
    return {
        "players": json.dumps(PLAYERS),
        "enabled_platforms": ["steam", "xbox"],
        "enable_library_scan": False,
        "enable_notifications": False,
        "enable_achievement_tracking": False,
        "public_page_enabled": True,
        "public_page_require_key": False,
    }


@pytest.fixture
async def entry(hass, options, tmp_path):
    hass.config.config_dir = str(tmp_path)
    # The parts of Home Assistant's own interface aren't needed here.
    mock_integration(hass, MockModule("frontend"))
    for player in PLAYERS.values():
        for key, entity_id in player.items():
            if key != "show_on_public_page":
                hass.states.async_set(entity_id, "offline")
    entry = MockConfigEntry(
        domain=DOMAIN, version=4, minor_version=6, data={}, options=options
    )
    entry.add_to_hass(hass)
    real_sleep = asyncio.sleep
    # The sensors give Home Assistant 5 seconds to start before they settle.
    with patch.object(asyncio, "sleep", lambda _seconds: real_sleep(0)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    yield entry
    # A test that saves settings reloads the entry. Let that finish first,
    # because an entry can't be unloaded while it's being set up.
    with patch.object(asyncio, "sleep", lambda _seconds: real_sleep(0)):
        await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def times(days_ago: float, minutes: int = 60) -> tuple[str, str]:
    """A session's start and end, as the sensors write them. Counted from when
    the tests started, so asking twice for one session gives the same time."""
    start = dt_util.as_local(STARTED) - timedelta(days=days_ago)
    return start.isoformat(), (start + timedelta(minutes=minutes)).isoformat()
