"""Settings that no longer exist: what happens to the ones already saved."""

from __future__ import annotations

import json

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gaming_status import async_migrate_entry
from custom_components.gaming_status.config_flow import (
    GamingStatusOptionsFlow as Flow,
)
from custom_components.gaming_status.const import DOMAIN

PLAYERS = {
    "Maya": {
        "playstation": "sensor.maya_now_playing",
        "ps3": "media_player.maya_ps3",
    }
}


def _entry(hass, platforms=("playstation",), **kwargs):
    options = {
        "players": json.dumps(PLAYERS),
        "enabled_platforms": list(platforms),
        **kwargs.pop("options", {}),
    }
    entry = MockConfigEntry(domain=DOMAIN, version=4, options=options, **kwargs)
    entry.add_to_hass(hass)
    return entry


async def test_saved_overrides_and_ps3_option_are_removed(hass):
    entry = _entry(
        hass,
        minor_version=4,
        data={
            "steamgriddb_api_key": "artwork",
            "steam_achievements_api_key_override": "old-key",
            "psn_npsso_override": "old-npsso",
        },
        options={"enable_ps3_tracking": False, "offline_grace_period": 240},
    )
    assert await async_migrate_entry(hass, entry)

    assert entry.minor_version == 5
    assert dict(entry.data) == {"steamgriddb_api_key": "artwork"}
    assert "enable_ps3_tracking" not in entry.options
    assert entry.options["offline_grace_period"] == 240
    # A PS3 that was already picked is still tracked.
    assert json.loads(entry.options["players"]) == PLAYERS


async def _player_fields(hass, entry):
    flow = Flow(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._options = dict(entry.options)
    flow._editing_player = "Maya"
    form = await flow.async_step_edit_player()
    return {str(key) for key in form["data_schema"].schema}


async def test_ps3_field_is_shown_with_playstation(hass):
    assert "ps3" in await _player_fields(hass, _entry(hass, minor_version=5))


async def test_ps3_field_is_hidden_without_playstation(hass):
    entry = _entry(hass, platforms=("steam",), minor_version=5)
    assert "ps3" not in await _player_fields(hass, entry)


async def test_saved_ps3_is_kept_when_the_player_is_saved(hass):
    """Including one picked before the checkbox that hid it was turned off."""
    entry = _entry(hass, minor_version=5)
    flow = Flow(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._options = dict(entry.options)
    flow._editing_player = "Maya"
    form = await flow.async_step_edit_player()
    (ps3,) = [key for key in form["data_schema"].schema if key == "ps3"]
    assert ps3.description["suggested_value"] == "media_player.maya_ps3"
    await flow.async_step_edit_player(dict(PLAYERS["Maya"]))
    assert json.loads(flow._options["players"]) == PLAYERS
