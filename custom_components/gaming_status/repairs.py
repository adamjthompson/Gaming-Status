"""Fix flows for Gaming Status's Repairs issues."""

from __future__ import annotations

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant

from .server_link import WAITING_ISSUE_ID, async_request_approval


class ApproveWaitingDevicesFlow(ConfirmRepairFlow):
    """Approve every device the issue lists, in Gaming Status Server."""

    def __init__(self, ids: list[str]) -> None:
        super().__init__()
        self._ids = ids

    async def async_step_confirm(self, user_input=None):
        if user_input is not None:
            try:
                await async_request_approval(self.hass, self._ids)
            except Exception:  # MQTT unavailable: nothing was sent
                return self.async_abort(reason="mqtt_unavailable")
        return await super().async_step_confirm(user_input)


async def async_create_fix_flow(
    hass: HomeAssistant,  # noqa: ARG001 - required by the repairs platform
    issue_id: str,
    data: dict | None,
) -> RepairsFlow:
    if issue_id == WAITING_ISSUE_ID:
        ids = [i for i in (data or {}).get("ids", []) if isinstance(i, str)]
        return ApproveWaitingDevicesFlow(ids)
    return ConfirmRepairFlow()
