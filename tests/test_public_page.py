"""What the public page shows, and what its data leaves out."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from custom_components.gaming_status import public_page
from custom_components.gaming_status.const import OPT_PUBLIC_PAGE_PLAYER_CARDS
from custom_components.gaming_status.public_page import (
    _build_layout,
    _layout_history,
    _trim_games,
)

GAMES = [
    {"title": "Hades", "platform": "steam", "percent": 40},
    {"title": "Celeste", "platform": "steam", "percent": 100},
    {"title": "Unplayed", "platform": "steam", "percent": 0},
    {"title": "Unknown", "platform": "steam", "percent": None},
]
MASTERS = {
    "Maya": "sensor.gaming_status_maya_master",
    "Theo": "sensor.gaming_status_theo_master",
}


def titles(card_type, player, config):
    """The Steam games left for a player when the page has only this card."""
    states = {
        f"sensor.gaming_status_{name}_library_{p}": {
            "state": "5",
            "attributes": {"games": GAMES, "game_count": 4},
        }
        for name in ("maya", "theo")
        for p in ("steam", "xbox")
    }
    before = copy.deepcopy(states)
    originals = dict(states)
    _trim_games(states, [[{"type": card_type, "config": config}]], MASTERS)
    assert originals == before  # what the next build reuses isn't changed
    attributes = states[f"sensor.gaming_status_{player}_library_steam"]["attributes"]
    assert attributes["game_count"] == 4
    games = attributes.get("games")
    return None if games is None else [game["title"] for game in games]


EVERY = [game["title"] for game in GAMES]
EARNED = ["Hades", "Celeste"]
MAYA = {"single_entity": MASTERS["Maya"]}


@pytest.mark.parametrize(
    ("card", "config", "maya", "theo"),
    [
        ("gaming-status-card", {}, None, None),
        ("gaming-status-calendar-card", {}, None, None),
        ("gaming-status-leaderboard-card", {}, None, None),
        (
            "gaming-status-leaderboard-card",
            {"metric": "steam_total_playtime"},
            EVERY,
            EVERY,
        ),
        ("gaming-status-library-card", {}, EVERY, EVERY),
        ("gaming-status-library-card", MAYA, EVERY, None),
        (
            "gaming-status-library-card",
            {**MAYA, "exclude_zero_completion": True},
            EARNED,
            None,
        ),
        ("gaming-status-completion-tracker-card", MAYA, EARNED, None),
        # It can list games at 0% when there's nothing closer.
        ("gaming-status-near-completion-card", MAYA, EVERY, None),
        (
            "gaming-status-completion-tracker-card",
            {**MAYA, "filter": "near"},
            EVERY,
            None,
        ),
        ("gaming-status-stats-card", MAYA, EVERY, None),
        ("gaming-status-gamercard-card", {**MAYA, "platform": "steam"}, EVERY, None),
        ("gaming-status-gamercard-card", {**MAYA, "platform": "xbox"}, None, None),
        # A card made after this was written.
        ("gaming-status-future-card", {}, EVERY, EVERY),
    ],
)
def test_only_the_games_a_card_reads_are_sent(card, config, maya, theo):
    assert titles(card, "maya", config) == maya
    assert titles(card, "theo", config) == theo


def test_a_card_that_needs_everything_wins():
    state = {"state": "5", "attributes": {"games": GAMES}}
    states = {"sensor.gaming_status_maya_library_steam": state}
    layout = [
        [
            {
                "type": "gaming-status-library-card",
                "config": {**MAYA, "exclude_zero_completion": True},
            },
            {"type": "gaming-status-stats-card", "config": MAYA},
        ]
    ]
    _trim_games(states, layout, MASTERS)
    assert states["sensor.gaming_status_maya_library_steam"] is state


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        # This week's playtime comes from the sensors, but not its achievements.
        ({"metric": "hours"}, []),
        ({"metric": "achievements"}, ["achievements_week_rolling"]),
        (
            {"metric": "achievements", "window": "year", "rolling": False},
            ["achievements_year"],
        ),
        ({"metric": "achievements", "window": "all"}, ["achievements_all"]),
        ({"metric": "hours", "window": "month", "rolling": True}, ["month_rolling"]),
    ],
)
async def test_the_leaderboard_gets_the_history_it_shows(monkeypatch, config, expected):
    async def answer(hass, range_, entity_ids, rolling, *, daily):
        return {"range": range_}

    monkeypatch.setattr(public_page, "async_play_history", answer)
    monkeypatch.setattr(public_page, "async_achievement_history", answer)
    layout = [[{"type": "gaming-status-leaderboard-card", "config": config}]]
    found = await _layout_history(None, layout, list(MASTERS.values()))
    assert sorted(found) == expected


def stats_cards(layout):
    return [
        card["config"]
        for group in layout
        for card in group
        if card["type"] == "gaming-status-stats-card"
    ]


def test_the_default_layout_groups_stats_under_headings(monkeypatch):
    monkeypatch.setattr(public_page, "_player_has", lambda *_: True)
    options = {OPT_PUBLIC_PAGE_PLAYER_CARDS: ["gaming-status-stats-card"]}
    entry = SimpleNamespace(options=options)
    layout, notice = _build_layout(None, entry, list(MASTERS), MASTERS, False, None)
    assert notice is None
    shown = stats_cards(layout)
    assert [config["title"] for config in shown] == ["Maya", "Theo"]
    assert all(config["show_group_headings"] is True for config in shown)


@pytest.mark.parametrize("setting", [{}, {"show_group_headings": True}])
def test_a_mirrored_stats_card_keeps_its_own_headings_setting(setting):
    card = {"type": "custom:gaming-status-stats-card", **MAYA, **setting}
    view = {"sections": [{"cards": [{"type": "vertical-stack", "cards": [card]}]}]}
    entry = SimpleNamespace(options={})
    layout, _ = _build_layout(None, entry, list(MASTERS), MASTERS, True, view)
    assert stats_cards(layout) == [{**MAYA, **setting}]
