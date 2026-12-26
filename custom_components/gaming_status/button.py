"""Button platform for Gaming Status -- one manual "scan library now" button
per player with the full-library-scan feature active (friendlier for
non-technical use than HA's built-in homeassistant.update_entity service).

Deliberately does NOT read hass.data[DOMAIN]["library_coordinators"] at
*setup* time to decide what to create -- confirmed live against HA core's
own config_entries.py that async_forward_entry_setups() runs every
platform's async_setup_entry CONCURRENTLY (asyncio.gather over
create_eager_task), not sequentially in PLATFORMS list order. sensor.py's
async_setup_entry populates that dict while looping over players, with real
await points in between each player -- so this platform's setup could
easily run (and read an empty/partial dict) while sensor.py's is still
mid-loop. Instead, this recomputes the same cheap eligibility check
sensor.py itself uses (does this player have >=1 steam/xbox/playstation
platform configured, with achievement tracking + library scan both on)
directly from config_entry.options, and only looks up the actual
coordinator *lazily inside async_press()* -- by the time a user can press a
button in the UI, every platform has long since finished loading, so the
dict is guaranteed to be complete there.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity

from .const import (
    DEFAULT_ENABLE_ACHIEVEMENT_TRACKING,
    DEFAULT_ENABLE_LIBRARY_SCAN,
    DEFAULT_ENABLED_PLATFORMS,
    DOMAIN,
    OPT_ENABLE_ACHIEVEMENT_TRACKING,
    OPT_ENABLE_LIBRARY_SCAN,
    OPT_ENABLED_PLATFORMS,
    OPT_PLAY_RECAP,
    OPT_PLAYERS,
    OPT_WEEKLY_REPORT,
)
from .device import hub_device_info, player_device_info, safe_owner_slug
from .sensor import _load_opt_json
from .settings import (
    LIBRARY_PLATFORM_SOURCE_KEYS,
    LIBRARY_PLATFORMS,
    async_check_admin,
)


async def async_setup_entry(hass, config_entry, async_add_entities):
    opts = config_entry.options
    entities = []

    if opts.get(
        OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
    ) and opts.get(OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN):
        players = _load_opt_json(opts, OPT_PLAYERS, {})
        enabled_platforms = opts.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS)

        for player_name, player_data in players.items():
            # Per-platform, not the old single flat toggle -- a coordinator
            # (and thus a refresh button worth having) now exists as soon
            # as at least one of this player's platforms has library scan
            # enabled, matching sensor.py's own per-platform gate on
            # library_platform_sources. The button itself still refreshes
            # ALL of a player's enabled platforms together -- the
            # coordinator it presses is the thing that's already
            # pre-filtered per-platform, not this eligibility check.
            has_any_enabled = any(
                player_data.get(
                    f"enable_library_scan_{p}",
                    player_data.get(
                        "enable_library_scan",
                        opts.get(OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN),
                    ),
                )
                for p in LIBRARY_PLATFORMS
                # Epic's "source" is the player's Epic account ID, GOG's their
                # GOG username; Ubisoft's is their Gaming Status Agent sensor.
                if p in enabled_platforms
                and player_data.get(LIBRARY_PLATFORM_SOURCE_KEYS.get(p, p))
            )
            if not has_any_enabled:
                continue
            safe_owner = safe_owner_slug(player_name)
            platforms = [p for p in enabled_platforms if player_data.get(p)]
            device_info = player_device_info(player_name, safe_owner, platforms)
            entities.append(
                LibraryScanRefreshButton(hass, safe_owner, player_name, device_info)
            )

    weekly_report = _load_opt_json(opts, OPT_WEEKLY_REPORT, {})
    if weekly_report.get("enabled"):
        entities.append(WeeklyReportSendButton(hass, config_entry))

    recap = _load_opt_json(opts, OPT_PLAY_RECAP, {})
    entities += [
        RecapSendButton(config_entry, kind)
        for kind in ("monthly", "yearly")
        if recap.get(kind)
    ]

    async_add_entities(entities)


class LibraryScanRefreshButton(ButtonEntity):
    _attr_should_poll = False
    _attr_icon = "mdi:refresh"

    def __init__(self, hass, safe_owner, owner_name, device_info=None):
        self.hass = hass
        self._safe_owner = safe_owner
        self._attr_unique_id = f"gaming_status_{safe_owner}_library_refresh"
        self.entity_id = f"button.gaming_status_{safe_owner}_library_refresh"
        self._attr_name = f"{owner_name} Game Library Refresh"
        self._attr_device_info = device_info

    async def async_press(self) -> None:
        # Looked up lazily (not held as a reference from setup time) --
        # see the module docstring for why. A deliberate manual request
        # always forces a real scan -- unlike the automatic post-reload
        # path in sensor.py (async_schedule_or_refresh), which skips
        # rescanning if the data is still fresh. Debounced (not
        # async_refresh()) so an accidental double-press doesn't fire two
        # scans back to back.
        coordinator = (
            self.hass.data.get(DOMAIN, {})
            .get("library_coordinators", {})
            .get(self._safe_owner)
        )
        if coordinator:
            await coordinator.async_request_refresh()


class WeeklyReportSendButton(ButtonEntity):
    """One global button (not per-player, since the weekly report itself
    covers every included player in one message) -- lets a user preview
    the report's exact current formatting/destinations on demand, instead
    of waiting for its next scheduled day/time. Lives on the shared hub
    device alongside the other integration-wide entities, matching how
    binary_sensor.py's "anyone gaming" entity is scoped."""

    _attr_should_poll = False
    _attr_icon = "mdi:calendar"

    def __init__(self, hass, entry):
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = "gaming_status_send_weekly_report_now"
        self.entity_id = "button.gaming_status_send_weekly_report_now"
        self._attr_name = "Send Weekly Report Now"
        self._attr_device_info = hub_device_info()

    async def async_press(self) -> None:
        # Sends to every weekly report destination, so it's limited to
        # admins along with the report's own switch while the admin
        # restriction is on (pressing it repeatedly would spam them).
        await async_check_admin(self.hass, self._entry, self._context)
        # Looked up lazily, same reasoning as LibraryScanRefreshButton
        # above -- by the time a user can press a button in the UI,
        # __init__.py has long since finished setting up the notifier.
        notifier = self.hass.data.get(DOMAIN, {}).get("notifier")
        if notifier:
            await notifier.async_send_weekly_report_now()


class RecapSendButton(ButtonEntity):
    """Sends the current month or year so far to the recap's destinations."""

    _attr_should_poll = False
    _attr_icon = "mdi:calendar-star"

    def __init__(self, entry, kind):
        self._entry = entry
        self._kind = kind
        self._attr_unique_id = f"gaming_status_send_{kind}_recap_now"
        self.entity_id = f"button.gaming_status_send_{kind}_recap_now"
        self._attr_name = f"Send {kind.capitalize()} Recap Now"
        self._attr_device_info = hub_device_info()

    async def async_press(self) -> None:
        # Admins only while the admin restriction is on, as for the weekly
        # report's button.
        await async_check_admin(self.hass, self._entry, self._context)
        notifier = self.hass.data.get(DOMAIN, {}).get("notifier")
        if notifier:
            await notifier.async_send_recap_now(self._kind)
