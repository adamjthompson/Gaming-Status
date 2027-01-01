"""Xbox and PC games: a player's "Ignore Xbox for PC games" option.

REAL and PHANTOM are one player's Xbox status changes from one night, as
seconds from the first change. The player was in the game for the first and
had shut the PC down hours before the second. Nothing in the two tells them
apart, which is why the option exists. The names here are made up.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    async_fire_time_changed,
    mock_integration,
)

from custom_components.gaming_status import async_migrate_entry
from custom_components.gaming_status.const import DOMAIN

GAME = "Hades"
STATUS = "sensor.theo_status"
NOW_PLAYING = "sensor.theo_now_playing"
LAST_ONLINE = "sensor.theo_last_online"
XBOX = "sensor.gaming_status_theo_xbox"
DISCORD = "sensor.gaming_status_theo_discord"
AGENT_SOURCE = "sensor.gsa_theo_pc"
AGENT = "sensor.gaming_status_theo_gsa"
DISCORD_USER = "1234"
GAME_APP_ID = "987654321"

# g: the game. l: "Last seen 2h ago" (or 3h, 4h...). o: Online. f: Offline. r: "Last seen 1m
# ago", the only sign in Xbox's own data that the first session was real.
REAL = """
0l 32g 64l 96g 281l 312g 374l 406g 468l 532g 562l 594g 686l 749g 780l 812g
906l 969g 1158l 1221g 1252l 1285g 1378l 1600g 1663l 1694g 1818l 1881g 1944l
1975g 2006l 2038g 2194l 2225g 2257l 2289g 2382l 2414g 2444l 2568g 2598l 2695g
2819l 2851g 2914l 2976g 3038l 3101g 3163l 3195g 3226l 3256g 3287l 3319g 3506l
3600g 3633l 3665g 3758l 3790g 3852l 3915g 3946l 3978g 4042l 4074g 4168l 4230g
4325l 4356g 4417l 4480g 4511l 4543g 4574l 4606g 4698l 4824g 4854l 5103g 5134l
5165g 5227l 5291g 5355l 5510g 5541l 5573g 5603l 5635g 5790l 5823g 5885l 5917g
5979l 6012g 6043f 6106l 6138g 6263l 6294g 6389l 6422g 6548l 6610g 6641l 6704g
6828l 6860f 6894g 6986r 7019g 7050r 7082l 7205o 7236l 7298o 7329l
"""
PHANTOM = """
0o 31l 125g 157l 249g 372l 466g 497l 529g 560l 653g 746l 808g 839l 869g 992l
1055g 1085l 1117g 1148l 1364g 1427l 1520g 1550l 1675g 1705l 1767g 1828l 1921g
1951l 1983g 2014l 2107g 2138l 2382g 2414l 2445g 2476l 2507g 2600l 2630g 2661l
2752g 2783f 2815l 2939g 2970l 3093o 3123l
"""
# From the first game report, at 32 seconds, until the last one ends at 7050.
REAL_MINUTES = 116
# Long enough for the 5-minute grace period to run out.
AFTER = 420


@pytest.fixture
def player():
    return {"xbox": STATUS, "discord": DISCORD_USER}


@pytest.fixture
def options(options, player):
    return {
        **options,
        "players": json.dumps({"Theo": player}),
        "enabled_platforms": ["xbox", "discord", "gsa"],
    }


@pytest.fixture
def _no_sleep():
    """Nothing that sleeps would ever wake up while the clock is frozen."""
    real_sleep = asyncio.sleep
    with patch.object(asyncio, "sleep", lambda _seconds: real_sleep(0)):
        yield


@pytest.fixture
async def theo(hass, freezer, options, tmp_path, _no_sleep):
    """The player, with the official Xbox integration's sensors."""
    freezer.move_to(datetime(2026, 3, 4, 18, 0, tzinfo=dt_util.UTC))
    hass.config.config_dir = str(tmp_path)
    xbox = MockConfigEntry(domain="xbox", unique_id="xuid")
    xbox.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=xbox.entry_id, identifiers={("xbox", "xuid")}
    )
    for key in ("status", "now_playing", "last_online"):
        er.async_get(hass).async_get_or_create(
            "sensor",
            "xbox",
            f"xuid_{key}",
            suggested_object_id=f"theo_{key}",
            config_entry=xbox,
            device_id=device.id,
            translation_key=key,
        )
    hass.states.async_set(STATUS, "Last seen 2h ago: Online")
    hass.states.async_set(NOW_PLAYING, "unknown")
    hass.states.async_set(
        LAST_ONLINE, (dt_util.utcnow() - timedelta(hours=2)).isoformat()
    )
    hass.states.async_set(AGENT_SOURCE, "Offline")
    mock_integration(hass, MockModule("frontend"))
    entry = MockConfigEntry(
        domain=DOMAIN, version=4, minor_version=6, data={}, options=options
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield Theo(hass, freezer, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


class Theo:
    def __init__(self, hass, freezer, entry):
        self.hass = hass
        self.freezer = freezer
        self.entry = entry
        self.device = "Windows"
        # Every sensor that showed the game, however briefly.
        self.started = set()
        hass.bus.async_listen("state_changed", self._note_started)
        # The time Xbox keeps going back to, whatever the player does.
        self.last_seen = dt_util.utcnow() - timedelta(hours=2, minutes=50)

    def _note_started(self, event):
        state = event.data["new_state"]
        if state is not None and state.state == GAME:
            self.started.add(state.entity_id)

    async def wait(self, seconds):
        """Let time pass, with the sensors' 30-second updates."""
        while seconds > 0:
            step = min(30, seconds)
            seconds -= step
            self.freezer.tick(step)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done()

    async def xbox(self, code, last_online=None):
        """One presence answer, as Home Assistant's Xbox sensors show it.
        They update one by one in this order: the status names the game
        before Now playing does."""
        now = dt_util.utcnow()
        # Xbox sends no last-seen time while it shows the player online,
        # which makes Home Assistant start over with the next one it gets.
        old = self.last_seen.isoformat()
        hours = int((now - self.last_seen).total_seconds() // 3600)
        status, last = {
            "g": (GAME, "unknown"),
            "o": ("Online", "unknown"),
            "f": ("Offline", old),
            "l": (f"Last seen {hours}h ago: Online", old),
            "r": (
                f"Last seen 1m ago: {GAME}",
                last_online or (now - timedelta(minutes=1)).isoformat(),
            ),
        }[code]
        self.hass.states.async_set(STATUS, status)
        self.hass.states.async_set(LAST_ONLINE, last)
        if code == "g":
            self.hass.states.async_set(NOW_PLAYING, GAME, {"platform": self.device})
        else:
            self.hass.states.async_set(NOW_PLAYING, "unknown", {"platform": None})
        await self.hass.async_block_till_done()

    async def replay(self, night, without="", **kwargs):
        clock = 0
        for change in night.split():
            at, code = int(change[:-1]), change[-1]
            await self.wait(at - clock)
            clock = at
            if code not in without:
                await self.xbox(code, **kwargs)

    async def discord(self, game, app_id=GAME_APP_ID):
        self.hass.bus.async_fire(
            f"gaming_status_discord_{DISCORD_USER}",
            {
                "state": game or "Offline",
                "app_id": app_id if game else None,
                "user_id": DISCORD_USER,
                "display_name": "Theo",
                "avatar_url": None,
            },
        )
        await self.hass.async_block_till_done()

    async def agent(self, game, launcher="Xbox"):
        self.hass.states.async_set(
            AGENT_SOURCE,
            game or "Offline",
            {"Game Title": game or "Offline", "Launcher": launcher if game else "None"},
        )
        await self.hass.async_block_till_done()

    def timer(self, entity_id):
        return self.hass.states.get(entity_id).attributes["timer_status"]

    def state(self, entity_id):
        return self.hass.states.get(entity_id).state

    def minutes(self, entity_id):
        """Each recorded session's length, newest first."""
        sensor = self.hass.data[DOMAIN]["platform_sensors"][entity_id]
        return [row["duration_seconds"] // 60 for row in sensor._recent_sessions]


# --- Without the option --------------------------------------------------------


async def test_xbox_tracks_pc_games_by_default(theo):
    await theo.replay(REAL)
    await theo.wait(AFTER)
    assert theo.minutes(XBOX) == [REAL_MINUTES]


async def test_xbox_comes_before_discord_by_default(theo):
    await theo.discord(GAME)
    await theo.wait(97)
    await theo.replay(REAL)
    assert theo.timer(DISCORD) == "Paused (Active Elsewhere)"
    await theo.discord(None)
    await theo.wait(AFTER)
    assert theo.minutes(XBOX) == [REAL_MINUTES]
    # Only the time before Xbox's session, never the same time twice.
    assert sum(theo.minutes(DISCORD)) <= 5


class TestAgentByDefault:
    @pytest.fixture
    def player(self):
        return {"xbox": STATUS, "gsa": AGENT_SOURCE}

    async def test_agent_steps_aside_for_xbox(self, theo):
        await theo.agent(GAME)
        await theo.xbox("g")
        await theo.wait(1200)
        assert theo.state(XBOX) == GAME
        assert theo.state(AGENT) == "Offline"


# --- With it -------------------------------------------------------------------


class TestIgnoreXbox:
    @pytest.fixture
    def player(self):
        return {
            "xbox": STATUS,
            "discord": DISCORD_USER,
            "gsa": AGENT_SOURCE,
            "ignore_xbox_pc": True,
        }

    @pytest.mark.parametrize("night", [REAL, PHANTOM], ids=["real", "phantom"])
    async def test_xbox_never_shows_a_pc_game(self, theo, night):
        """Not even for the moment before its device is known."""
        await theo.replay(night)
        await theo.wait(AFTER)
        assert XBOX not in theo.started
        assert theo.minutes(XBOX) == []

    async def test_discord_tracks_the_session_and_nothing_follows(self, theo):
        await theo.discord(GAME)
        await theo.wait(97)
        await theo.replay(REAL)
        assert theo.state(DISCORD) == GAME
        await theo.discord(None)
        await theo.replay(PHANTOM)
        await theo.wait(AFTER)

        assert XBOX not in theo.started
        # From Discord's first report to its last, about two hours later.
        assert theo.minutes(DISCORD) == [(97 + 7329) // 60]

    async def test_agent_tracks_a_game_from_the_xbox_launcher(self, theo):
        """It otherwise steps aside for the Xbox sensor."""
        await theo.agent(GAME)
        await theo.discord(GAME)
        await theo.replay(REAL)
        assert theo.state(AGENT) == GAME
        await theo.agent(None)
        await theo.discord(None)
        await theo.wait(AFTER)

        assert theo.minutes(AGENT) == [7329 // 60]
        assert XBOX not in theo.started
        assert theo.minutes(DISCORD) == []

    async def test_closed_game_does_not_interrupt_the_next_one(self, theo):
        await theo.agent("Celeste", launcher="Epic")
        await theo.replay(PHANTOM)
        assert XBOX not in theo.started
        assert theo.state(AGENT) == "Celeste"
        await theo.agent(None)
        await theo.wait(AFTER)
        assert theo.minutes(AGENT) == [3123 // 60]

    async def test_console_games_are_still_tracked(self, theo):
        theo.device = "Xbox Series X|S"
        await theo.discord(GAME)
        await theo.wait(97)
        await theo.replay(REAL)
        assert theo.timer(DISCORD) == "Paused (Active Elsewhere)"
        await theo.discord(None)
        await theo.wait(AFTER)

        assert theo.minutes(XBOX) == [REAL_MINUTES]
        assert sum(theo.minutes(DISCORD)) <= 5

    async def test_same_game_on_a_console_and_then_on_the_pc(self, theo):
        theo.device = "Xbox Series X|S"
        await theo.xbox("g")
        await theo.wait(1200)
        assert theo.state(XBOX) == GAME
        await theo.xbox("l")
        await theo.wait(AFTER)
        assert len(theo.minutes(XBOX)) == 1

        theo.started.clear()
        theo.device = "Windows"
        await theo.replay(PHANTOM)
        await theo.wait(AFTER)
        assert XBOX not in theo.started
        assert len(theo.minutes(XBOX)) == 1

    async def test_same_game_on_the_pc_and_then_on_a_console(self, theo):
        await theo.xbox("g")
        await theo.wait(600)
        await theo.xbox("l")
        await theo.wait(60)
        assert XBOX not in theo.started

        theo.device = "Xbox Series X|S"
        await theo.xbox("g")
        await theo.wait(1200)
        assert theo.state(XBOX) == GAME

    async def test_moving_to_the_pc_ends_the_console_session(self, theo):
        """Xbox can go from one to the other without a gap."""
        theo.device = "Xbox Series X|S"
        await theo.xbox("g")
        await theo.wait(1200)
        theo.device = "Windows"
        await theo.xbox("g")
        await theo.wait(1200)
        assert theo.state(XBOX) == "Offline"
        assert theo.minutes(XBOX) == [20]

    async def test_a_restart_changes_nothing(self, theo):
        await theo.xbox("g")
        await theo.xbox("l")
        assert await theo.hass.config_entries.async_reload(theo.entry.entry_id)
        await theo.hass.async_block_till_done()
        await theo.xbox("g")
        await theo.wait(600)
        assert XBOX not in theo.started

    async def test_console_session_goes_on_without_now_playing(self, theo):
        theo.device = "Xbox Series X|S"
        await theo.xbox("g")
        await theo.wait(600)
        theo.hass.states.async_set(NOW_PLAYING, "unknown", {"platform": None})
        await theo.wait(1200)
        assert theo.timer(XBOX) == "Running"
        assert theo.state(XBOX) == GAME

    async def test_last_seen_does_not_name_a_pc_game(self, theo):
        await theo.replay("0g 60r 90r 120l")
        attributes = theo.hass.states.get(XBOX).attributes
        assert attributes.get("last_played_game") != GAME

    async def test_without_now_playing_xbox_is_tracked_as_usual(self, theo):
        """Nothing else says which device a game is on."""
        theo.hass.states.async_remove(NOW_PLAYING)
        theo.hass.states.async_set(STATUS, GAME)
        await theo.wait(600)
        assert theo.state(XBOX) == GAME


# --- The setting ---------------------------------------------------------------


async def _details(hass, entry):
    """Opens Theo's Player Details and returns the form."""
    from custom_components.gaming_status.config_flow import (
        GamingStatusOptionsFlow as Flow,
    )

    flow = Flow(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._options = dict(entry.options)
    flow._editing_player = "Theo"
    return flow, await flow.async_step_player_details()


def _saved(flow):
    return json.loads(flow._options["players"])["Theo"]


async def test_option_is_offered_and_saved(theo):
    flow, form = await _details(theo.hass, theo.entry)
    assert form["type"] is FlowResultType.FORM
    assert "ignore_xbox_pc" in form["data_schema"].schema
    await flow.async_step_player_details({"ignore_xbox_pc": True})
    # Saving reloads Gaming Status.
    await theo.hass.async_block_till_done()
    assert _saved(flow)["ignore_xbox_pc"] is True


class TestNoXboxSensor:
    @pytest.fixture
    def player(self):
        return {"discord": DISCORD_USER, "ignore_xbox_pc": True}

    async def test_option_is_hidden_and_kept(self, theo):
        flow, form = await _details(theo.hass, theo.entry)
        assert "ignore_xbox_pc" not in form["data_schema"].schema
        await flow.async_step_player_details({})
        await theo.hass.async_block_till_done()
        assert _saved(flow)["ignore_xbox_pc"] is True


@pytest.mark.parametrize(
    ("player", "enabled", "ignored"),
    [
        ({"discord": DISCORD_USER, "pc_over_xbox": True}, ["discord"], True),
        ({"gsa": AGENT_SOURCE, "pc_over_xbox": True}, ["gsa"], True),
        ({"discord": DISCORD_USER, "pc_over_xbox": False}, ["discord"], False),
        ({"discord": DISCORD_USER}, ["discord"], False),
        # It did nothing here, and ignoring Xbox would lose the PC games.
        ({"pc_over_xbox": True}, ["discord"], False),
        ({"discord": DISCORD_USER, "pc_over_xbox": True}, [], False),
    ],
)
async def test_old_settings_are_replaced(hass, player, enabled, ignored):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        minor_version=3,
        options={
            "players": json.dumps({"Theo": {"xbox": STATUS, **player}}),
            "enabled_platforms": ["xbox", *enabled],
            "xbox_session_start_confirm_seconds": 150,
            "xbox_ghost_session_check": True,
            "session_start_confirm_seconds": 15,
        },
    )
    entry.add_to_hass(hass)
    assert await async_migrate_entry(hass, entry)

    assert entry.minor_version == 6
    assert entry.options["session_start_confirm_seconds"] == 15
    assert not [key for key in entry.options if key.startswith("xbox_")]
    theo = json.loads(entry.options["players"])["Theo"]
    assert theo.get("ignore_xbox_pc", False) is ignored
    assert "pc_over_xbox" not in theo
    assert theo["xbox"] == STATUS
