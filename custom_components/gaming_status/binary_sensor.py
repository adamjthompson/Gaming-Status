"""Binary sensor platform for Gaming Status."""

import json
import logging

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import callback

from .const import DOMAIN, OPT_PLAYERS
from .device import hub_device_info, safe_owner_slug
from .shared_players import ADD_ENTITIES_KEY, all_masters, async_track_masters

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up the binary sensor platform."""
    # Friends' players' binary sensors, shared through Gaming Status Server
    # (shared_players.py).
    hass.data.setdefault(DOMAIN, {}).setdefault(ADD_ENTITIES_KEY, {})[
        "binary_sensor"
    ] = async_add_entities

    raw_players = config_entry.options.get(OPT_PLAYERS, "{}")
    try:
        players = json.loads(raw_players) if raw_players else {}
    except (ValueError, TypeError):
        players = {}

    master_sensor_ids = []

    for name in players.keys():
        safe_owner = safe_owner_slug(name)
        master_sensor_ids.append(f"sensor.gaming_status_{safe_owner}_master")

    if master_sensor_ids:
        async_add_entities([GlobalGamingSensor(hass, master_sensor_ids)])


class GlobalGamingSensor(BinarySensorEntity):
    _attr_should_poll = False

    def __init__(self, hass, master_sensor_ids):
        self.hass = hass
        self._master_sensor_ids = master_sensor_ids

        # Explicitly force the Entity ID and Unique ID to your new standard
        self.entity_id = "binary_sensor.gaming_status_anyone_gaming"
        self._attr_unique_id = "gaming_status_anyone_gaming"
        self._attr_name = "Anyone Gaming"

        self._attr_is_on = False
        self._attr_icon = "mdi:controller-off"
        self._attr_device_info = hub_device_info()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()

        # Friends' players (shared through Gaming Status Server) count too,
        # and come and go without a reload.
        self.async_on_remove(
            async_track_masters(
                self.hass, self._master_sensor_ids, self._async_gamers_changed
            )
        )
        self._update_state()

    @callback
    def _async_gamers_changed(self, event):
        self._update_state()

    def _update_state(self):
        is_anyone_gaming = False
        offline_states = [
            "Offline",
            "offline",
            "unavailable",
            "unknown",
            "None",
            "none",
        ]

        for sensor_id in all_masters(self.hass, self._master_sensor_ids):
            state = self.hass.states.get(sensor_id)
            if state and state.state not in offline_states:
                is_anyone_gaming = True
                break

        new_icon = "mdi:controller" if is_anyone_gaming else "mdi:controller-off"

        # OPTIMIZATION: State Equality Bypass
        if self._attr_is_on == is_anyone_gaming and self._attr_icon == new_icon:
            return

        self._attr_is_on = is_anyone_gaming
        self._attr_icon = new_icon
        self.async_write_ha_state()
