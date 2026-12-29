"""Xbox sessions on a PC: telling a real one from a phantom one, and Discord
and Gaming Status Agent coming before Xbox.

REAL and PHANTOM are one player's Xbox status changes from one night, as
seconds from the first change. The player was in the game for the first and
had shut the PC down hours before the second. The names here are made up.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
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

from custom_components.gaming_status import xbox_evidence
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
XBOX_RELAY_APP_ID = "622174530214821906"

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
# With the last game report at 7019 seconds and the first that held at 96.
REAL_MINUTES = 115
# Long enough for the 5-minute grace period to run out.
AFTER = 420


@pytest.fixture
def player():
    return {"xbox": STATUS, "discord": DISCORD_USER}


@pytest.fixture
def settings():
    return {"xbox_session_start_confirm_seconds": 120, "xbox_ghost_session_check": True}


@pytest.fixture
def options(options, player, settings):
    return {
        **options,
        **settings,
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
        domain=DOMAIN, version=4, minor_version=3, data={}, options=options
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
        self.started = set()
        # The time Xbox keeps going back to, whatever the player does.
        self.last_seen = dt_util.utcnow() - timedelta(hours=2, minutes=50)

    async def wait(self, seconds):
        """Let time pass, with the sensors' 30-second updates."""
        while seconds > 0:
            step = min(30, seconds)
            seconds -= step
            self.freezer.tick(step)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done()
            for entity_id in (XBOX, DISCORD, AGENT):
                state = self.hass.states.get(entity_id)
                if state is not None and state.state == GAME:
                    self.started.add(entity_id)

    async def xbox(self, code, last_online=None):
        """One presence answer, as Home Assistant's Xbox sensors show it."""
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
        self.hass.states.async_set(LAST_ONLINE, last)
        if code == "g":
            self.hass.states.async_set(NOW_PLAYING, GAME, {"platform": self.device})
        else:
            self.hass.states.async_set(NOW_PLAYING, "unknown", {"platform": None})
        self.hass.states.async_set(STATUS, status)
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


# --- Real or phantom ---------------------------------------------------------


@pytest.mark.parametrize(
    "last_online",
    [None, "2026-03-04T15:00:00+00:00"],
    ids=["last-online-moved-briefly", "last-online-never-moved"],
)
async def test_real_session_is_kept(theo, caplog, last_online):
    """Xbox put the player online for half a minute, then took it back."""
    await theo.replay(REAL, last_online=last_online)
    await theo.wait(AFTER)

    assert theo.state(XBOX) == "Offline"
    assert theo.minutes(XBOX) == [REAL_MINUTES]
    assert "as a phantom" not in caplog.text


async def test_phantom_session_is_discarded_and_logged(theo, caplog):
    await theo.replay(PHANTOM)
    await theo.wait(AFTER)

    assert XBOX in theo.started
    assert theo.minutes(XBOX) == []
    [record] = [r for r in caplog.records if "as a phantom" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert GAME in record.getMessage()


async def test_phantom_does_not_take_the_real_session_with_it(theo):
    await theo.replay(REAL)
    await theo.wait(AFTER)
    theo.last_seen = dt_util.utcnow()
    await theo.wait(2 * 3600)
    last_seen = theo.hass.states.get(XBOX).attributes["last_online_valid_timestamp"]
    await theo.replay(PHANTOM)
    await theo.wait(AFTER)

    assert theo.minutes(XBOX) == [REAL_MINUTES]
    after = theo.hass.states.get(XBOX).attributes["last_online_valid_timestamp"]
    assert after == last_seen


async def test_discord_seeing_the_game_keeps_the_session(theo):
    """Even when Xbox itself never showed the player online."""
    await theo.discord(GAME)
    await theo.wait(97)
    await theo.replay(REAL, without="r")
    await theo.discord(None)
    await theo.wait(AFTER)

    # Without those two answers, the last game report lasts a minute longer.
    assert theo.minutes(XBOX) == [REAL_MINUTES + 1]


async def test_discord_repeating_what_xbox_said_proves_nothing(theo):
    """Discord also relays the player's linked Xbox account."""
    await theo.discord(GAME, app_id=XBOX_RELAY_APP_ID)
    await theo.replay(PHANTOM)
    await theo.wait(AFTER)

    assert XBOX in theo.started
    assert theo.minutes(XBOX) == []


async def test_proof_outlasts_a_restart(theo):
    await theo.replay("0l 32g 281l 312g 700r 730g 900l 930g")
    assert await theo.hass.config_entries.async_reload(theo.entry.entry_id)
    await theo.hass.async_block_till_done()
    assert theo.state(XBOX) == GAME
    await theo.replay("0g 60l")
    await theo.wait(AFTER)

    assert len(theo.minutes(XBOX)) == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("Last seen 1m ago: Hades", True),
        ("Last seen 28m ago: Hades", True),
        # Rounded down: could be from just before the start.
        ("Last seen 29m ago: Hades", False),
        ("Last seen 1h ago: Hades", False),
        ("Last seen 2d ago", False),
        ("Hades", False),
        ("Online", False),
        (None, False),
    ],
)
def test_seen_since(status, expected):
    now = dt_util.utcnow()
    start = now - timedelta(minutes=29, seconds=30)
    assert xbox_evidence.seen_since(status, start, now) is expected


class TestLongerConfirmation:
    @pytest.fixture
    def settings(self):
        return {"xbox_session_start_confirm_seconds": 150}

    async def test_blocks_the_phantom(self, theo):
        await theo.replay(PHANTOM)
        await theo.wait(AFTER)
        assert XBOX not in theo.started

    async def test_does_not_block_the_real_session(self, theo):
        await theo.replay(REAL)
        await theo.wait(AFTER)
        assert theo.minutes(XBOX) == [REAL_MINUTES]


# --- Discord and the Agent before Xbox ---------------------------------------


async def test_xbox_comes_first_by_default(theo):
    await theo.discord(GAME)
    await theo.wait(97)
    await theo.replay(REAL)
    assert theo.timer(XBOX) != theo.timer(DISCORD)
    assert theo.timer(DISCORD) == "Paused (Active Elsewhere)"
    await theo.discord(None)
    await theo.wait(AFTER)
    assert theo.minutes(XBOX) == [REAL_MINUTES]
    # Only the time before Xbox's session, never the same time twice.
    assert sum(theo.minutes(DISCORD)) <= 5


class TestPcFirst:
    @pytest.fixture
    def player(self):
        return {
            "xbox": STATUS,
            "discord": DISCORD_USER,
            "gsa": AGENT_SOURCE,
            "pc_over_xbox": True,
        }

    async def test_discord_tracks_the_whole_session(self, theo):
        await theo.discord(GAME)
        await theo.wait(97)
        await theo.replay(REAL)
        assert theo.state(DISCORD) == GAME
        await theo.discord(None)
        await theo.wait(AFTER)

        assert XBOX not in theo.started
        assert theo.minutes(XBOX) == []
        # From Discord's first report to its last, about two hours later.
        assert theo.minutes(DISCORD) == [(97 + 7329) // 60]

    async def test_xbox_still_tracks_console_games(self, theo):
        theo.device = "Xbox Series X|S"
        await theo.discord(GAME)
        await theo.wait(97)
        await theo.replay(REAL)
        assert theo.timer(DISCORD) == "Paused (Active Elsewhere)"
        await theo.discord(None)
        await theo.wait(AFTER)

        assert theo.minutes(XBOX) == [REAL_MINUTES]
        assert sum(theo.minutes(DISCORD)) <= 5

    async def test_xbox_still_tracks_what_discord_does_not_report(self, theo):
        await theo.replay(REAL)
        await theo.wait(AFTER)
        assert theo.minutes(XBOX) == [REAL_MINUTES]

    async def test_discord_ignores_the_xbox_relay(self, theo):
        await theo.discord(GAME, app_id=XBOX_RELAY_APP_ID)
        await theo.replay(REAL)
        assert theo.state(XBOX) == GAME
        assert theo.state(DISCORD) == "Offline"

    async def test_discord_takes_over_once_the_device_is_known(self, theo):
        """Discord reports a game once, so it can't miss its chance."""
        theo.device = None
        await theo.xbox("g")
        await theo.wait(150)
        await theo.discord(GAME)
        assert theo.state(XBOX) == GAME
        assert theo.state(DISCORD) == "Offline"

        theo.device = "Windows"
        await theo.xbox("g")
        await theo.wait(60)
        assert theo.state(DISCORD) == GAME
        await theo.wait(AFTER)
        assert theo.state(DISCORD) == GAME
        assert theo.state(XBOX) == "Offline"

    async def test_xbox_takes_over_when_discord_closes(self, theo):
        await theo.discord(GAME)
        await theo.xbox("g")
        await theo.wait(1200)
        assert theo.state(XBOX) == "Offline"
        await theo.discord(None)
        await theo.xbox("g")
        await theo.wait(AFTER + 180)
        assert theo.state(DISCORD) == "Offline"
        assert theo.state(XBOX) == GAME

    async def test_agent_comes_before_xbox_and_discord(self, theo):
        """A game the Agent finds through the Xbox launcher, which otherwise
        steps aside for the Xbox sensor."""
        await theo.agent(GAME)
        await theo.discord(GAME)
        await theo.replay(REAL)
        assert theo.state(AGENT) == GAME
        await theo.agent(None)
        await theo.discord(None)
        await theo.wait(AFTER)

        assert theo.minutes(AGENT) == [7329 // 60]
        assert theo.minutes(XBOX) == []
        assert theo.minutes(DISCORD) == []


class TestAgentByDefault:
    @pytest.fixture
    def player(self):
        return {"xbox": STATUS, "gsa": AGENT_SOURCE}

    async def test_agent_still_steps_aside_for_xbox(self, theo):
        await theo.agent(GAME)
        await theo.xbox("g")
        await theo.wait(1200)
        assert theo.state(XBOX) == GAME
        assert theo.state(AGENT) == "Offline"


# --- The option ----------------------------------------------------------------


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


async def test_option_is_offered_and_saved(theo):
    flow, form = await _details(theo.hass, theo.entry)
    assert form["type"] is FlowResultType.FORM
    assert "pc_over_xbox" in form["data_schema"].schema
    await flow.async_step_player_details({"pc_over_xbox": True})
    assert json.loads(flow._options["players"])["Theo"]["pc_over_xbox"] is True


class TestXboxOnlyPlayer:
    @pytest.fixture
    def player(self):
        return {"xbox": STATUS, "pc_over_xbox": True}

    async def test_option_is_hidden_and_kept(self, theo):
        flow, form = await _details(theo.hass, theo.entry)
        assert "pc_over_xbox" not in form["data_schema"].schema
        await flow.async_step_player_details({})
        assert json.loads(flow._options["players"])["Theo"]["pc_over_xbox"] is True


# --- The test log ----------------------------------------------------------------


class FakeXbox:
    """Answers like Xbox's title history and user stats services."""

    def __init__(self, titles, stats=None, stats_error=None):
        self.requests = []
        self._titles, self._stats, self._error = titles, stats, stats_error
        self.session = self
        self.titlehub = SimpleNamespace(TITLEHUB_URL="https://titlehub", _headers={})
        self.userstats = SimpleNamespace(
            USERSTATS_URL="https://userstats",
            HEADERS_USERSTATS={},
            rate_limit_read=None,
        )

    async def get(self, url, **_kwargs):
        self.requests.append(url)
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"titles": self._titles}
        )

    async def post(self, url, **kwargs):
        self.requests.append((url, kwargs["json"]))

        def raise_for_status():
            if self._error:
                raise self._error

        return SimpleNamespace(
            raise_for_status=raise_for_status, json=lambda: self._stats
        )


TITLES = [
    {"titleId": "1", "name": "Celeste"},
    {
        "titleId": "42",
        "name": GAME,
        "titleHistory": {"lastTimePlayed": "2026-03-04T19:59:00Z"},
    },
]
STATS = {
    "groups": [],
    "statlistscollection": [{"stats": [{"name": "MinutesPlayed", "value": "431"}]}],
}


@pytest.fixture
def fake_xbox():
    fake = FakeXbox(TITLES, STATS)

    async def resolve(_hass, _entity_id):
        return object(), object(), "xuid-secret"

    with (
        patch(
            "custom_components.gaming_status.utils.resolve_xbox_entry_and_session",
            resolve,
        ),
        patch(
            "custom_components.gaming_status.xbox_client.get_xbox_client",
            lambda *_args: fake,
        ),
    ):
        yield fake


def _evidence(caplog):
    return [m for m in caplog.messages if m.startswith("Xbox evidence")]


async def test_nothing_is_requested_unless_the_log_is_on(theo, fake_xbox, caplog):
    caplog.set_level(logging.WARNING, logger=xbox_evidence.__name__)
    await theo.replay(PHANTOM)
    await theo.wait(3600 + AFTER)
    assert fake_xbox.requests == []
    assert _evidence(caplog) == []


async def test_log_covers_the_session_and_an_hour_after(theo, fake_xbox, caplog):
    caplog.set_level(logging.INFO, logger=xbox_evidence.__name__)
    await theo.replay(PHANTOM)
    await theo.wait(AFTER)
    await theo.hass.async_block_till_done(wait_background_tasks=True)
    assert [m.split(" | ")[1] for m in _evidence(caplog)] == ["start", "end"]
    await theo.wait(3600)
    await theo.hass.async_block_till_done(wait_background_tasks=True)

    lines = _evidence(caplog)
    assert [m.split(" | ")[1] for m in lines] == [
        "start",
        "end",
        "15 min after the end",
        "60 min after the end",
    ]
    for line in lines:
        assert "last time played: 2026-03-04T19:59:00Z" in line
        assert "minutes played: 431" in line
        assert "xuid-secret" not in line
    assert "discarded, device: Windows, proof: none" in lines[1]
    # Logging changes nothing about the session itself.
    assert theo.minutes(XBOX) == []


async def test_sample_says_why_something_is_missing():
    class ForbiddenError(Exception):
        response = SimpleNamespace(status_code=403)

    sample = xbox_evidence._async_sample
    assert await sample(FakeXbox(TITLES, stats_error=ForbiddenError()), "x", GAME) == (
        "2026-03-04T19:59:00Z",
        "unavailable (HTTP 403)",
    )
    assert await sample(FakeXbox(TITLES, {"groups": []}), "x", GAME) == (
        "2026-03-04T19:59:00Z",
        "no value",
    )
    missing, _ = await sample(FakeXbox([]), "x", GAME)
    assert missing.startswith("not among")
