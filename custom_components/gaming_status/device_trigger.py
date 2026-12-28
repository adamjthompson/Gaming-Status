"""Device triggers for the session events notifier.py fires, so "Player
started / stopped playing" shows up in the automation editor's device
trigger list instead of needing a hand-written event trigger."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import (
    DOMAIN,
    EVENT_ACHIEVEMENT_UNLOCKED,
    EVENT_CURFEW_EXCEEDED,
    EVENT_PLAYING_TOGETHER,
    EVENT_RATING_EXCEEDED,
    EVENT_SCREEN_TIME_EXCEEDED,
    EVENT_SCREEN_TIME_WARNING,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    EVENT_SESSION_SWITCHED,
)
from .device import HUB_DEVICE_ID

TRIGGER_TYPES = {
    "session_started": EVENT_SESSION_STARTED,
    "session_switched": EVENT_SESSION_SWITCHED,
    "session_ended": EVENT_SESSION_ENDED,
    "screen_time_warning": EVENT_SCREEN_TIME_WARNING,
    "screen_time_exceeded": EVENT_SCREEN_TIME_EXCEEDED,
    "curfew_exceeded": EVENT_CURFEW_EXCEEDED,
    "rating_exceeded": EVENT_RATING_EXCEEDED,
    "achievement_unlocked": EVENT_ACHIEVEMENT_UNLOCKED,
}

# The hub device's own.
HUB_TRIGGER_TYPES = {"playing_together": EVENT_PLAYING_TOGETHER}
_ALL_TRIGGER_TYPES = {**TRIGGER_TYPES, **HUB_TRIGGER_TYPES}

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {vol.Required(CONF_TYPE): vol.In(_ALL_TRIGGER_TYPES)}
)


async def async_get_triggers(
    hass: HomeAssistant, device_id: str
) -> list[dict[str, str]]:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return []
    is_hub = (DOMAIN, HUB_DEVICE_ID) in device.identifiers
    return [
        {
            CONF_PLATFORM: "device",
            CONF_DOMAIN: DOMAIN,
            CONF_DEVICE_ID: device_id,
            CONF_TYPE: trigger_type,
        }
        for trigger_type in (HUB_TRIGGER_TYPES if is_hub else TRIGGER_TYPES)
    ]


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    event_config = event_trigger.TRIGGER_SCHEMA(
        {
            event_trigger.CONF_PLATFORM: "event",
            event_trigger.CONF_EVENT_TYPE: _ALL_TRIGGER_TYPES[config[CONF_TYPE]],
            event_trigger.CONF_EVENT_DATA: {CONF_DEVICE_ID: config[CONF_DEVICE_ID]},
        }
    )
    return await event_trigger.async_attach_trigger(
        hass, event_config, action, trigger_info, platform_type="device"
    )
