"""What the public page shows, and what its data leaves out."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.gaming_status import public_page
from custom_components.gaming_status.const import OPT_PUBLIC_PAGE_PLAYER_CARDS
from custom_components.gaming_status.device import async_get_player_device
from custom_components.gaming_status.public_page import (
    _build_layout,
    _layout_cards,
    _layout_history,
    _trim_games,
    async_invalidate_public_cache,
    build_public_payload,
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
        # The sensors can have too few sessions for a whole week.
        ({"metric": "sessions"}, ["week_rolling"]),
        ({"metric": "longest", "rolling": False}, ["week"]),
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


async def test_the_platforms_card_gets_the_whole_week(monkeypatch):
    async def answer(hass, range_, entity_ids, rolling, *, daily):
        return {"range": range_}

    monkeypatch.setattr(public_page, "async_play_history", answer)
    layout = [[{"type": "gaming-status-donut-card", "config": {"window": "month"}}]]
    assert sorted(await _layout_history(None, layout, [])) == ["month"]
    layout[0][0]["config"] = {}
    assert sorted(await _layout_history(None, layout, [])) == ["week_rolling"]


def stats_cards(layout):
    return [
        card["config"]
        for card in _layout_cards(layout)
        if card["type"] == "gaming-status-stats-card"
    ]


def test_the_default_layout_groups_stats_under_headings(monkeypatch):
    monkeypatch.setattr(public_page, "_player_has", lambda *_: True)
    options = {OPT_PUBLIC_PAGE_PLAYER_CARDS: ["gaming-status-stats-card"]}
    entry = SimpleNamespace(options=options)
    layout, grid, notice = _build_layout(
        None, entry, list(MASTERS), MASTERS, False, None
    )
    assert (grid, notice) == (None, None)
    shown = stats_cards(layout)
    assert [config["title"] for config in shown] == ["Maya", "Theo"]
    assert all(config["show_group_headings"] is True for config in shown)


@pytest.mark.parametrize("setting", [{}, {"show_group_headings": True}])
def test_a_mirrored_stats_card_keeps_its_own_headings_setting(setting):
    card = {"type": "custom:gaming-status-stats-card", **MAYA, **setting}
    view = {"sections": [{"cards": [{"type": "vertical-stack", "cards": [card]}]}]}
    entry = SimpleNamespace(options={})
    layout, _, _ = _build_layout(None, entry, list(MASTERS), MASTERS, True, view)
    assert stats_cards(layout) == [{**MAYA, **setting}]


@pytest.mark.parametrize(
    ("shown", "hidden"),
    [
        ({}, ""),
        ({"header": False}, "header"),
        ({"footer": False}, "footer"),
        ({"header": False, "footer": False}, "header footer"),
    ],
)
async def test_the_header_and_footer_can_be_hidden(
    hass, entry, hass_client_no_auth, monkeypatch, shown, hidden
):
    # Saving reloads Gaming Status, whose sensors wait 5 seconds to settle.
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _seconds: real_sleep(0))
    # As someone would: Configure > Public Page, changing only these.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "public_page"}
    )
    changes = {f"public_page_show_{part}": value for part, value in shown.items()}
    await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"public_page_enabled": True, "public_page_require_key": False, **changes},
    )
    await hass.async_block_till_done()
    for part in ("header", "footer"):
        assert entry.options[f"public_page_show_{part}"] is shown.get(part, True)

    public_page.async_register_public_views(hass)
    client = await hass_client_no_auth()
    page = await (await client.get("/gaming_status/public")).text()
    assert f'data-hide="{hidden}"' in page
    data = await (await client.get("/api/gaming_status/public.json")).json()
    assert data["hide"] == hidden


def mirror(view):
    entry = SimpleNamespace(options={})
    layout, grid, _ = _build_layout(None, entry, list(MASTERS), MASTERS, True, view)
    return layout, grid


STATUS = {"type": "custom:gaming-status-card"}
CHART = {"type": "custom:gaming-status-weekly-activity-card"}
PRIVATE = {**CHART, "single_entity": "sensor.gaming_status_sam_master"}


def test_a_mirrored_view_keeps_its_sections_and_sizes():
    view = {
        "type": "sections",
        "max_columns": 2,
        "dense_section_placement": True,
        "sections": [
            {"cards": [{"type": "heading", "heading": "Players"}, STATUS]},
            # Nothing on these can be shown, so they take up no space.
            {"column_span": 2, "cards": [{"type": "heading"}]},
            {"column_span": 3, "cards": [PRIVATE]},
            {
                "column_span": 2,
                "row_span": 2,
                "cards": [
                    {**CHART, "grid_options": {"columns": "full", "rows": 6}},
                    {**CHART, "layout_options": {"grid_columns": 2, "grid_rows": 3}},
                    {**CHART, "grid_options": {"columns": "wide", "rows": "auto"}},
                ],
            },
        ],
    }
    layout, grid = mirror(view)
    assert grid == {"columns": 2, "dense": True, "spans": [[1, 1], [2, 2]]}
    assert [[card["size"] for card in group] for group in layout] == [
        [{}],
        [{"columns": "full", "rows": 6}, {"columns": 6, "rows": 3}, {}],
    ]


def test_a_mirrored_view_keeps_its_stacks():
    stack = {
        "type": "horizontal-stack",
        "grid_options": {"columns": 24},
        "cards": [
            STATUS,
            {"type": "grid", "columns": 2, "square": False, "cards": [CHART, PRIVATE]},
            {"type": "vertical-stack", "cards": [PRIVATE]},
            {"type": "conditional", "card": CHART},
        ],
    }
    ((shown,),), grid = mirror({"cards": [stack]})
    assert grid is None
    assert (shown["stack"], shown["size"]) == ("horizontal", {"columns": 24})
    status, inner, chart = shown["cards"]
    assert status["type"] == "gaming-status-card"
    assert (inner["stack"], inner["columns"], inner["square"]) == ("grid", 2, False)
    assert len(inner["cards"]) == 1
    assert chart["type"] == "gaming-status-weekly-activity-card"
    assert len(list(_layout_cards([[shown]]))) == 3


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        ({"type": "masonry", "cards": [STATUS]}, None),
        ({"type": "panel", "cards": [STATUS]}, {"panel": True}),
        ({"sections": [{"cards": [STATUS]}]}, 4),
        ({"max_columns": "two", "sections": [{"cards": [STATUS]}]}, 4),
    ],
)
def test_how_a_mirrored_view_is_arranged(view, expected):
    _, grid = mirror(view)
    assert (grid["columns"] if expected == 4 else grid) == expected


def test_a_mirrored_card_leaves_out_who_can_see_it():
    condition = {"condition": "user", "users": ["a-user-id"]}
    layout, _ = mirror({"cards": [{**STATUS, "visibility": [condition]}]})
    assert layout == [[{"type": "gaming-status-card", "config": {}, "size": {}}]]


def test_cards_in_stacks_get_their_games():
    games = {"state": "5", "attributes": {"games": GAMES}}
    states = {"sensor.gaming_status_maya_library_steam": games}
    card = {"type": "gaming-status-stats-card", "config": MAYA}
    _trim_games(states, [[{"stack": "vertical", "cards": [card]}]], MASTERS)
    assert states["sensor.gaming_status_maya_library_steam"] is games


# --- What isn't sent -----------------------------------------------------------


async def test_a_helper_on_a_players_device_isnt_sent(hass, entry):
    """Unless a card on the page names it."""
    registry = er.async_get(hass)
    device = async_get_player_device(hass, "Maya")
    for name in ("maya_energy", "maya_console_power"):
        registry.async_get_or_create(
            "sensor",
            "utility_meter",
            name,
            suggested_object_id=name,
            device_id=device.id,
        )
        hass.states.async_set(f"sensor.{name}", "5", {"friendly_name": name})
    sent = (await build_public_payload(hass))["states"]
    assert MASTERS["Maya"] in sent
    assert not [entity_id for entity_id in sent if "gaming_status" not in entity_id]

    card = {"type": "gaming-status-card", "size": {}}
    named = "sensor.maya_energy, sensor.gaming_status_maya_master"
    layout = [[{**card, "config": {"manual_entities": named}}]], None, None
    async_invalidate_public_cache(hass)
    with patch.object(public_page, "_build_layout", return_value=layout):
        sent = (await build_public_payload(hass))["states"]
    assert "sensor.maya_energy" in sent
    assert "sensor.maya_console_power" not in sent


@pytest.mark.parametrize(
    "key", ["game_content_rating", "current_game_rating", "cached_game_rating"]
)
def test_ratings_arent_sent(key):
    assert public_page._key_flags(key)[0]


def test_a_mirrored_card_leaves_out_what_no_card_reads():
    card = {
        "type": "custom:gaming-status-card",
        "title": "Players",
        "tap_action": {"action": "call-service", "service": "script.secret"},
        "hold_action": {"action": "none"},
        "double_tap_action": {"action": "none"},
        "card_mod": {"style": "{{ states('sensor.secret') }}"},
    }
    view = {"cards": [card, {"type": "custom:gaming-status-parental-controls-card"}]}
    groups, _, _ = _build_layout(None, None, ["Maya"], MASTERS, True, view)
    [item] = _layout_cards(groups)
    assert item["config"] == {"title": "Players"}


def test_a_themes_card_mod_styles_arent_sent(hass):
    theme = {
        "primary-color": "red",
        "card-mod-theme": "x",
        "card-mod-card-yaml": "{{ states('sensor.secret') }}",
        "modes": {"dark": {"primary-color": "blue", "card-mod-root": "x"}},
    }
    hass.data[public_page._FRONTEND_THEMES_KEY] = {"x": theme}
    sent = public_page._theme_vars(hass, "x")
    assert sent["base"] == {"--primary-color": "red"}
    assert sent["dark"] == {"--primary-color": "blue"}
