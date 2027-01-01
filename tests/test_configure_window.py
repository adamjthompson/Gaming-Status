"""A Configure window saves only what was changed in it."""

from __future__ import annotations

import json

import pytest

from custom_components.gaming_status.config_flow import GamingStatusOptionsFlow
from custom_components.gaming_status.settings import (
    async_update_options,
    merge_changes,
)


def _text(value):
    return json.dumps(value, indent=2, ensure_ascii=False)


@pytest.mark.parametrize(
    ("opened", "mine", "live", "expected"),
    [
        ({"a": 1}, {"a": 1}, {"a": 2}, {"a": 2}),
        ({"a": 1}, {"a": 3}, {"a": 1}, {"a": 3}),
        ({"a": 1}, {"a": 3}, {"a": 2}, {"a": 3}),
        ({}, {"a": 1}, {"b": 2}, {"a": 1, "b": 2}),
        ({"a": 1, "b": 1}, {"b": 1}, {"a": 2, "b": 2}, {"b": 2}),
        ({"a": 1, "b": 1}, {"a": 1, "b": 3}, {"b": 1}, {"b": 3}),
        ({"a": [1]}, {"a": [1, 2]}, {"a": []}, {"a": [1, 2]}),
        (
            {"a": {"x": 1, "y": 1}},
            {"a": {"x": 2, "y": 1}},
            {"a": {"x": 1, "y": 2}},
            {"a": {"x": 2, "y": 2}},
        ),
        (
            {},
            {"p": _text({"a": 1})},
            {"p": _text({"b": 1})},
            {"p": _text({"a": 1, "b": 1})},
        ),
        ({"p": "{}"}, {"p": "not json"}, {"p": _text({"b": 1})}, {"p": "not json"}),
    ],
)
def test_what_wins(opened, mine, live, expected):
    assert merge_changes(opened, mine, live) == expected


@pytest.fixture
def window(hass, entry):
    """A Configure window opened now, whose saves don't show a menu."""
    flow = GamingStatusOptionsFlow(entry)
    flow.hass = hass

    async def _menu():
        return {}

    flow.async_step_init = _menu
    return flow


def _change(options, key, change):
    value = json.loads(options.get(key) or "{}")
    change(value)
    options[key] = _text(value)


async def test_a_switch_turned_off_meanwhile_stays_off(hass, entry, window):
    def _switch(options):
        options["players"]["Maya"]["show_on_public_page"] = False
        options["parental_controls"]["Maya"] = {"screen_time": {"enabled": True}}

    async_update_options(hass, entry, _switch, live=True)
    window._options["public_page_title"] = "Games"
    _change(window._options, "players", lambda p: p["Maya"].update(steam="sensor.new"))
    _change(
        window._options,
        "parental_controls",
        lambda p: p.update(Theo={"curfew": {"enabled": True}}),
    )
    await window._update_and_return()
    await hass.async_block_till_done()

    players = json.loads(entry.options["players"])
    assert players["Maya"] == {"steam": "sensor.new", "show_on_public_page": False}
    assert json.loads(entry.options["parental_controls"]) == {
        "Theo": {"curfew": {"enabled": True}},
        "Maya": {"screen_time": {"enabled": True}},
    }
    assert entry.options["public_page_title"] == "Games"


async def test_the_window_goes_on_from_what_it_saved(hass, entry, window):
    window._options["public_page_title"] = "Games"
    await window._update_and_return()

    def _rename(options):
        options["public_page_title"] = "Our games"

    async_update_options(hass, entry, _rename, live=True)
    window._options["public_page_enabled"] = False
    await window._update_and_return()
    await hass.async_block_till_done()
    assert entry.options["public_page_title"] == "Our games"
    assert entry.options["public_page_enabled"] is False


async def test_a_deleted_player_stays_deleted(hass, entry, window):
    def _switch(options):
        options["players"]["Theo"]["show_on_public_page"] = True

    async_update_options(hass, entry, _switch, live=True)
    _change(window._options, "players", lambda p: p.pop("Theo"))
    await window._update_and_return()
    await hass.async_block_till_done()
    assert list(json.loads(entry.options["players"])) == ["Maya"]
