"""Shows a Repairs issue while Gaming Status Nintendo's secondary account has
to sign in again.

Its sensors are only unavailable then, which looks the same as the app being
stopped. The app says why on a retained topic, so the issue comes back after
a restart and clears by itself once someone signs in.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SIGN_IN_TOPIC = "gaming_status_nintendo/sign_in"
ISSUE_ID = "nintendo_sign_in"
_REASONS = ("expired", "not_linked")


class NintendoLink:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._unsub: Callable[[], None] | None = None

    async def async_start(self) -> None:
        try:
            from homeassistant.components import mqtt

            if await mqtt.async_wait_for_mqtt_client(self.hass):
                self._unsub = await mqtt.async_subscribe(
                    self.hass, SIGN_IN_TOPIC, self._on_message, qos=1
                )
        except Exception as err:  # MQTT problems must not break setup
            _LOGGER.debug("Gaming Status: no Nintendo sign-in alerts: %s", err)

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            with contextlib.suppress(Exception):
                self._unsub()
            self._unsub = None

    @callback
    def _on_message(self, msg: Any) -> None:
        try:
            data = json.loads(msg.payload)
        except (TypeError, ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or data.get("problem") is not True:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
            return
        reason = data.get("reason")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=(
                f"{ISSUE_ID}_{reason if reason in _REASONS else _REASONS[0]}"
            ),
            learn_more_url=(
                "https://adamjthompson.github.io/Gaming-Status-Nintendo/setup/"
            ),
        )
