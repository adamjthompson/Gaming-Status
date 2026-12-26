"""The Discord bots used for game tracking: one gateway client per token.

Each bot runs in its own background task, which starts it again whenever it
stops. nextcord reconnects after a dropped connection, but not after a
failed login or a failed first connection (such as Home Assistant starting
while the internet is down), so that's handled here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, OPT_PLAYERS

_LOGGER = logging.getLogger(__name__)

# Two bots that share a server each report the same presence change, and one
# bot can report a change twice (on_presence_update and on_member_update).
# Identical reports for a player this close together are sent on once.
DUPLICATE_WINDOW_SECONDS = 2.0

# Waits between attempts; the last one repeats. Starts over once connected.
RETRY_SECONDS = (30, 60, 120, 300, 600, 900)
# For a problem only the user can fix (see _user_problem). Still retried, so
# fixing it in the Developer Portal needs no reload.
USER_PROBLEM_RETRY_SECONDS = 3600
CLOSE_TIMEOUT_SECONDS = 5

ISSUE_PREFIX = "discord_bot_"
ISSUE_TOKEN_REJECTED = "discord_bot_token_rejected"  # noqa: S105 - an issue ID
ISSUE_INTENTS_MISSING = "discord_bot_intents_missing"
_DEVELOPER_PORTAL_URL = "https://discord.com/developers/applications"
# The gateway's "Authentication failed" close code.
_CLOSE_AUTHENTICATION_FAILED = 4004


@dataclass
class DiscordBot:
    """One token's bot. client is None between attempts."""

    number: int
    client: Any = None
    task: asyncio.Task | None = None
    failures: int = 0

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_ready()


@callback
def async_clear_issues(hass: HomeAssistant, number: int | None = None) -> None:
    """Remove the Repairs issues of one bot, or of every bot."""
    for domain, issue_id in list(ir.async_get(hass).issues):
        if (
            domain == DOMAIN
            and issue_id.startswith(ISSUE_PREFIX)
            and (number is None or issue_id.endswith(f"_{number}"))
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def _user_problem(nextcord: Any, err: Exception) -> str | None:
    """The Repairs issue for an error only the user can fix, else None."""
    if isinstance(err, nextcord.PrivilegedIntentsRequired):
        return ISSUE_INTENTS_MISSING
    if isinstance(err, nextcord.LoginFailure) or (
        isinstance(err, nextcord.ConnectionClosed)
        and err.code == _CLOSE_AUTHENTICATION_FAILED
    ):
        return ISSUE_TOKEN_REJECTED
    return None


def _tracked_ids(entry: ConfigEntry) -> set[str]:
    """The Discord user IDs of the players Gaming Status tracks. Players only
    change via the options flow, which reloads the entry and the bots."""
    try:
        players = json.loads(entry.options.get(OPT_PLAYERS) or "{}")
    except (TypeError, ValueError):
        return set()
    return {
        str(p["discord"])
        for p in players.values()
        if isinstance(p, dict) and p.get("discord")
    }


@callback
def async_start_bots(
    hass: HomeAssistant, entry: ConfigEntry, tokens: list[str]
) -> list[DiscordBot]:
    """Start one Discord gateway client per bot token. Each reports the
    presence of tracked players in every server it's in, so a player only
    needs to share a server with one of the bots."""
    try:
        import nextcord
    except Exception:
        _LOGGER.exception("Failed to setup Discord Bot")
        return []

    tracked_discord_ids = _tracked_ids(entry)
    # Shared by every bot: user id -> (monotonic time, last data sent).
    last_sent: dict[str, tuple[float, dict]] = {}

    def _dispatch(member):
        # Only tracked players have a sensor listening for their event;
        # firing one for every other member of every server the bots share
        # would just fill the recorder's events table with strangers'
        # usernames and avatars.
        user_id = str(member.id)
        if user_id not in tracked_discord_ids:
            return
        activity_name = None
        app_id = None
        for activity in member.activities:
            if activity.type == nextcord.ActivityType.playing:
                activity_name = activity.name
                app_id = (
                    str(activity.application_id)
                    if getattr(activity, "application_id", None)
                    else None
                )
                break

        # The account's own avatar, not .display_avatar, which prefers a
        # per-server one: a player in two servers the bots share would
        # otherwise flip between two pictures, depending on which server's
        # report came last.
        avatar = member.avatar or member.default_avatar
        data = {
            "user_id": user_id,
            "state": activity_name
            or ("Online" if str(member.status) != "offline" else "Offline"),
            "app_id": app_id,
            "avatar_url": str(avatar.with_size(1024).url) if avatar else None,
            # .name is the account's real, permanent username (e.g.
            # "player1account") -- unlike .display_name, which prefers a
            # per-server nickname the user set for themselves (e.g.
            # "Player1") and isn't a real account identity, the same
            # distinction Steam/Xbox/PSN's own gamertag fields are meant to
            # represent.
            "display_name": member.name,
        }
        now = time.monotonic()
        previous = last_sent.get(user_id)
        if (
            previous is not None
            and previous[1] == data
            and now - previous[0] < DUPLICATE_WINDOW_SECONDS
        ):
            return
        last_sent[user_id] = (now, data)
        hass.bus.async_fire(f"gaming_status_discord_{member.id}", data)

    # Only what a bot reads: guilds (bot.guilds), members (the member list
    # and member updates) and presences (status and activities).
    # Intents.default() also subscribed it to every message, typing,
    # reaction and voice event in every server it shares, all ignored -- and
    # the message cache it kept for them (1,000 messages) is turned off too.
    intents = nextcord.Intents.none()
    intents.guilds = True
    intents.members = True
    intents.presences = True

    def _new_client(bot: DiscordBot):
        client = nextcord.Client(intents=intents, max_messages=None)

        @client.event
        async def on_presence_update(_before, after):
            _dispatch(after)

        @client.event
        async def on_member_update(_before, after):
            _dispatch(after)

        @client.event
        async def on_ready():
            # Re-fires on every gateway reconnect, not just the first
            # connection -- this full sweep is how presence state gets
            # resynced after any outage, so it has to run every time,
            # not just once per HA start.
            _LOGGER.info(
                "Gaming Status Discord Bot %s of %s connected as %s",
                bot.number,
                len(tokens),
                client.user,
            )
            bot.failures = 0
            async_clear_issues(hass, bot.number)
            for guild in client.guilds:
                for member in guild.members:
                    _dispatch(member)

        return client

    async def _run(bot: DiscordBot, token: str) -> None:
        while True:
            problem = None
            try:
                # A new client each time: a closed one can't be started again.
                bot.client = _new_client(bot)
                await bot.client.start(token)
                reason = "the connection closed"
            except Exception as err:
                problem = _user_problem(nextcord, err)
                reason = str(err).rstrip(".") or type(err).__name__
            finally:
                await _close_client(bot)

            if problem:
                wait = USER_PROBLEM_RETRY_SECONDS
                # The bot may have had the other problem before.
                async_clear_issues(hass, bot.number)
                ir.async_create_issue(
                    hass,
                    DOMAIN,
                    f"{problem}_{bot.number}",
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=problem,
                    translation_placeholders={"number": str(bot.number)},
                    learn_more_url=_DEVELOPER_PORTAL_URL,
                )
            else:
                wait = RETRY_SECONDS[min(bot.failures, len(RETRY_SECONDS) - 1)]
            # One warning per outage, not one per attempt.
            _LOGGER.log(
                logging.DEBUG if bot.failures else logging.WARNING,
                "Gaming Status Discord Bot %s of %s stopped: %s. Trying again in %s s",
                bot.number,
                len(tokens),
                reason,
                wait,
            )
            bot.failures += 1
            await asyncio.sleep(wait)

    bots = []
    for number, token in enumerate(tokens, start=1):
        bot = DiscordBot(number)
        bot.task = entry.async_create_background_task(
            hass, _run(bot, token), f"gaming_status_discord_bot_{number}"
        )
        bots.append(bot)
    return bots


async def _close_client(bot: DiscordBot) -> None:
    client, bot.client = bot.client, None
    if client is None:
        return
    try:
        await asyncio.wait_for(client.close(), CLOSE_TIMEOUT_SECONDS)
    except Exception as err:
        _LOGGER.debug(
            "Gaming Status Discord Bot %s didn't close cleanly: %s", bot.number, err
        )


async def async_stop_bots(bots: list[DiscordBot]) -> None:
    """Stop every bot, connected or waiting to try again. Each task closes
    its own client as it's canceled."""
    tasks = [bot.task for bot in bots if bot.task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
