"""Target-based triggers (sessions, parental-control alerts and
achievements) for Home Assistant's newer automation trigger picker, which lists
integration trigger platforms rather than classic device triggers
(device_trigger.py still covers the older Device trigger flow).

Each fires off one of the bus events notifier.py/sensor.py put on the bus
(session events already skip launcher hand-offs and cross-platform
restarts, exactly like notifications do). A target matches an event when it references the
player's device, or any entity on it (master, Steam, Xbox, ...).

Version support: the Trigger base class these build on arrived in HA
2025.12. HA preloads this module whenever the integration loads, on every
version, so on anything older the imports below fail quietly and no
triggers are registered -- the bus events and device_trigger.py's device
triggers still work there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .const import (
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

if TYPE_CHECKING:
    # Annotation only (HA 2026.10+); never imported at runtime.
    from homeassistant.helpers.trigger import TriggerNotTriggeredReporter

try:
    from homeassistant.helpers.target import async_extract_referenced_entity_ids
    from homeassistant.helpers.trigger import (
        ENTITY_STATE_TRIGGER_SCHEMA,
        Trigger,
        TriggerActionRunner,
        TriggerConfig,
    )

    try:
        from homeassistant.helpers.target import TargetSelection
    except ImportError:  # HA 2025.12 -- renamed in 2026.2
        from homeassistant.helpers.target import (  # type: ignore[attr-defined,no-redef]
            TargetSelectorData as TargetSelection,
        )
except ImportError:  # HA older than 2025.12
    Trigger = None  # type: ignore[assignment,misc]

TRIGGERS: dict[str, Any] = {}

if Trigger is not None:

    class _PlayerEventTrigger(Trigger):
        _event_type: str

        @classmethod
        async def async_validate_config(
            cls,
            hass: HomeAssistant,  # noqa: ARG003 -- required by the Trigger interface
            config: ConfigType,
        ) -> ConfigType:
            return cast(ConfigType, ENTITY_STATE_TRIGGER_SCHEMA(config))

        def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
            super().__init__(hass, config)
            self._target = TargetSelection(config.target or {})

        def _targeted_device_ids(self) -> set[str]:
            """Resolved on every event rather than once at attach, so a player
            device later moved into a targeted area/label is picked up."""
            selected = async_extract_referenced_entity_ids(self._hass, self._target)
            registry = er.async_get(self._hass)
            device_ids = set(selected.referenced_devices)
            for entity_id in selected.referenced | selected.indirectly_referenced:
                entry = registry.async_get(entity_id)
                if entry and entry.device_id:
                    device_ids.add(entry.device_id)
            return device_ids

        def _matches(self, event: Event[dict[str, Any]]) -> bool:
            device_id = event.data.get(ATTR_DEVICE_ID)
            return bool(device_id) and device_id in self._targeted_device_ids()

        def _describe(self, event: Event[dict[str, Any]]) -> str:
            kind = self._event_type.removeprefix("gaming_status_").replace("_", " ")
            return f"{event.data.get('player')}: {kind}"

        async def async_attach_runner(
            self,
            run_action: TriggerActionRunner,
            did_not_trigger: TriggerNotTriggeredReporter | None = None,  # noqa: ARG002
        ) -> CALLBACK_TYPE:
            @callback
            def _handle(event: Event[dict[str, Any]]) -> None:
                if not self._matches(event):
                    return
                run_action(
                    {**event.data, ATTR_ENTITY_ID: event.data.get("entity_id")},
                    self._describe(event),
                    event.context,
                )

            return self._hass.bus.async_listen(self._event_type, _handle)

    class SessionStartedTrigger(_PlayerEventTrigger):
        _event_type = EVENT_SESSION_STARTED

    class SessionSwitchedTrigger(_PlayerEventTrigger):
        _event_type = EVENT_SESSION_SWITCHED

    class SessionEndedTrigger(_PlayerEventTrigger):
        _event_type = EVENT_SESSION_ENDED

    class ScreenTimeWarningTrigger(_PlayerEventTrigger):
        _event_type = EVENT_SCREEN_TIME_WARNING

    class ScreenTimeExceededTrigger(_PlayerEventTrigger):
        _event_type = EVENT_SCREEN_TIME_EXCEEDED

    class CurfewExceededTrigger(_PlayerEventTrigger):
        _event_type = EVENT_CURFEW_EXCEEDED

    class RatingExceededTrigger(_PlayerEventTrigger):
        _event_type = EVENT_RATING_EXCEEDED

    class AchievementUnlockedTrigger(_PlayerEventTrigger):
        _event_type = EVENT_ACHIEVEMENT_UNLOCKED

    class PlayingTogetherTrigger(_PlayerEventTrigger):
        """Matches the hub device, or any player in the group."""

        _event_type = EVENT_PLAYING_TOGETHER

        def _matches(self, event: Event[dict[str, Any]]) -> bool:
            registry = er.async_get(self._hass)
            devices = {event.data.get(ATTR_DEVICE_ID)}
            for entity_id in event.data.get("entity_ids") or []:
                entry = registry.async_get(entity_id)
                devices.add(entry.device_id if entry else None)
            return bool((devices - {None}) & self._targeted_device_ids())

        def _describe(self, event: Event[dict[str, Any]]) -> str:
            return str(event.data.get("message"))

    TRIGGERS = {
        "session_started": SessionStartedTrigger,
        "session_switched": SessionSwitchedTrigger,
        "session_ended": SessionEndedTrigger,
        "screen_time_warning": ScreenTimeWarningTrigger,
        "screen_time_exceeded": ScreenTimeExceededTrigger,
        "curfew_exceeded": CurfewExceededTrigger,
        "rating_exceeded": RatingExceededTrigger,
        "achievement_unlocked": AchievementUnlockedTrigger,
        "playing_together": PlayingTogetherTrigger,
    }


async def async_get_triggers(
    hass: HomeAssistant,  # noqa: ARG001 -- required by the trigger platform API
) -> dict[str, Any]:
    return TRIGGERS
