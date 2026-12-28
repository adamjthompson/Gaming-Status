"""Extra screen time: today only, in both places that work out the limit."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockUser,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.screen_time import (
    ExtraScreenTime,
    extra_minutes,
    notification_buttons,
)

NUMBER = "number.gaming_status_maya_parental_screen_time_extra"
MASTER = "sensor.gaming_status_maya_master"


@pytest.fixture
def options(options):
    return {
        **options,
        "enable_parental": True,
        "enable_notifications": True,
        "notification_endpoints": json.dumps(
            {
                "phone": {
                    "name": "Phone",
                    "type": "Mobile App",
                    "service": "notify.mobile_app_phone",
                }
            }
        ),
        "parental_controls": json.dumps(
            {
                "Maya": {
                    "screen_time": {
                        "enabled": True,
                        "weekday_minutes": 60,
                        "weekend_minutes": 60,
                        "repeat": 0,
                        "action": ["phone"],
                        "extra_buttons": True,
                    }
                }
            }
        ),
    }


async def _give(hass, minutes, player="Maya", context=None):
    await hass.services.async_call(
        DOMAIN,
        "add_screen_time",
        {"player": player, "minutes": minutes},
        blocking=True,
        context=context,
    )
    await _settle(hass)


async def _settle(hass):
    """Past the master sensor's short wait between updates."""
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()


def _limit(hass):
    return hass.states.get(MASTER).attributes["daily_play_limit_minutes"]


async def test_adds_to_today_and_takes_back(hass, entry):
    assert _limit(hass) == 60
    await _give(hass, 30)
    assert _limit(hass) == 90
    assert hass.states.get(NUMBER).state == "30.0"
    await _give(hass, -10)
    assert _limit(hass) == 80
    # Taking back more than was given leaves the normal limit.
    await _give(hass, -500)
    assert _limit(hass) == 60


async def test_number_sets_it(hass, entry):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": NUMBER, "value": 45}, blocking=True
    )
    await _settle(hass)
    assert _limit(hass) == 105


async def test_ends_at_midnight(hass, entry, freezer):
    await _give(hass, 30)
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight)
    async_fire_time_changed(hass, midnight)
    await _settle(hass)
    assert _limit(hass) == 60
    assert hass.states.get(NUMBER).state == "0.0"


async def test_survives_a_restart(hass, entry):
    await _give(hass, 30)
    again = ExtraScreenTime(hass, entry)
    await again.async_start()
    assert again.minutes("Maya") == 30
    again.async_stop()


async def test_says_when_it_cant(hass, entry):
    with pytest.raises(ServiceValidationError):
        await _give(hass, 30, player="Nobody")
    # Theo has no limit to add to.
    with pytest.raises(ServiceValidationError):
        await _give(hass, 30, player="Theo")


async def test_admin_restriction(hass, entry):
    child = MockUser().add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "restrict_history_edits": True}
    )
    await hass.async_block_till_done()
    with pytest.raises(Unauthorized):
        await _give(hass, 30, context=Context(user_id=child.id))
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": NUMBER, "value": 45},
            blocking=True,
            context=Context(user_id=child.id),
        )
    assert extra_minutes(hass, "Maya") == 0


async def _press(hass, action, user_id):
    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": action},
        context=Context(user_id=user_id),
    )
    await hass.async_block_till_done()


async def test_buttons_need_an_admin(hass, entry):
    child = MockUser().add_to_hass(hass)
    parent = MockUser(is_owner=True).add_to_hass(hass)
    action = notification_buttons("Maya")[1]["action"]
    # The general admin restriction is off, and it's still refused.
    await _press(hass, action, child.id)
    await _press(hass, action, None)
    assert extra_minutes(hass, "Maya") == 0
    await _press(hass, action, parent.id)
    assert extra_minutes(hass, "Maya") == 30


async def test_old_and_made_up_buttons_do_nothing(hass, entry, freezer):
    parent = MockUser(is_owner=True).add_to_hass(hass)
    action = notification_buttons("Maya")[1]["action"]
    await _press(hass, action.replace(":30", ":999"), parent.id)
    await _press(hass, action.replace(":maya:", ":theo:"), parent.id)
    assert extra_minutes(hass, "Maya") == extra_minutes(hass, "Theo") == 0
    freezer.tick(timedelta(days=1))
    await _press(hass, action, parent.id)
    assert extra_minutes(hass, "Maya") == 0


async def test_limit_alert_counts_it_and_has_buttons(hass, entry):
    sent: list[dict] = []

    async def _notify(call: ServiceCall) -> None:
        sent.append(dict(call.data))

    hass.services.async_register("notify", "mobile_app_phone", _notify)
    exceeded = async_capture_events(hass, "gaming_status_screen_time_exceeded")
    notifier = hass.data[DOMAIN]["notifier"]
    state = hass.states.get(MASTER)
    playing = {**state.attributes, "total_daily_hours": 1.25}
    hass.states.async_set(MASTER, "Hades", playing)

    async def _check():
        with patch.object(notifier, "_make_external_url", return_value=None):
            await notifier._check_parental_controls(None)
        await hass.async_block_till_done()

    await _give(hass, 30)
    hass.states.async_set(MASTER, "Hades", playing)
    await _check()
    assert not exceeded
    assert not sent

    await _give(hass, -30)
    hass.states.async_set(MASTER, "Hades", playing)
    await _check()
    assert exceeded[0].data["minutes_over"] == 15
    assert [b["title"] for b in sent[0]["data"]["actions"]] == [
        "+15 min",
        "+30 min",
        "+60 min",
    ]
