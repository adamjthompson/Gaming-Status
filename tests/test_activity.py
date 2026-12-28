"""The Gaming Activity entity: a player's latest event."""

from __future__ import annotations

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations

from custom_components.gaming_status.const import DOMAIN, EVENT_SCREEN_TIME_EXCEEDED

ENTITY = "event.gaming_status_maya_session"


async def test_every_event_type_has_a_name(hass, entry):
    """Without one, dashboards show the raw value, such as screen_time_exceeded."""
    key = er.async_get(hass).async_get(ENTITY).translation_key
    names = await async_get_translations(hass, "en", "entity", {DOMAIN})
    start = f"component.{DOMAIN}.entity.event.{key}.state_attributes.event_type.state."
    named = {k.removeprefix(start): v for k, v in names.items() if k.startswith(start)}
    assert set(named) == set(hass.states.get(ENTITY).attributes["event_types"])
    assert named["screen_time_exceeded"] == "Screen time exceeded"


async def test_automations_still_get_the_raw_value(hass, entry):
    hass.bus.async_fire(EVENT_SCREEN_TIME_EXCEEDED, {"player": "Maya", "game": "Hades"})
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.attributes["event_type"] == "screen_time_exceeded"
    assert state.attributes["game"] == "Hades"
    assert state.attributes["friendly_name"] == "Maya Gaming Activity"
