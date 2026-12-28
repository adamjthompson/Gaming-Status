"""The Repairs issue for Gaming Status Nintendo's sign-in."""

from __future__ import annotations

import json
from types import SimpleNamespace

from homeassistant.helpers import issue_registry as ir

from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.nintendo_link import ISSUE_ID, NintendoLink


async def test_issue_follows_the_topic(hass):
    link = NintendoLink(hass)

    def _issue(payload):
        link._on_message(SimpleNamespace(payload=payload))
        return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)

    issue = _issue(json.dumps({"problem": True, "reason": "expired"}))
    assert issue.translation_key == "nintendo_sign_in_expired"
    issue = _issue(json.dumps({"problem": True, "reason": "not_linked"}))
    assert issue.translation_key == "nintendo_sign_in_not_linked"
    # A reason from a newer version still shows something useful.
    issue = _issue(json.dumps({"problem": True, "reason": "other"}))
    assert issue.translation_key == "nintendo_sign_in_expired"
    assert _issue(json.dumps({"problem": False, "reason": None})) is None
    _issue(json.dumps({"problem": True, "reason": "expired"}))
    # The app was removed, or something else wrote to the topic.
    assert _issue("") is None
    assert _issue("[" * 100_000) is None
