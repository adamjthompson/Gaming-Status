"""Extra screen time: minutes added to one player's limit, for today only.

They come from the player's Screen Time Extra Today number, the
add_screen_time action, or the buttons on a phone's limit notification, and
end at midnight. The normal limit, curfew, and rating rules never change.

daily_limit is the one place that works out today's limit, for both the
notifier and the master sensor.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .device import safe_owner_slug
from .settings import SIGNAL_SETTINGS_UPDATED, parental_rules_live, players

_LOGGER = logging.getLogger(__name__)

_KEY = "extra_screen_time"
MAX_EXTRA_MINUTES = 1440
# What the buttons on a limit notification offer.
BUTTON_MINUTES = (15, 30, 60)
_MOBILE_APP_EVENT = "mobile_app_notification_action"
_BUTTON_PREFIX = "GAMING_STATUS_EXTRA_TIME"


def extra_screen_time_store(hass: HomeAssistant) -> Store:
    return Store(hass, 1, f"{DOMAIN}.extra_screen_time")


def _today() -> str:
    return dt_util.now().date().isoformat()


class ExtraScreenTime:
    """Today's extra minutes for each player."""

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        self.hass = hass
        self._entry = entry
        self._store = extra_screen_time_store(hass)
        self._day = ""
        self._minutes: dict[str, int] = {}
        self._unsubs: list = []

    async def async_start(self) -> None:
        saved = await self._store.async_load()
        if isinstance(saved, dict) and isinstance(saved.get("minutes"), dict):
            self._day = str(saved.get("day") or "")
            self._minutes = {
                str(player): int(minutes)
                for player, minutes in saved["minutes"].items()
                if isinstance(minutes, (int, float))
            }
        self._unsubs = [
            async_track_time_change(
                self.hass, self._on_midnight, hour=0, minute=0, second=0
            ),
            self.hass.bus.async_listen(_MOBILE_APP_EVENT, self._on_button),
        ]

    @callback
    def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def _on_midnight(self, _now: datetime) -> None:
        # Yesterday's minutes already stopped counting; this shows it.
        async_dispatcher_send(self.hass, SIGNAL_SETTINGS_UPDATED)

    def minutes(self, player: str) -> int:
        if self._day != _today():
            return 0
        return self._minutes.get(safe_owner_slug(player), 0)

    async def async_set(self, player: str, minutes: int) -> None:
        if self._day != _today():
            self._day = _today()
            self._minutes = {}
        self._minutes[safe_owner_slug(player)] = max(
            0, min(MAX_EXTRA_MINUTES, int(minutes))
        )
        await self._store.async_save({"day": self._day, "minutes": self._minutes})
        async_dispatcher_send(self.hass, SIGNAL_SETTINGS_UPDATED)

    async def async_add(self, player: str, minutes: int) -> None:
        await self.async_set(player, self.minutes(player) + minutes)

    async def _on_button(self, event: Event) -> None:
        parts = str(event.data.get("action") or "").split(":")
        if len(parts) != 4 or parts[0] != _BUTTON_PREFIX:
            return
        _, day, slug, minutes = parts
        # The limit notification may have gone to the player's own phone, so
        # this always takes an admin, whatever the admin restriction is set
        # to. Home Assistant fires the event as the phone's own user.
        user_id = event.context.user_id
        user = await self.hass.auth.async_get_user(user_id) if user_id else None
        if user is None or not user.is_admin:
            _LOGGER.warning(
                "Gaming Status: extra screen time refused; the button was "
                "selected on a phone whose user isn't an administrator"
            )
            return
        if day != _today():
            return  # an old notification
        if minutes not in {str(choice) for choice in BUTTON_MINUTES}:
            return
        for player in players(self._entry):
            if safe_owner_slug(player) == slug and limit_enabled(self.hass, player):
                await self.async_add(player, int(minutes))
                return


def get_extra(hass: HomeAssistant) -> ExtraScreenTime | None:
    return hass.data.get(DOMAIN, {}).get(_KEY)


async def async_setup_extra(hass: HomeAssistant, entry: Any) -> None:
    extra = ExtraScreenTime(hass, entry)
    await extra.async_start()
    hass.data[DOMAIN][_KEY] = extra
    entry.async_on_unload(extra.async_stop)


def extra_minutes(hass: HomeAssistant, player: str) -> int:
    extra = get_extra(hass)
    return extra.minutes(player) if extra else 0


def limit_enabled(hass: HomeAssistant, player: str) -> bool:
    rule = parental_rules_live(hass, player).get("screen_time") or {}
    return bool(rule.get("enabled"))


def daily_limit(hass: HomeAssistant, player: str, rule: dict) -> int:
    """Today's limit in minutes, with any extra time."""
    weekend = dt_util.now().weekday() >= 5
    limit = (
        rule.get("weekend_minutes", 180)
        if weekend
        else rule.get("weekday_minutes", 120)
    )
    return int(limit) + extra_minutes(hass, player)


def notification_buttons(player: str) -> list[dict[str, str]]:
    """A limit notification's buttons, in the Mobile App's format. They only
    work on the day they were sent."""
    return [
        {
            "action": f"{_BUTTON_PREFIX}:{_today()}:{safe_owner_slug(player)}:{m}",
            "title": f"+{m} min",
        }
        for m in BUTTON_MINUTES
    ]
