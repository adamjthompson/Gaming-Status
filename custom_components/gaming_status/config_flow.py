"""Config flow for Gaming Status."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import time

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url

from . import utils
from .const import (
    CONF_DISCORD_SERVER,
    CONF_DISCORD_SERVERS,
    CONF_DISCORD_TOKEN,
    CONF_DISCORD_TOKENS,
    CONF_PSN_NPSSO_OVERRIDE,
    CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE,
    CONF_STEAMGRIDDB_API_KEY,
    DEFAULT_ACHIEVEMENT_RECHECK_SECONDS,
    DEFAULT_AWAY_GRACE_PERIOD_SECONDS,
    DEFAULT_CACHE_MAX_DAYS,
    DEFAULT_CACHE_MAX_FILES,
    DEFAULT_ENABLE_ACHIEVEMENT_TRACKING,
    DEFAULT_ENABLE_LIBRARY_SCAN,
    DEFAULT_ENABLE_NATIVE_RATINGS,
    DEFAULT_EXTRACT_COLOR,
    DEFAULT_GAME_TRANSITION_GRACE_SECONDS,
    DEFAULT_GRACE_PERIOD_SECONDS,
    DEFAULT_LIBRARY_SCAN_INTERVAL_HOURS,
    DEFAULT_MIN_SESSION_DURATION,
    DEFAULT_RESET_HISTORY,
    DEFAULT_RESTRICT_HISTORY_EDITS,
    DEFAULT_SAME_GAME_PREFIX_WORDS,
    DEFAULT_USE_CACHE,
    DOMAIN,
    ENDPOINT_TYPE_DISCORD,
    ENDPOINT_TYPE_DISCORD_WEBHOOK,
    ENDPOINT_TYPE_LABELS,
    ENDPOINT_TYPE_MOBILE_APP,
    ENDPOINT_TYPE_SMS,
    ENDPOINT_TYPES,
    EP_EDIT_SESSION_MESSAGES,
    EP_EDIT_TIMESTAMP,
    EP_WEBHOOK_AVATAR_URL,
    EP_WEBHOOK_URL,
    EP_WEBHOOK_USERNAME,
    MAX_LIBRARY_SCAN_INTERVAL_HOURS,
    MENU_ACHIEVEMENTS_RATINGS,
    MENU_ADVANCED,
    MENU_CUSTOM_ARTWORK,
    MENU_GLOBAL_SETTINGS,
    MENU_MANAGE_PLAYERS,
    MENU_NOTIFICATIONS,
    MENU_OVERRIDES,
    MENU_PARENTAL,
    MENU_PUBLIC_PAGE,
    MENU_SHARED_PLAYERS,
    MIN_ACHIEVEMENT_RECHECK_SECONDS,
    MIN_LIBRARY_SCAN_INTERVAL_HOURS,
    NINTENDO_SENSOR_PREFIX,
    OPT_ACHIEVEMENT_RECHECK_SECONDS,
    OPT_AWAY_GRACE_PERIOD,
    OPT_CACHE_MAX_DAYS,
    OPT_CACHE_MAX_FILES,
    OPT_CUSTOM_COLORS,
    OPT_CUSTOM_GRID,
    OPT_CUSTOM_HERO,
    OPT_CUSTOM_ICON,
    OPT_CUSTOM_LOGO,
    OPT_DISCORD_COLORS,
    OPT_ENABLE_ACHIEVEMENT_TRACKING,
    OPT_ENABLE_LIBRARY_SCAN,
    OPT_ENABLE_NATIVE_RATINGS,
    OPT_ENDPOINTS,
    OPT_EXTRACT_COLOR,
    OPT_GLOBAL_EXCLUSIONS,
    OPT_GRACE_PERIOD,
    OPT_LIBRARY_SCAN_INTERVAL_HOURS,
    OPT_MIN_SESSION,
    OPT_NOTIFY_ARTWORK,
    OPT_PARENTAL,
    OPT_PLAY_RECAP,
    OPT_PLAY_TOGETHER_DESTINATIONS,
    OPT_PLAYERS,
    OPT_RATING_OVERRIDES,
    OPT_RESET_HISTORY,
    OPT_RESTRICT_HISTORY_EDITS,
    OPT_SAME_GAME_PREFIX_WORDS,
    OPT_TITLE_CLEANUPS,
    OPT_TITLE_OVERRIDES,
    OPT_TRANSITION_GRACE,
    OPT_USE_CACHE,
    OPT_WEEKLY_REPORT,
    PLAYER_EPIC_ACCOUNT_ID,
    PLAYER_GOG_USERNAME,
    PLAYER_PC_OVER_XBOX,
    PLAYER_PLATFORMS,
    RATING_OVERRIDE_CODES,
    RATING_THRESHOLD_OPTIONS,
)
from .device import gsa_sources, safe_owner_slug
from .discord_webhook import is_valid_webhook_url, username_error, validate_webhook
from .settings import (
    LIBRARY_PLATFORMS,
    discord_data,
    discord_server_ids,
    discord_tokens,
    player_has_platform_source,
)

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_json(raw: str, fallback):
    try:
        return json.loads(raw) if raw else fallback
    except (json.JSONDecodeError, TypeError):
        return fallback


def _dump_json(obj) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False)


_DISCORD_MEMBERS_CACHE: dict = {}
DISCORD_MEMBERS_CACHE_SECONDS = 60

# Notification types whose notify service needs a Target ID: the channel ID
# for Discord Bot, the phone number for SMS.
_TARGET_ID_TYPES = (ENDPOINT_TYPE_DISCORD, ENDPOINT_TYPE_SMS)
# A Discord Webhook endpoint's own settings.
_WEBHOOK_KEYS = (
    EP_WEBHOOK_URL,
    EP_WEBHOOK_USERNAME,
    EP_WEBHOOK_AVATAR_URL,
    EP_EDIT_SESSION_MESSAGES,
    EP_EDIT_TIMESTAMP,
)


async def _fetch_discord_members(hass, token: str, server_id: str) -> list | None:
    """One server's members, as (user id, display name), seen with one bot
    token. None when that bot can't list them (not in the server, a bad
    token, or Discord unreachable)."""
    if not token or not server_id:
        return None
    # Discord server IDs are always numeric; anything else would just be
    # spliced into the request path.
    server_id = str(server_id)
    if not server_id.isdigit():
        return None

    # Short-lived cache -- this is called on every render of any step that
    # shows the Discord member dropdown, so navigating back and forth
    # within one options-flow session shouldn't re-hit Discord's API each
    # time. Short enough that a just-added member still shows up quickly.
    # Keyed on a hash so bot tokens don't linger in memory until restart.
    cache_key = (hashlib.sha256(token.encode()).hexdigest(), server_id)
    cached = _DISCORD_MEMBERS_CACHE.get(cache_key)
    if cached is not None and time.time() - cached[0] < DISCORD_MEMBERS_CACHE_SECONDS:
        return cached[1]

    url = f"https://discord.com/api/v10/guilds/{server_id}/members?limit=1000"
    headers = {"Authorization": f"Bot {token}"}
    try:
        session = async_get_clientsession(hass)
        async with session.get(url, headers=headers, timeout=10) as resp:
            if resp.status == 200:
                data = await resp.json()
                members = []
                for m in data:
                    user = m.get("user", {})
                    if not user.get("bot"):
                        display = (
                            m.get("nick")
                            or user.get("global_name")
                            or user.get("username")
                        )
                        members.append((user.get("id"), display))
                members = sorted(members, key=lambda x: x[1].lower())
                _DISCORD_MEMBERS_CACHE[cache_key] = (time.time(), members)
                return members
    except Exception as e:
        _LOGGER.error(f"Error fetching Discord members: {e}")
    return None


async def _fetch_all_discord_members(hass, tokens, server_ids) -> list:
    """Members of every listed server, for the player screen's Discord
    dropdown. Tokens and server IDs aren't paired: each server is listed
    with the first token whose bot is in it, since one bot can be in many
    servers. A member of several servers is listed once."""
    members: dict[str, str] = {}
    for server_id in server_ids:
        for token in tokens:
            found = await _fetch_discord_members(hass, token, server_id)
            if found is not None:
                for user_id, display in found:
                    members.setdefault(user_id, display)
                break
    return sorted(members.items(), key=lambda x: (x[1] or "").lower())


async def _async_validate_discord_token(hass, token: str) -> str | None:
    """Checks a newly entered bot token with Discord, so a mistyped one is
    caught on save instead of only showing up as a bot that never connects.
    Returns a form error key, or None. A network failure doesn't block
    saving: that says nothing about the token itself."""
    headers = {"Authorization": f"Bot {token}"}
    try:
        session = async_get_clientsession(hass)
        async with session.get(
            "https://discord.com/api/v10/users/@me", headers=headers, timeout=10
        ) as resp:
            if resp.status == 401:
                return "invalid_discord_token"
    except Exception as err:
        _LOGGER.debug("Gaming Status: couldn't verify a Discord bot token: %s", err)
    return None


async def _async_discord_bot_in_server(hass, tokens, server_id: str) -> bool | None:
    """Whether any of these bots is in the server: True, False when Discord
    answers that none is, or None when that couldn't be checked (Discord
    unreachable or rate limiting), which mustn't block saving."""
    session = async_get_clientsession(hass)
    unchecked = False
    for token in tokens:
        try:
            async with session.get(
                f"https://discord.com/api/v10/guilds/{server_id}",
                headers={"Authorization": f"Bot {token}"},
                timeout=10,
            ) as resp:
                if resp.status == 200:
                    return True
                # 403: this bot isn't in the server; 404: no such server
                # (or, to a bot, one it can't see); 401: a bad token.
                if resp.status not in (401, 403, 404):
                    unchecked = True
        except Exception as err:
            _LOGGER.debug("Gaming Status: couldn't check Discord server: %s", err)
            unchecked = True
    return None if unchecked else False


def _players(options: dict) -> dict:
    data = _load_json(options.get(OPT_PLAYERS, ""), {})
    # Sort players alphabetically by their name (the dictionary key)
    return dict(sorted(data.items(), key=lambda item: str(item[0]).lower()))


def _endpoints(options: dict) -> dict:
    data = _load_json(options.get(OPT_ENDPOINTS, ""), {})
    # Sort endpoints alphabetically by their displayed "name" value
    return dict(
        sorted(data.items(), key=lambda item: str(item[1].get("name", "")).lower())
    )


def _weekly_report(options: dict) -> dict:
    return _load_json(options.get(OPT_WEEKLY_REPORT, ""), {})


def _play_recap(options: dict) -> dict:
    return _load_json(options.get(OPT_PLAY_RECAP, ""), {})


def _parental(options: dict) -> dict:
    data = _load_json(options.get(OPT_PARENTAL, ""), {})
    # Sort parental rules alphabetically by the player's name
    return dict(sorted(data.items(), key=lambda item: str(item[0]).lower()))


def _safe_id(name: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", name.lower())


def _custom_duplicates_gsa(user_input: dict) -> bool:
    """A player's platform sensors are unique per source entity, so the same
    entity can't back both the Custom and Gaming Status Agent slots."""
    custom = str(user_input.get("custom") or "").strip()
    return bool(custom) and custom in gsa_sources(user_input.get("gsa"))


def _gsa_slot_value(value):
    """What the "gsa" slot stores: nothing for no sensors, a plain string
    for one (the format every config used before several were allowed, so
    single-sensor players keep exactly the same stored data), a list for
    two or more."""
    sources = gsa_sources(value)
    if not sources:
        return None
    return sources[0] if len(sources) == 1 else sources


# ---------------------------------------------------------------------------
# Initial config flow
# ---------------------------------------------------------------------------


class GamingStatusConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 4
    # 4.2: public page private link required by default (see async_migrate_entry).
    # A minor bump, so an older release can still load the entry.
    MINOR_VERSION = 3

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        # --- SMART DEFAULT LOGIC ---
        smart_cache_default = DEFAULT_USE_CACHE
        try:
            public_url = get_url(self.hass, prefer_external=True, allow_internal=False)
            if public_url and public_url.startswith("https"):
                smart_cache_default = True
            else:
                smart_cache_default = False
        except NoURLAvailableError:
            smart_cache_default = False

        # Start with an empty list so Discord, Gaming Status Agent, and Playnite are unchecked by default
        smart_platforms = []
        if self.hass.config_entries.async_entries("steam_online"):
            smart_platforms.append("steam")
        if self.hass.config_entries.async_entries("xbox"):
            smart_platforms.append("xbox")
        if self.hass.config_entries.async_entries("playstation_network"):
            smart_platforms.append("playstation")
        if _nintendo_sensors_exist(self.hass):
            smart_platforms.append("nintendo")

        if user_input is not None:
            self._temp_user_input = user_input

            # If they checked Discord, route them to the dedicated Discord Setup Screen
            from .const import OPT_ENABLED_PLATFORMS

            if "discord" in user_input.get(OPT_ENABLED_PLATFORMS, []):
                return await self.async_step_discord_setup()

            # If no Discord, proceed to First Player setup
            return await self.async_step_first_player()

        from .const import (
            OPT_ENABLE_NOTIFICATIONS,
            OPT_ENABLE_PARENTAL,
            OPT_ENABLED_PLATFORMS,
        )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        OPT_ENABLED_PLATFORMS, default=smart_platforms
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=_PLATFORM_CHOICES,
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Optional(OPT_ENABLE_NOTIFICATIONS, default=False): bool,
                    vol.Optional(OPT_ENABLE_PARENTAL, default=False): bool,
                    vol.Optional(
                        CONF_STEAMGRIDDB_API_KEY, default=""
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                    vol.Optional(OPT_USE_CACHE, default=smart_cache_default): bool,
                }
            ),
            description_placeholders={
                "api_url": "https://www.steamgriddb.com/profile/api"
            },
        )

    async def async_step_discord_setup(self, user_input=None):
        if user_input is not None:
            self._temp_user_input.update(user_input)
            return await self.async_step_first_player()

        return self.async_show_form(
            step_id="discord_setup",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_DISCORD_TOKEN, default=""): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                    vol.Optional(CONF_DISCORD_SERVER, default=""): str,
                }
            ),
        )

    async def async_step_first_player(self, user_input=None):
        """Force the user to create their first player before finishing the install."""
        errors = {}

        if user_input is not None:
            name = user_input.get("player_name", "").strip()
            if not name:
                errors["player_name"] = "name_required"
            elif _custom_duplicates_gsa(user_input):
                errors["custom"] = "custom_duplicates_gsa"
            elif (
                epic_result := await _async_validate_epic_account(
                    self.hass, user_input.get(PLAYER_EPIC_ACCOUNT_ID)
                )
            )[1]:
                errors[PLAYER_EPIC_ACCOUNT_ID] = epic_result[1]
            elif (
                gog_result := await _async_validate_gog_account(
                    self.hass, user_input.get(PLAYER_GOG_USERNAME)
                )
            )[1]:
                errors[PLAYER_GOG_USERNAME] = gog_result[1]
            else:
                player_data = {}
                platforms = [
                    "steam",
                    "xbox",
                    "playstation",
                    "nintendo",
                    "discord",
                    "playnite",
                    "gsa",
                    "custom",
                ]
                for platform in platforms:
                    val = user_input.get(platform)
                    if platform == "gsa":
                        if (gsa_val := _gsa_slot_value(val)) is not None:
                            player_data[platform] = gsa_val
                    elif val is not None:
                        val = str(val).strip()
                        if val and val.lower() != "none":
                            player_data[platform] = val
                if epic_result[0]:
                    player_data[PLAYER_EPIC_ACCOUNT_ID] = epic_result[0]
                if gog_result[0]:
                    player_data[PLAYER_GOG_USERNAME] = gog_result[0]

                from .const import OPT_PLAYERS

                self._temp_user_input[OPT_PLAYERS] = json.dumps({name: player_data})
                return self._create_entry_from_temp()

        from .const import OPT_ENABLED_PLATFORMS

        enabled_platforms = self._temp_user_input.get(OPT_ENABLED_PLATFORMS, [])
        schema = {vol.Required("player_name", default="Player 1"): str}

        def _get_filtered_selector(
            integration: str,
            suffix: str | tuple | None = None,
            domain: str = "sensor",
            prefix: str | None = None,
            multiple: bool = False,
        ):
            options = []
            try:
                registry = er.async_get(self.hass)
                tk_match = suffix.lstrip("_") if suffix else None
                for entry in registry.entities.values():
                    if entry.domain == domain and entry.platform == integration:
                        if suffix:
                            if (
                                not entry.entity_id.endswith(suffix)
                                and getattr(entry, "translation_key", None) != tk_match
                            ):
                                continue
                        if prefix and not entry.entity_id.split(".")[1].startswith(
                            prefix
                        ):
                            continue
                        options.append(entry.entity_id)
                if (suffix or prefix) and not options:
                    for entry in registry.entities.values():
                        if entry.domain == domain and entry.platform == integration:
                            options.append(entry.entity_id)
            except Exception:
                pass
            if multiple:
                return _entity_multi_dropdown(options)
            return _entity_dropdown(options)

        if "steam" in enabled_platforms:
            schema[vol.Optional("steam")] = _get_filtered_selector(
                "steam_online", prefix="steam_"
            )
        if "xbox" in enabled_platforms:
            schema[vol.Optional("xbox")] = _get_filtered_selector("xbox", "_status")
        if "playstation" in enabled_platforms:
            schema[vol.Optional("playstation")] = _get_filtered_selector(
                "playstation_network", "_now_playing"
            )
        if "nintendo" in enabled_platforms:
            schema[vol.Optional("nintendo")] = _get_filtered_selector(
                "mqtt", prefix=NINTENDO_SENSOR_PREFIX
            )
        if "epic" in enabled_platforms:
            schema[vol.Optional(PLAYER_EPIC_ACCOUNT_ID)] = str
        if "gog" in enabled_platforms:
            schema[vol.Optional(PLAYER_GOG_USERNAME)] = str
        if "discord" in enabled_platforms:
            dc_options = [selector.SelectOptionDict(value="none", label="None")]
            members = await _fetch_all_discord_members(
                self.hass,
                discord_tokens(self._temp_user_input),
                discord_server_ids(self._temp_user_input),
            )
            for m in members:
                dc_options.append(
                    selector.SelectOptionDict(value=m[0], label=f"{m[1]} ({m[0]})")
                )

            schema[vol.Optional("discord")] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=dc_options,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    custom_value=True,
                )
            )
        if "playnite" in enabled_platforms:
            schema[vol.Optional("playnite")] = _get_filtered_selector(
                "mqtt", domain="binary_sensor"
            )
        if "gsa" in enabled_platforms:
            schema[vol.Optional("gsa")] = _get_filtered_selector(
                "mqtt", prefix="gsa_", multiple=True
            )
        if "custom" in enabled_platforms:
            schema[vol.Optional("custom")] = _entity_dropdown(
                _custom_sensor_options(self.hass)
            )

        return self.async_show_form(
            step_id="first_player", data_schema=vol.Schema(schema), errors=errors
        )

    def _create_entry_from_temp(self):
        user_input = getattr(self, "_temp_user_input", {})

        api_key = user_input.get(CONF_STEAMGRIDDB_API_KEY, "").strip()

        from .const import (
            OPT_ENABLE_NOTIFICATIONS,
            OPT_ENABLE_PARENTAL,
            OPT_ENABLED_PLATFORMS,
            OPT_PLAYERS,
        )

        use_cache = user_input.get(OPT_USE_CACHE, DEFAULT_USE_CACHE)
        enabled_platforms = user_input.get(OPT_ENABLED_PLATFORMS, [])
        enable_notifications = user_input.get(OPT_ENABLE_NOTIFICATIONS, False)
        enable_parental = user_input.get(OPT_ENABLE_PARENTAL, False)
        players = user_input.get(OPT_PLAYERS, "{}")

        return self.async_create_entry(
            title="Gaming Status",
            data={
                CONF_STEAMGRIDDB_API_KEY: api_key,
                **discord_data(
                    discord_tokens(user_input), discord_server_ids(user_input)
                ),
            },
            options={
                OPT_USE_CACHE: use_cache,
                OPT_ENABLED_PLATFORMS: enabled_platforms,
                OPT_ENABLE_NOTIFICATIONS: enable_notifications,
                OPT_ENABLE_PARENTAL: enable_parental,
                OPT_PLAYERS: players,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return GamingStatusOptionsFlow(config_entry)


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------


async def _async_validate_psn_npsso(hass, npsso):
    """Signs in to PSN with a newly entered NPSSO override, so a bad cookie
    is caught on save instead of only surfacing (as a Repairs issue) on a
    later PSN call -- which never comes while the official
    playstation_network integration supplies its own NPSSO, since the
    override is only a fallback. Returns a form error key, or None.
    A network/rate-limit failure doesn't block saving: that says nothing
    about the cookie itself."""
    from .platform_exceptions import ApiError, AuthError
    from .psn_client import PsnClient
    from .rate_limiter import RateLimiter

    client = PsnClient(
        async_get_clientsession(hass), npsso, RateLimiter(5, 1, name="psn_validate")
    )
    try:
        await client._async_ensure_session()
    except AuthError:
        return "invalid_npsso"
    except ApiError as err:
        _LOGGER.debug("Gaming Status: couldn't verify the NPSSO override: %s", err)
    return None


async def _async_validate_epic_account(hass, raw):
    """Parse (profile link or bare ID) and check a newly entered Epic account.

    Returns (account_id, error_key). An empty value is (None, None) -- the
    field is optional. A private profile or unknown account blocks saving,
    since nothing would ever work for it; a network/rate-limit failure
    doesn't, as it says nothing about the account itself."""
    from .platform_exceptions import ApiError, EpicProfilePrivateError, NotFoundError

    raw = str(raw or "").strip()
    if not raw:
        return None, None
    account_id = utils.parse_epic_account_id(raw)
    if not account_id:
        return None, "invalid_epic_account_id"
    try:
        await utils._get_epic_client(hass).async_get_profile(account_id)
    except EpicProfilePrivateError:
        return account_id, "epic_profile_private"
    except NotFoundError:
        return account_id, "epic_account_not_found"
    except ApiError as err:
        _LOGGER.debug("Gaming Status: couldn't verify the Epic account: %s", err)
    return account_id, None


async def _async_validate_gog_account(hass, raw):
    """Parse (profile link or bare username) and check a newly entered GOG
    profile.

    Returns (username, error_key), the username as GOG spells it. An empty
    value is (None, None) -- the field is optional. A private profile or
    games list, or an unknown username, blocks saving, since nothing would
    ever work for it; a network/rate-limit failure doesn't, as it says
    nothing about the profile itself."""
    from .platform_exceptions import ApiError, GogProfilePrivateError, NotFoundError

    raw = str(raw or "").strip()
    if not raw:
        return None, None
    username = utils.parse_gog_username(raw)
    if not username:
        return None, "invalid_gog_username"
    try:
        profile = await utils._get_gog_client(hass).async_get_profile(username)
    except GogProfilePrivateError:
        return username, "gog_profile_private"
    except NotFoundError:
        return username, "gog_profile_not_found"
    except ApiError as err:
        _LOGGER.debug("Gaming Status: couldn't verify the GOG profile: %s", err)
        return username, None
    if not profile["games_public"]:
        return profile["username"], "gog_profile_private"
    return profile["username"], None


def _entity_dropdown(options, current_val: str = ""):
    """The one picker used for every sensor slot (Steam, Xbox, PlayStation,
    Gaming Status Agent, Playnite, Custom), so they all look alike -- label
    inside the field -- whether or not any matching entities exist (HA's
    entity picker renders its label as a heading above the field instead).
    custom_value lets an entity ID that isn't listed be typed in; "none"
    clears the slot."""
    values = set(options)
    if current_val and current_val.lower() != "none":
        values.add(current_val)
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=["none", *sorted(values)],
            mode=selector.SelectSelectorMode.DROPDOWN,
            custom_value=True,
        )
    )


def _entity_multi_dropdown(options, current_vals=None):
    """_entity_dropdown for a slot that takes several sensors (Gaming Status
    Agent: one per computer). No "none" entry: removing every sensor
    clears the slot."""
    values = set(options) | set(gsa_sources(current_vals))
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=sorted(values),
            mode=selector.SelectSelectorMode.DROPDOWN,
            custom_value=True,
            multiple=True,
        )
    )


def _nintendo_sensors_exist(hass) -> bool:
    """Whether the Gaming Status Nintendo app has published any friend
    sensors, so first-time setup can tick Nintendo for the user."""
    try:
        return any(
            entry.domain == "sensor"
            and entry.platform == "mqtt"
            and entry.entity_id.split(".", 1)[1].startswith(NINTENDO_SENSOR_PREFIX)
            for entry in er.async_get(hass).entities.values()
        )
    except Exception:
        return False


def _custom_sensor_options(hass) -> list[str]:
    """Every sensor except Gaming Status's own -- the Custom slot accepts
    any sensor whose state is the game title (or on/off)."""
    return [
        entity_id
        for entity_id in hass.states.async_entity_ids("sensor")
        if not entity_id.startswith("sensor.gaming_status_")
    ]


_PLATFORM_CHOICES = [
    selector.SelectOptionDict(value="steam", label="Steam"),
    selector.SelectOptionDict(value="xbox", label="Xbox"),
    selector.SelectOptionDict(value="playstation", label="PlayStation"),
    selector.SelectOptionDict(value="nintendo", label="Nintendo"),
    selector.SelectOptionDict(value="epic", label="Epic Games"),
    selector.SelectOptionDict(value="ubisoft", label="Ubisoft"),
    selector.SelectOptionDict(value="gog", label="GOG"),
    selector.SelectOptionDict(value="discord", label="Discord"),
    selector.SelectOptionDict(value="gsa", label="Gaming Status Agent"),
    selector.SelectOptionDict(value="custom", label="Custom"),
    selector.SelectOptionDict(value="playnite", label="Playnite"),
]


class GamingStatusOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry
        # A deep copy: editing a nested value (a list of platforms, say) in
        # place must not change the live options before they're saved.
        self._options: dict = copy.deepcopy(dict(config_entry.options))
        self._editing_player: str | None = None
        # A friend's player's settings key (shared_players.player_key).
        self._editing_shared: str | None = None
        self._editing_endpoint: str | None = None
        # (endpoint id, endpoint dict) waiting on the Discord Webhook step.
        self._pending_endpoint: tuple[str, dict] | None = None
        self._discord_members = []

    async def async_step_init(self, user_input=None):
        if not self._discord_members:
            self._discord_members = await _fetch_all_discord_members(
                self.hass,
                discord_tokens(self._config_entry.data),
                discord_server_ids(self._config_entry.data),
            )

        # Every menu is always listed; features that can be switched off
        # (Notifications & Reporting, Parental Controls, Public Page) carry
        # their own on/off toggle inside their menu instead of a separate
        # switch under Global Settings that hides/shows the menu.
        menu_options = [MENU_MANAGE_PLAYERS, MENU_NOTIFICATIONS, MENU_PARENTAL]

        menu_options.extend(
            [
                MENU_CUSTOM_ARTWORK,
                MENU_OVERRIDES,
                MENU_ACHIEVEMENTS_RATINGS,
                MENU_PUBLIC_PAGE,
                MENU_ADVANCED,
                MENU_GLOBAL_SETTINGS,
            ]
        )
        # Friends' players, shared through Gaming Status Server: only once
        # there are some (or settings kept for some).
        from .shared_players import get_shared

        shared = get_shared(self.hass)
        if shared is not None and shared.known_players():
            menu_options.insert(1, MENU_SHARED_PLAYERS)

        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
        )

    # -----------------------------------------------------------------------
    # Global settings
    # -----------------------------------------------------------------------

    async def async_step_global_settings(self, user_input=None):
        from .const import (
            DEFAULT_ENABLE_PS3_TRACKING,
            DEFAULT_ENABLED_PLATFORMS,
            DEFAULT_MASTER_HANDOFF_GRACE_SECONDS,
            DEFAULT_POST_SESSION_SUPPRESSION_SECONDS,
            DEFAULT_REMOVE_DISABLED_SENSORS,
            DEFAULT_SESSION_START_CONFIRM_SECONDS,
            DEFAULT_USE_CACHE,
            DEFAULT_XBOX_GHOST_SESSION_CHECK,
            DEFAULT_XBOX_SESSION_START_CONFIRM_SECONDS,
            OPT_ENABLE_PS3_TRACKING,
            OPT_ENABLED_PLATFORMS,
            OPT_MASTER_HANDOFF_GRACE,
            OPT_POST_SESSION_SUPPRESSION,
            OPT_REMOVE_DISABLED_SENSORS,
            OPT_SESSION_START_CONFIRM,
            OPT_USE_CACHE,
            OPT_XBOX_GHOST_SESSION_CHECK,
            OPT_XBOX_SESSION_START_CONFIRM,
        )

        opts = self._options

        if user_input is not None:
            opts[OPT_ENABLED_PLATFORMS] = user_input.get(
                OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS
            )
            opts[OPT_USE_CACHE] = user_input.get(OPT_USE_CACHE, DEFAULT_USE_CACHE)
            # Field is only in the form (and thus in user_input) when caching
            # is enabled -- see the conditional schema entry below. Leave the
            # stored preference alone otherwise, rather than stomping it to
            # False, so it comes back as-is if caching is re-enabled later.
            if opts[OPT_USE_CACHE]:
                opts[OPT_EXTRACT_COLOR] = user_input.get(
                    OPT_EXTRACT_COLOR, DEFAULT_EXTRACT_COLOR
                )
            opts[OPT_CACHE_MAX_FILES] = user_input.get(
                OPT_CACHE_MAX_FILES, DEFAULT_CACHE_MAX_FILES
            )
            opts[OPT_CACHE_MAX_DAYS] = user_input.get(
                OPT_CACHE_MAX_DAYS, DEFAULT_CACHE_MAX_DAYS
            )
            opts[OPT_GRACE_PERIOD] = user_input.get(
                OPT_GRACE_PERIOD, DEFAULT_GRACE_PERIOD_SECONDS
            )
            opts[OPT_AWAY_GRACE_PERIOD] = user_input.get(
                OPT_AWAY_GRACE_PERIOD, DEFAULT_AWAY_GRACE_PERIOD_SECONDS
            )
            opts[OPT_TRANSITION_GRACE] = user_input.get(
                OPT_TRANSITION_GRACE, DEFAULT_GAME_TRANSITION_GRACE_SECONDS
            )
            opts[OPT_MIN_SESSION] = user_input.get(
                OPT_MIN_SESSION, DEFAULT_MIN_SESSION_DURATION
            )
            opts[OPT_MASTER_HANDOFF_GRACE] = user_input.get(
                OPT_MASTER_HANDOFF_GRACE, DEFAULT_MASTER_HANDOFF_GRACE_SECONDS
            )
            opts[OPT_SESSION_START_CONFIRM] = user_input.get(
                OPT_SESSION_START_CONFIRM, DEFAULT_SESSION_START_CONFIRM_SECONDS
            )
            # Xbox-only, so only in the form while Xbox was already tracked.
            # Saved only when the form had them: a save that turns Xbox on
            # (or off) keeps the stored values instead of resetting them.
            for key in (OPT_XBOX_SESSION_START_CONFIRM, OPT_XBOX_GHOST_SESSION_CHECK):
                if key in user_input:
                    opts[key] = user_input[key]
            opts[OPT_POST_SESSION_SUPPRESSION] = user_input.get(
                OPT_POST_SESSION_SUPPRESSION, DEFAULT_POST_SESSION_SUPPRESSION_SECONDS
            )
            opts[OPT_RESET_HISTORY] = user_input.get(
                OPT_RESET_HISTORY, DEFAULT_RESET_HISTORY
            )
            opts[OPT_REMOVE_DISABLED_SENSORS] = user_input.get(
                OPT_REMOVE_DISABLED_SENSORS, DEFAULT_REMOVE_DISABLED_SENSORS
            )
            if "playstation" in opts[OPT_ENABLED_PLATFORMS]:
                opts[OPT_ENABLE_PS3_TRACKING] = user_input.get(
                    OPT_ENABLE_PS3_TRACKING, DEFAULT_ENABLE_PS3_TRACKING
                )

            self._options = opts
            return await self._update_and_return()

        # --- HARDWARE SAFETY NET ---
        is_pi = await utils.is_raspberry_pi(self.hass)

        dynamic_color_default = False if is_pi else DEFAULT_EXTRACT_COLOR

        global_schema = {
            vol.Optional(
                OPT_ENABLED_PLATFORMS,
                default=opts.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=_PLATFORM_CHOICES,
                    multiple=True,
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        }
        # Only meaningful once PlayStation itself is being tracked, so it's
        # only offered as an option directly below "Platforms to Track" when
        # "playstation" is already checked there.
        if "playstation" in opts.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS):
            global_schema[
                vol.Optional(
                    OPT_ENABLE_PS3_TRACKING,
                    default=opts.get(
                        OPT_ENABLE_PS3_TRACKING, DEFAULT_ENABLE_PS3_TRACKING
                    ),
                )
            ] = bool
        global_schema.update(
            {
                vol.Optional(
                    OPT_USE_CACHE, default=opts.get(OPT_USE_CACHE, DEFAULT_USE_CACHE)
                ): bool,
            }
        )
        # Only meaningful (and shown) once local caching is enabled -- it
        # samples pixels from a locally-cached image file, so it can't do
        # anything with caching off. Mirrors the PS3-tracking conditional
        # field above; keeps the stored preference in opts even while
        # hidden (see the save logic above), it just isn't offered here.
        if opts.get(OPT_USE_CACHE, DEFAULT_USE_CACHE):
            global_schema[
                vol.Optional(
                    OPT_EXTRACT_COLOR,
                    default=opts.get(OPT_EXTRACT_COLOR, dynamic_color_default),
                )
            ] = bool
        global_schema.update(
            {
                vol.Optional(
                    OPT_CACHE_MAX_FILES,
                    default=opts.get(OPT_CACHE_MAX_FILES, DEFAULT_CACHE_MAX_FILES),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_CACHE_MAX_DAYS,
                    default=opts.get(OPT_CACHE_MAX_DAYS, DEFAULT_CACHE_MAX_DAYS),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_GRACE_PERIOD,
                    default=opts.get(OPT_GRACE_PERIOD, DEFAULT_GRACE_PERIOD_SECONDS),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_AWAY_GRACE_PERIOD,
                    default=opts.get(
                        OPT_AWAY_GRACE_PERIOD, DEFAULT_AWAY_GRACE_PERIOD_SECONDS
                    ),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_TRANSITION_GRACE,
                    default=opts.get(
                        OPT_TRANSITION_GRACE, DEFAULT_GAME_TRANSITION_GRACE_SECONDS
                    ),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_MIN_SESSION,
                    default=opts.get(OPT_MIN_SESSION, DEFAULT_MIN_SESSION_DURATION),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_MASTER_HANDOFF_GRACE,
                    default=opts.get(
                        OPT_MASTER_HANDOFF_GRACE, DEFAULT_MASTER_HANDOFF_GRACE_SECONDS
                    ),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_SESSION_START_CONFIRM,
                    default=opts.get(
                        OPT_SESSION_START_CONFIRM,
                        DEFAULT_SESSION_START_CONFIRM_SECONDS,
                    ),
                ): vol.All(int, vol.Range(min=0)),
            }
        )
        # Xbox-only settings, offered right after the global confirmation
        # window they relate to, and only while Xbox is tracked.
        if "xbox" in opts.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS):
            global_schema[
                vol.Optional(
                    OPT_XBOX_SESSION_START_CONFIRM,
                    default=opts.get(
                        OPT_XBOX_SESSION_START_CONFIRM,
                        DEFAULT_XBOX_SESSION_START_CONFIRM_SECONDS,
                    ),
                )
            ] = vol.All(int, vol.Range(min=0))
            global_schema[
                vol.Optional(
                    OPT_XBOX_GHOST_SESSION_CHECK,
                    default=opts.get(
                        OPT_XBOX_GHOST_SESSION_CHECK, DEFAULT_XBOX_GHOST_SESSION_CHECK
                    ),
                )
            ] = bool
        global_schema.update(
            {
                vol.Optional(
                    OPT_POST_SESSION_SUPPRESSION,
                    default=opts.get(
                        OPT_POST_SESSION_SUPPRESSION,
                        DEFAULT_POST_SESSION_SUPPRESSION_SECONDS,
                    ),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    OPT_RESET_HISTORY,
                    default=opts.get(OPT_RESET_HISTORY, DEFAULT_RESET_HISTORY),
                ): bool,
                vol.Optional(
                    OPT_REMOVE_DISABLED_SENSORS,
                    default=opts.get(
                        OPT_REMOVE_DISABLED_SENSORS, DEFAULT_REMOVE_DISABLED_SENSORS
                    ),
                ): bool,
            }
        )

        return self.async_show_form(
            step_id=MENU_GLOBAL_SETTINGS,
            data_schema=vol.Schema(global_schema),
        )

    # -----------------------------------------------------------------------
    # Player management
    # -----------------------------------------------------------------------

    async def async_step_manage_players(self, user_input=None):
        players = _players(self._options)
        player_names = list(players.keys())

        if user_input is not None:
            selection = user_input.get("player_choice")
            if selection == "__add_new__":
                self._editing_player = None
                return await self.async_step_add_player()
            if selection in players:
                self._editing_player = selection
                return await self.async_step_edit_player()
            return await self.async_step_init()

        choices = [selector.SelectOptionDict(value=p, label=p) for p in player_names]
        choices.insert(
            0, selector.SelectOptionDict(value="__add_new__", label="➕ Add New Player")
        )

        return self.async_show_form(
            step_id=MENU_MANAGE_PLAYERS,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "player_choice", default="__add_new__"
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=choices, mode=selector.SelectSelectorMode.DROPDOWN
                        )
                    ),
                }
            ),
            description_placeholders={
                "player_count_text": f"You have {len(player_names)} player(s) configured."
                if player_names
                else "You currently have 0 players configured.",
            },
        )

    async def async_step_shared_players(self, user_input=None):
        """Friends' players, shared through Gaming Status Server: pick one to
        choose its notifications."""
        from .shared_players import get_shared

        shared = get_shared(self.hass)
        known = shared.known_players() if shared else {}
        if not known:
            return await self.async_step_init()
        if user_input is not None:
            choice = user_input.get("shared_player")
            if choice in known:
                self._editing_shared = choice
                return await self.async_step_shared_player()
            return await self.async_step_init()

        choices = [
            selector.SelectOptionDict(value=k, label=name) for k, name in known.items()
        ]
        return self.async_show_form(
            step_id=MENU_SHARED_PLAYERS,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "shared_player", default=choices[0]["value"]
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=choices, mode=selector.SelectSelectorMode.DROPDOWN
                        )
                    ),
                }
            ),
        )

    async def async_step_shared_player(self, user_input=None):
        """A friend's player's notifications: the same choices as a
        household player's. Kept apart from the household's players (by
        shared_players.py), so saving them doesn't reload Gaming Status."""
        from .const import OPT_ENABLE_NOTIFICATIONS
        from .shared_players import INCLUDE_FRIEND_NAME, NOTIFY_FIELDS, get_shared

        shared = get_shared(self.hass)
        key = self._editing_shared
        known = shared.known_players() if shared else {}
        if shared is None or key not in known:
            return await self.async_step_init()
        name = known[key]
        existing = shared.settings(key)

        endpoint_options = [
            selector.SelectOptionDict(value=k, label=v["name"])
            for k, v in _endpoints(self._options).items()
        ]
        enabled = self._options.get(OPT_ENABLE_NOTIFICATIONS, False) and bool(
            endpoint_options
        )

        if user_input is not None:
            if enabled:
                values: dict = {f: user_input.get(f, []) for f in NOTIFY_FIELDS}
                values[INCLUDE_FRIEND_NAME] = bool(
                    user_input.get(INCLUDE_FRIEND_NAME, False)
                )
                shared.set_settings(key, name, values)
            self._editing_shared = None
            return await self.async_step_init()

        schema = {}
        if enabled:
            for field in NOTIFY_FIELDS:
                schema[vol.Optional(field, default=existing.get(field, []))] = (
                    selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=endpoint_options,
                            multiple=True,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                )
            schema[
                vol.Optional(
                    INCLUDE_FRIEND_NAME,
                    default=bool(existing.get(INCLUDE_FRIEND_NAME, False)),
                )
            ] = selector.BooleanSelector()
        return self.async_show_form(
            step_id="shared_player",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "player_name": name,
                "note": ""
                if enabled
                else "\n\n**Notifications are off, or there's nowhere to send "
                "them yet.** Turn them on and add a destination under "
                "Notifications & Reporting first.",
            },
        )

    async def async_step_add_player(self, user_input=None):
        errors = {}

        if user_input is not None:
            name = user_input.get("player_name", "").strip()
            if not name:
                errors["player_name"] = "name_required"
            else:
                players = _players(self._options)
                slug = safe_owner_slug(name)
                if name in players or any(safe_owner_slug(p) == slug for p in players):
                    errors["player_name"] = "name_exists"
                elif _custom_duplicates_gsa(user_input):
                    errors["custom"] = "custom_duplicates_gsa"
                else:
                    epic_id, epic_error = await _async_validate_epic_account(
                        self.hass, user_input.get(PLAYER_EPIC_ACCOUNT_ID)
                    )
                    gog_name, gog_error = await _async_validate_gog_account(
                        self.hass, user_input.get(PLAYER_GOG_USERNAME)
                    )
                    if epic_error:
                        errors[PLAYER_EPIC_ACCOUNT_ID] = epic_error
                    if gog_error:
                        errors[PLAYER_GOG_USERNAME] = gog_error
                    if not errors:
                        data = self._player_data_from_input(user_input)
                        if epic_id:
                            data[PLAYER_EPIC_ACCOUNT_ID] = epic_id
                        if gog_name:
                            data[PLAYER_GOG_USERNAME] = gog_name
                        players[name] = data
                        self._options[OPT_PLAYERS] = _dump_json(players)
                        self._editing_player = name
                        return await self.async_step_player_details()

        return self.async_show_form(
            step_id="add_player",
            data_schema=self._player_schema(is_new=True),
            errors=errors,
        )

    async def async_step_edit_player(self, user_input=None):
        players = _players(self._options)
        name = self._editing_player or ""
        existing = players.get(name, {})
        errors = {}

        if (
            user_input is not None
            and not user_input.get("delete_player")
            and _custom_duplicates_gsa(user_input)
        ):
            errors["custom"] = "custom_duplicates_gsa"
            user_input = None

        epic_id = None
        gog_name = None
        if user_input is not None and not user_input.get("delete_player"):
            epic_id, epic_error = await _async_validate_epic_account(
                self.hass, user_input.get(PLAYER_EPIC_ACCOUNT_ID)
            )
            gog_name, gog_error = await _async_validate_gog_account(
                self.hass, user_input.get(PLAYER_GOG_USERNAME)
            )
            if epic_error:
                errors[PLAYER_EPIC_ACCOUNT_ID] = epic_error
            if gog_error:
                errors[PLAYER_GOG_USERNAME] = gog_error
            if errors:
                user_input = None

        if user_input is not None:
            if user_input.get("delete_player"):
                # Trigger the purge BEFORE deleting the player data
                await self._cleanup_player_entities(name)

                players.pop(name, None)
                self._options[OPT_PLAYERS] = _dump_json(players)

                parental = _parental(self._options)
                parental.pop(name, None)
                self._options[OPT_PARENTAL] = _dump_json(parental)
                return await self._update_and_return()
            from .const import (
                DEFAULT_ENABLE_PS3_TRACKING,
                DEFAULT_ENABLED_PLATFORMS,
                OPT_ENABLE_PS3_TRACKING,
                OPT_ENABLED_PLATFORMS,
            )

            updated_platforms = self._player_data_from_input(user_input)
            enabled_platforms = self._options.get(
                OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS
            )

            for p in enabled_platforms:
                if p in updated_platforms:
                    existing[p] = updated_platforms[p]
                elif p in existing:
                    # Platform was removed! Purge it from the registry.
                    await self._cleanup_player_entities(name, [p])
                    del existing[p]

            # PS3 isn't in enabled_platforms (it's a secondary source that
            # feeds into the "playstation" sensor, not its own platform, so
            # it has no sensor entity of its own to purge). Only touch it
            # while its field is actually visible (playstation + PS3
            # tracking both on), so toggling PS3 tracking off elsewhere
            # doesn't silently wipe a saved selection.
            ps3_tracking_enabled = self._options.get(
                OPT_ENABLE_PS3_TRACKING, DEFAULT_ENABLE_PS3_TRACKING
            )
            if "playstation" in enabled_platforms and ps3_tracking_enabled:
                if "ps3" in updated_platforms:
                    existing["ps3"] = updated_platforms["ps3"]
                elif "ps3" in existing:
                    del existing["ps3"]

            # Like PS3: only touch the Epic ID while its field is shown (Epic
            # checked under Platforms to Track), so turning Epic off doesn't
            # wipe a saved ID. Shown and empty means it was cleared.
            if "epic" in enabled_platforms:
                if epic_id:
                    existing[PLAYER_EPIC_ACCOUNT_ID] = epic_id
                elif PLAYER_EPIC_ACCOUNT_ID in existing:
                    del existing[PLAYER_EPIC_ACCOUNT_ID]
                    await self._cleanup_player_entities(name, ["epic"])
            # Same for the GOG username.
            if "gog" in enabled_platforms:
                if gog_name:
                    existing[PLAYER_GOG_USERNAME] = gog_name
                elif PLAYER_GOG_USERNAME in existing:
                    del existing[PLAYER_GOG_USERNAME]
                    await self._cleanup_player_entities(name, ["gog"])

            players[name] = existing
            self._options[OPT_PLAYERS] = _dump_json(players)
            return await self.async_step_player_details()

        return self.async_show_form(
            step_id="edit_player",
            data_schema=self._player_schema(existing, is_new=False),
            errors=errors,
            description_placeholders={"player_name": name},
        )

    async def async_step_player_details(self, user_input=None):
        from .const import (
            DEFAULT_ENABLED_PLATFORMS,
            OPT_ENABLE_NOTIFICATIONS,
            OPT_ENABLED_PLATFORMS,
            PLAYER_ACHIEVEMENT_STORE_OVERRIDES,
        )

        players = _players(self._options)
        name = self._editing_player or ""
        existing = players.get(name, {})
        enabled_platforms = self._options.get(
            OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS
        )

        endpoints = _endpoints(self._options)
        endpoint_options = [
            selector.SelectOptionDict(value=k, label=v["name"])
            for k, v in endpoints.items()
        ]

        xbox_options = [
            selector.SelectOptionDict(value=p_data["xbox"], label=f"{p_name} (Xbox)")
            for p_name, p_data in players.items()
            if p_name != name and p_data.get("xbox")
        ]

        # Only means something for a player with both an Xbox sensor and a
        # tracker that sees games on their PC.
        show_pc_over_xbox = (
            "xbox" in enabled_platforms
            and bool(existing.get("xbox"))
            and any(
                p in enabled_platforms and existing.get(p) for p in ("discord", "gsa")
            )
        )

        notifications_enabled = self._options.get(OPT_ENABLE_NOTIFICATIONS, False)
        # Safe to gate on here: Achievements & Ratings is a separate,
        # already-saved step, not a checkbox on this same form.
        achievement_tracking_globally_enabled = self._options.get(
            OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
        )
        show_achievement_notifications = (
            notifications_enabled
            and achievement_tracking_globally_enabled
            and bool(endpoint_options)
        )
        # Achievement Store Overrides sit in the Achievement Tracking
        # section, so they're shown exactly when that section is: tracking
        # on, and the player has at least one platform with achievements.
        show_store_overrides = achievement_tracking_globally_enabled and any(
            player_has_platform_source(existing, platform, enabled_platforms)
            for platform in LIBRARY_PLATFORMS
        )

        errors = {}
        store_overrides_text = None
        store_overrides = []
        if user_input is not None and show_store_overrides:
            store_overrides_text = (
                user_input.get("achievement_tracking_section") or {}
            ).get(PLAYER_ACHIEVEMENT_STORE_OVERRIDES, "")
            store_overrides, malformed = utils.parse_achievement_store_overrides(
                store_overrides_text
            )
            if malformed:
                errors["base"] = "malformed_store_override_line"

        if user_input is not None and not errors:
            exclude_raw = user_input.get("exclude_games", "")

            existing["suppresses_xbox_sensors"] = user_input.get(
                "suppresses_xbox_sensors", []
            )
            existing["exclude_games"] = [
                e.strip() for e in exclude_raw.splitlines() if e.strip()
            ]
            # Left as it was while hidden, like the sections below.
            if show_pc_over_xbox:
                existing[PLAYER_PC_OVER_XBOX] = user_input.get(
                    PLAYER_PC_OVER_XBOX, False
                )
            existing["clear_achievements"] = user_input.get("clear_achievements", False)
            existing["show_on_public_page"] = user_input.get(
                "show_on_public_page", False
            )
            # Per-platform, grouped under two collapsible Sections (see the
            # schema below) rather than the old single flat toggle -- only
            # write a key for a platform this player actually has configured
            # (keeps the saved dict clean if a platform is later removed/
            # re-added). A Section's own fields land NESTED under its own
            # key in user_input, not flattened -- see
            # https://developers.home-assistant.io/docs/data_entry_flow_index/#sections.
            # Each whole section is only present in the schema (and
            # therefore only ever appears in user_input) when its matching
            # global toggle is on -- reading OPT_ENABLE_ACHIEVEMENT_TRACKING/
            # OPT_ENABLE_LIBRARY_SCAN here is safe (not the "same form,
            # unsaved checkbox" limitation that forces other fields in this
            # integration to stay always-visible) since those are genuinely
            # separate, already-saved steps, not co-located on this same
            # form -- same pattern as async_step_parental_player's
            # ratings_enabled gate. When a section is hidden, its platforms'
            # existing values are left completely untouched below.
            achievement_section_input = (
                user_input.get("achievement_tracking_section") or {}
            )
            library_section_input = user_input.get("library_scan_section") or {}
            library_scan_globally_enabled = self._options.get(
                OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN
            )
            for platform in LIBRARY_PLATFORMS:
                if not player_has_platform_source(
                    existing, platform, enabled_platforms
                ):
                    continue
                if achievement_tracking_globally_enabled:
                    existing[f"enable_achievement_tracking_{platform}"] = (
                        achievement_section_input.get(
                            f"enable_achievement_tracking_{platform}",
                            existing.get(
                                "enable_achievement_tracking",
                                achievement_tracking_globally_enabled,
                            ),
                        )
                    )
                if library_scan_globally_enabled:
                    existing[f"enable_library_scan_{platform}"] = (
                        library_section_input.get(
                            f"enable_library_scan_{platform}",
                            existing.get(
                                "enable_library_scan", library_scan_globally_enabled
                            ),
                        )
                    )

            # Only update destinations if the UI actually displayed them
            if notifications_enabled:
                existing["notify_start_destinations"] = user_input.get(
                    "notify_start_destinations", []
                )
                existing["notify_end_destinations"] = user_input.get(
                    "notify_end_destinations", []
                )
            if show_achievement_notifications:
                existing["notify_achievement_destinations"] = user_input.get(
                    "notify_achievement_destinations", []
                )
            if show_store_overrides:
                existing[PLAYER_ACHIEVEMENT_STORE_OVERRIDES] = store_overrides

            players[name] = existing
            self._options[OPT_PLAYERS] = _dump_json(players)
            return await self._update_and_return()

        exclude_default = "\n".join(existing.get("exclude_games", []))

        schema_dict = {}

        if endpoint_options and notifications_enabled:
            schema_dict[
                vol.Optional(
                    "notify_start_destinations",
                    default=existing.get("notify_start_destinations", []),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=endpoint_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            schema_dict[
                vol.Optional(
                    "notify_end_destinations",
                    default=existing.get("notify_end_destinations", []),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=endpoint_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        if show_achievement_notifications:
            schema_dict[
                vol.Optional(
                    "notify_achievement_destinations",
                    default=existing.get("notify_achievement_destinations", []),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=endpoint_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )

        schema_dict[
            vol.Optional(
                "suppresses_xbox_sensors",
                default=existing.get("suppresses_xbox_sensors", []),
            )
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=xbox_options,
                multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )

        if show_pc_over_xbox:
            schema_dict[
                vol.Optional(
                    PLAYER_PC_OVER_XBOX,
                    default=existing.get(PLAYER_PC_OVER_XBOX, False),
                )
            ] = bool

        schema_dict.update(
            {
                vol.Optional(
                    "exclude_games", description={"suggested_value": exclude_default}
                ): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
                vol.Optional(
                    "show_on_public_page",
                    default=existing.get("show_on_public_page", False),
                ): bool,
            }
        )

        # Two collapsible Sections (see
        # https://developers.home-assistant.io/docs/data_entry_flow_index/#sections),
        # each with one simple checkbox per platform this player actually
        # has configured (same truthy test as xbox_options above) -- lets a
        # user disable just the one platform giving them trouble (e.g. a
        # Steam-family friend's account, permanently restricted from real
        # achievement data -- see utils.resolve_steam_credentials) without
        # collateral damage to their other platforms, unlike the old single
        # flat toggle that covered all of them together. A whole section is
        # only shown at all when its matching global toggle
        # (OPT_ENABLE_ACHIEVEMENT_TRACKING/OPT_ENABLE_LIBRARY_SCAN) is on --
        # safe to gate on here since that's a genuinely separate,
        # already-saved step (Achievements & Ratings), not this same form.
        library_scan_globally_enabled = self._options.get(
            OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN
        )
        achievement_fields = {}
        library_fields = {}
        for platform in LIBRARY_PLATFORMS:
            if not player_has_platform_source(existing, platform, enabled_platforms):
                continue
            if achievement_tracking_globally_enabled:
                achievement_fields[
                    vol.Optional(
                        f"enable_achievement_tracking_{platform}",
                        default=existing.get(
                            f"enable_achievement_tracking_{platform}",
                            existing.get(
                                "enable_achievement_tracking",
                                achievement_tracking_globally_enabled,
                            ),
                        ),
                    )
                ] = bool
            if library_scan_globally_enabled:
                library_fields[
                    vol.Optional(
                        f"enable_library_scan_{platform}",
                        default=existing.get(
                            f"enable_library_scan_{platform}",
                            existing.get(
                                "enable_library_scan", library_scan_globally_enabled
                            ),
                        ),
                    )
                ] = bool

        if achievement_fields:
            # Last in the section. After a malformed line the text just
            # entered is shown again, not the saved lines, so it can be fixed.
            achievement_fields[
                vol.Optional(
                    PLAYER_ACHIEVEMENT_STORE_OVERRIDES,
                    description={
                        "suggested_value": (
                            store_overrides_text
                            if errors and store_overrides_text is not None
                            else utils.format_achievement_store_overrides(
                                existing.get(PLAYER_ACHIEVEMENT_STORE_OVERRIDES)
                            )
                        )
                    },
                )
            ] = selector.TextSelector(selector.TextSelectorConfig(multiline=True))
            schema_dict[vol.Required("achievement_tracking_section")] = section(
                vol.Schema(achievement_fields), {"collapsed": False}
            )
        if library_fields:
            schema_dict[vol.Required("library_scan_section")] = section(
                vol.Schema(library_fields), {"collapsed": False}
            )
        # Last on the form: destructive, so kept apart from everyday settings.
        schema_dict[
            vol.Optional(
                "clear_achievements",
                default=existing.get("clear_achievements", False),
            )
        ] = bool

        return self.async_show_form(
            step_id="player_details",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
            description_placeholders={"player_name": name},
        )

    # -----------------------------------------------------------------------
    # Notifications
    # -----------------------------------------------------------------------

    async def async_step_notifications(self, user_input=None):
        from .const import DEFAULT_ENABLE_NOTIFICATIONS, OPT_ENABLE_NOTIFICATIONS

        opts = self._options
        endpoints = _endpoints(opts)

        if user_input is not None:
            # Saved before routing on, so whichever step comes next (and
            # its own _update_and_return) persists it too.
            opts[OPT_ENABLE_NOTIFICATIONS] = user_input.get(
                OPT_ENABLE_NOTIFICATIONS, DEFAULT_ENABLE_NOTIFICATIONS
            )
            selection = user_input.get("endpoint_choice")
            if selection == "__add_new__":
                self._editing_endpoint = None
                return await self.async_step_add_endpoint()
            if selection == "__discord_colors__":
                return await self.async_step_discord_colors()
            if selection == "__weekly_report__":
                return await self.async_step_weekly_report()
            if selection == "__play_recap__":
                return await self.async_step_play_recap()
            if selection == "__play_together__":
                return await self.async_step_play_together()
            if selection == "__notification_artwork__":
                return await self.async_step_notification_artwork()
            if selection in endpoints:
                self._editing_endpoint = selection
                return await self.async_step_edit_endpoint()

            return await self._update_and_return()

        # The dropdown routes to other steps; each destination step
        # (including Notification Artwork) saves its own settings and returns
        # via _update_and_return(). "__save__" (anything unrecognized) just
        # saves the on/off toggle and returns to the main menu.
        choices = [
            selector.SelectOptionDict(
                value="__save__", label="Save and return to main menu"
            ),
            selector.SelectOptionDict(
                value="__add_new__", label="➕ Add New Notification"
            ),
            selector.SelectOptionDict(
                value="__notification_artwork__", label="Notification Artwork"
            ),
            selector.SelectOptionDict(
                value="__discord_colors__", label="Discord Notification Colors"
            ),
            selector.SelectOptionDict(
                value="__weekly_report__", label="Weekly Report Settings"
            ),
            selector.SelectOptionDict(
                value="__play_recap__", label="Monthly & Yearly Recap Settings"
            ),
        ]

        if endpoints:
            choices.append(
                selector.SelectOptionDict(
                    value="__play_together__", label="Playing Together Settings"
                )
            )

        for k, v in endpoints.items():
            choices.append(
                selector.SelectOptionDict(value=k, label=f"Edit: {v['name']}")
            )

        return self.async_show_form(
            step_id=MENU_NOTIFICATIONS,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        OPT_ENABLE_NOTIFICATIONS,
                        default=opts.get(
                            OPT_ENABLE_NOTIFICATIONS, DEFAULT_ENABLE_NOTIFICATIONS
                        ),
                    ): bool,
                    vol.Required(
                        "endpoint_choice", default="__save__"
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=choices, mode=selector.SelectSelectorMode.DROPDOWN
                        )
                    ),
                }
            ),
        )

    async def async_step_play_together(self, user_input=None):
        if user_input is not None:
            self._options[OPT_PLAY_TOGETHER_DESTINATIONS] = user_input.get(
                OPT_PLAY_TOGETHER_DESTINATIONS, []
            )
            return await self._update_and_return()

        endpoints = _endpoints(self._options)
        chosen = self._options.get(OPT_PLAY_TOGETHER_DESTINATIONS) or []
        return self.async_show_form(
            step_id="play_together",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        OPT_PLAY_TOGETHER_DESTINATIONS,
                        default=[k for k in chosen if k in endpoints],
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=k, label=v["name"])
                                for k, v in endpoints.items()
                            ],
                            multiple=True,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_notification_artwork(self, user_input=None):
        opts = self._options

        if user_input is not None:
            opts[OPT_NOTIFY_ARTWORK] = user_input.get(
                OPT_NOTIFY_ARTWORK, "game_cover_art"
            )
            self._options = opts
            return await self._update_and_return()

        return self.async_show_form(
            step_id="notification_artwork",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        OPT_NOTIFY_ARTWORK,
                        default=opts.get(OPT_NOTIFY_ARTWORK, "game_cover_art"),
                    ): vol.In(
                        {
                            "game_cover_art": "Cover/Grid (Vertical)",
                            "game_hero_art": "Hero (Horizontal)",
                            "game_logo_art": "Logo (Transparent Title)",
                            "game_icon_art": "Icon (Small Square)",
                            "none": "No Artwork",
                        }
                    ),
                }
            ),
        )

    async def async_step_add_endpoint(self, user_input=None):
        """First step of adding a notification: its name and type. The
        type's own settings follow on the next screen (_async_endpoint_next)."""
        errors = {}

        if user_input is not None:
            ep_name = user_input.get("endpoint_name", "").strip()
            if not ep_name:
                errors["endpoint_name"] = "name_required"
            else:
                endpoints = _endpoints(self._options)
                base_id = _safe_id(ep_name)
                ep_id = base_id
                suffix = 2
                while ep_id in endpoints:
                    ep_id = f"{base_id}_{suffix}"
                    suffix += 1
                endpoint = {
                    "name": ep_name,
                    "type": user_input.get(
                        "notification_type", ENDPOINT_TYPE_MOBILE_APP
                    ),
                    "notifier": "",
                    "target_id": "",
                }
                self._pending_endpoint = (ep_id, endpoint)
                return await self._async_endpoint_next()

        return self.async_show_form(
            step_id="add_endpoint",
            data_schema=self._endpoint_type_schema(),
            errors=errors,
        )

    async def _async_endpoint_next(self):
        """The second screen for the pending notification's type: the
        webhook settings for a Discord Webhook, otherwise its notifier."""
        _ep_id, endpoint = self._pending_endpoint
        if endpoint.get("type") == ENDPOINT_TYPE_DISCORD_WEBHOOK:
            return await self.async_step_webhook_endpoint()
        return await self.async_step_endpoint_notifier()

    async def async_step_endpoint_notifier(self, user_input=None):
        """Second step for every type but Discord Webhook: the notify service,
        and the Target ID for the types that need one."""
        if self._pending_endpoint is None:
            return await self.async_step_notifications()
        ep_id, endpoint = self._pending_endpoint
        errors: dict[str, str] = {}

        if user_input is not None:
            notifier = str(user_input.get("notifier") or "").strip()
            if not notifier:
                errors["notifier"] = "notifier_required"
            else:
                endpoint["notifier"] = notifier
                endpoint["target_id"] = str(user_input.get("target_id") or "").strip()
                # Left over when the type was changed from Discord Webhook.
                for key in _WEBHOOK_KEYS:
                    endpoint.pop(key, None)
                endpoints = _endpoints(self._options)
                endpoints[ep_id] = endpoint
                self._options[OPT_ENDPOINTS] = _dump_json(endpoints)
                self._pending_endpoint = None
                return await self._update_and_return()

        services = self._get_notify_services()
        current_notifier = endpoint.get("notifier", "")
        if current_notifier and current_notifier not in services:
            services.insert(0, current_notifier)

        schema: dict = {
            vol.Required(
                "notifier",
                description={"suggested_value": current_notifier or None},
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=services,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    custom_value=True,
                )
            ),
        }
        # Mobile App has no use for a target, so it's hidden -- unless one
        # was saved before this screen hid it, so it can still be seen and
        # cleared rather than silently kept.
        current_target = endpoint.get("target_id", "")
        if endpoint.get("type") in _TARGET_ID_TYPES or current_target:
            schema[
                vol.Optional(
                    "target_id", description={"suggested_value": current_target}
                )
            ] = str

        return self.async_show_form(
            step_id="endpoint_notifier",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "endpoint_name": endpoint.get("name", ep_id),
                "notification_type": ENDPOINT_TYPE_LABELS.get(
                    endpoint.get("type", ""), endpoint.get("type", "")
                ),
            },
        )

    @staticmethod
    def _webhook_values(source: dict) -> dict:
        """The Discord Webhook fields, from a saved endpoint or form input."""
        return {
            EP_WEBHOOK_URL: str(source.get(EP_WEBHOOK_URL) or "").strip(),
            EP_WEBHOOK_USERNAME: str(source.get(EP_WEBHOOK_USERNAME) or "").strip(),
            EP_WEBHOOK_AVATAR_URL: str(source.get(EP_WEBHOOK_AVATAR_URL) or "").strip(),
            EP_EDIT_SESSION_MESSAGES: bool(source.get(EP_EDIT_SESSION_MESSAGES)),
            EP_EDIT_TIMESTAMP: bool(source.get(EP_EDIT_TIMESTAMP)),
        }

    async def _webhook_errors(self, values: dict) -> dict[str, str]:
        """Form errors for the Discord Webhook fields; checks the URL with
        Discord last, only once everything else is valid."""
        errors: dict[str, str] = {}
        if not is_valid_webhook_url(values[EP_WEBHOOK_URL]):
            errors[EP_WEBHOOK_URL] = "invalid_webhook_url"
        name_error = username_error(values[EP_WEBHOOK_USERNAME])
        if name_error:
            errors[EP_WEBHOOK_USERNAME] = name_error
        avatar = values[EP_WEBHOOK_AVATAR_URL]
        if avatar and not avatar.lower().startswith("https://"):
            errors[EP_WEBHOOK_AVATAR_URL] = "invalid_avatar_url"
        if not errors:
            url_error = await validate_webhook(
                async_get_clientsession(self.hass), values[EP_WEBHOOK_URL]
            )
            if url_error:
                errors[EP_WEBHOOK_URL] = url_error
        return errors

    @staticmethod
    def _webhook_fields(values: dict) -> dict:
        """Schema entries for the Discord Webhook fields."""
        url_text = selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
        )
        # suggested_value, not default, so an optional field can be cleared
        # (a default would refill a cleared field).
        return {
            vol.Required(
                EP_WEBHOOK_URL,
                description={"suggested_value": values[EP_WEBHOOK_URL]},
            ): url_text,
            vol.Optional(
                EP_WEBHOOK_USERNAME,
                description={"suggested_value": values[EP_WEBHOOK_USERNAME]},
            ): str,
            vol.Optional(
                EP_WEBHOOK_AVATAR_URL,
                description={"suggested_value": values[EP_WEBHOOK_AVATAR_URL]},
            ): url_text,
            vol.Optional(
                EP_EDIT_SESSION_MESSAGES,
                default=values[EP_EDIT_SESSION_MESSAGES],
            ): bool,
            vol.Optional(
                EP_EDIT_TIMESTAMP,
                default=values[EP_EDIT_TIMESTAMP],
            ): bool,
        }

    def _save_webhook_endpoint(self, ep_id: str, endpoint: dict, values: dict):
        endpoint.update(values)
        # Webhooks post directly, not through a notify.* service.
        endpoint["notifier"] = ""
        endpoint["target_id"] = ""
        endpoints = _endpoints(self._options)
        endpoints[ep_id] = endpoint
        self._options[OPT_ENDPOINTS] = _dump_json(endpoints)

    async def async_step_webhook_endpoint(self, user_input=None):
        """Second step when a notification is added as, or changed to, a
        Discord Webhook: the webhook URL, optional sender name/avatar, and
        the opt-in edit-in-place mode."""
        if self._pending_endpoint is None:
            return await self.async_step_notifications()
        ep_id, endpoint = self._pending_endpoint
        errors: dict[str, str] = {}
        values = self._webhook_values(endpoint)

        if user_input is not None:
            values = self._webhook_values(user_input)
            errors = await self._webhook_errors(values)
            if not errors:
                self._save_webhook_endpoint(ep_id, endpoint, values)
                self._pending_endpoint = None
                return await self._update_and_return()

        return self.async_show_form(
            step_id="webhook_endpoint",
            data_schema=vol.Schema(self._webhook_fields(values)),
            errors=errors,
            description_placeholders={"endpoint_name": endpoint.get("name", ep_id)},
        )

    async def async_step_edit_endpoint(self, user_input=None):
        """First step of editing a notification: its name and type, or
        deleting it. The type's own settings follow on the next screen, as
        when adding one, so the type can be changed to any other."""
        endpoints = _endpoints(self._options)
        ep_id = self._editing_endpoint or ""
        existing = endpoints.get(ep_id, {})
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get("delete_endpoint"):
                endpoints.pop(ep_id, None)
                self._cleanup_endpoint_refs(ep_id)
                self._options[OPT_ENDPOINTS] = _dump_json(endpoints)
                return await self._update_and_return()

            name = user_input.get("endpoint_name", "").strip()
            if not name:
                errors["endpoint_name"] = "name_required"
            else:
                # A copy, so nothing changes unless the next screen is saved.
                endpoint = copy.deepcopy(existing)
                endpoint["name"] = name
                endpoint["type"] = user_input.get(
                    "notification_type", ENDPOINT_TYPE_MOBILE_APP
                )
                self._pending_endpoint = (ep_id, endpoint)
                return await self._async_endpoint_next()

        return self.async_show_form(
            step_id="edit_endpoint",
            data_schema=self._endpoint_type_schema(existing, include_delete=True),
            errors=errors,
            description_placeholders={"endpoint_name": existing.get("name", ep_id)},
        )

    async def async_step_discord_colors(self, user_input=None):
        colors = _load_json(self._options.get(OPT_DISCORD_COLORS, ""), {})
        errors = {}

        _HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

        if user_input is not None:
            for field in (
                "color_start",
                "color_end",
                "color_parental",
                "color_weekly",
                "color_achievement",
            ):
                val = user_input.get(field, "").strip()
                if not _HEX_RE.match(val):
                    errors[field] = "invalid_hex_color"

            if not errors:
                self._options[OPT_DISCORD_COLORS] = _dump_json(
                    {
                        "mode": user_input.get("discord_color_mode", "default"),
                        "color_start": user_input.get("color_start", "#00FF00").strip(),
                        "color_end": user_input.get("color_end", "#FF0000").strip(),
                        "color_parental": user_input.get(
                            "color_parental", "#0000FF"
                        ).strip(),
                        "color_weekly": user_input.get(
                            "color_weekly", "#F1C40F"
                        ).strip(),
                        "color_achievement": user_input.get(
                            "color_achievement", "#9B59B6"
                        ).strip(),
                    }
                )
                return await self._update_and_return()

        return self.async_show_form(
            step_id="discord_colors",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "discord_color_mode", default=colors.get("mode", "default")
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value="default",
                                    label="Default (Green / Red / Blue)",
                                ),
                                selector.SelectOptionDict(
                                    value="platform", label="Platform Colors"
                                ),
                                selector.SelectOptionDict(
                                    value="game", label="Game Color"
                                ),
                                selector.SelectOptionDict(
                                    value="custom", label="Custom Colors"
                                ),
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "color_start", default=colors.get("color_start", "#00FF00")
                    ): str,
                    vol.Optional(
                        "color_end", default=colors.get("color_end", "#FF0000")
                    ): str,
                    vol.Optional(
                        "color_parental",
                        default=colors.get("color_parental", "#0000FF"),
                    ): str,
                    vol.Optional(
                        "color_weekly",
                        default=colors.get("color_weekly", "#F1C40F"),
                    ): str,
                    vol.Optional(
                        "color_achievement",
                        default=colors.get("color_achievement", "#9B59B6"),
                    ): str,
                }
            ),
        )

    async def async_step_weekly_report(self, user_input=None):
        report = _weekly_report(self._options)
        endpoints = _endpoints(self._options)
        players = _players(self._options)

        endpoint_options = [
            selector.SelectOptionDict(value=k, label=v["name"])
            for k, v in endpoints.items()
        ]
        player_options = [
            selector.SelectOptionDict(value=p_name, label=p_name) for p_name in players
        ]

        if user_input is not None:
            report["enabled"] = user_input.get("enabled", False)
            report["day"] = user_input.get("day", 0)
            report["time"] = user_input.get("time", "09:00")
            report["destinations"] = user_input.get("destinations", [])
            report["style"] = user_input.get("style", "simple")
            report["players"] = user_input.get("players", [])
            report["include_zero_hours"] = user_input.get("include_zero_hours", False)
            report["include_images"] = user_input.get("include_images", True)
            report["show_top_game"] = user_input.get("show_top_game", True)
            report["top_games_count"] = user_input.get("top_games_count", 1)
            report["show_rank_numbers"] = user_input.get("show_rank_numbers", True)
            report["show_total_summary"] = user_input.get("show_total_summary", True)
            self._options[OPT_WEEKLY_REPORT] = _dump_json(report)
            return await self._update_and_return()

        day_options = {
            0: "Monday",
            1: "Tuesday",
            2: "Wednesday",
            3: "Thursday",
            4: "Friday",
            5: "Saturday",
            6: "Sunday",
        }

        schema_dict = {
            vol.Optional("enabled", default=report.get("enabled", False)): bool,
            vol.Optional("day", default=report.get("day", 0)): vol.In(day_options),
            vol.Optional(
                "time", default=report.get("time", "09:00")
            ): selector.TimeSelector(),
            vol.Optional(
                "style", default=report.get("style", "simple")
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value="simple", label="Simple (Plain Text)"
                        ),
                        selector.SelectOptionDict(
                            value="rich", label="Rich (Ranked, With Artwork)"
                        ),
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                "include_zero_hours",
                default=report.get("include_zero_hours", False),
            ): bool,
            vol.Optional(
                "include_images", default=report.get("include_images", True)
            ): bool,
            vol.Optional(
                "show_top_game", default=report.get("show_top_game", True)
            ): bool,
            vol.Optional(
                "top_games_count", default=report.get("top_games_count", 1)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1,
                    max=5,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                "show_rank_numbers", default=report.get("show_rank_numbers", True)
            ): bool,
            vol.Optional(
                "show_total_summary", default=report.get("show_total_summary", True)
            ): bool,
        }

        if player_options:
            schema_dict[vol.Optional("players", default=report.get("players", []))] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=player_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            )

        if endpoint_options:
            schema_dict[
                vol.Optional("destinations", default=report.get("destinations", []))
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=endpoint_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )

        return self.async_show_form(
            step_id="weekly_report",
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_play_recap(self, user_input=None):
        recap = _play_recap(self._options)
        if user_input is not None:
            # A list the form left out (no players or notifications yet) is
            # cleared, not kept.
            self._options[OPT_PLAY_RECAP] = _dump_json(
                {"players": [], "destinations": [], **user_input}
            )
            return await self._update_and_return()

        schema_dict = {
            vol.Optional("monthly", default=recap.get("monthly", False)): bool,
            vol.Optional("yearly", default=recap.get("yearly", False)): bool,
            vol.Optional(
                "time", default=recap.get("time", "09:00")
            ): selector.TimeSelector(),
            vol.Optional(
                "top_games_count", default=recap.get("top_games_count", 3)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                "include_images", default=recap.get("include_images", True)
            ): bool,
        }
        for field, labels in (
            ("players", {name: name for name in _players(self._options)}),
            (
                "destinations",
                {k: v["name"] for k, v in _endpoints(self._options).items()},
            ),
        ):
            if labels:
                chosen = [v for v in recap.get(field, []) if v in labels]
                schema_dict[vol.Optional(field, default=chosen)] = (
                    selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=k, label=label)
                                for k, label in labels.items()
                            ],
                            multiple=True,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                )

        return self.async_show_form(
            step_id="play_recap", data_schema=vol.Schema(schema_dict)
        )

    # -----------------------------------------------------------------------
    # Parental controls
    # -----------------------------------------------------------------------

    async def async_step_parental_controls(self, user_input=None):
        from .const import DEFAULT_ENABLE_PARENTAL, OPT_ENABLE_PARENTAL

        players = _players(self._options)
        player_names = list(players.keys())

        if user_input is not None:
            self._options[OPT_ENABLE_PARENTAL] = user_input.get(
                OPT_ENABLE_PARENTAL, DEFAULT_ENABLE_PARENTAL
            )
            # Set before navigating on, so async_step_parental_player (a
            # later step in this same flow session) sees the just-submitted
            # value immediately -- unlike fields co-located on the SAME
            # form, a value set on a PRIOR step is never subject to HA's
            # "can't react to this submission's own checkbox" limitation,
            # so it can safely gate that step's Content Rating Limit fields.
            self._options[OPT_ENABLE_NATIVE_RATINGS] = user_input.get(
                OPT_ENABLE_NATIVE_RATINGS, DEFAULT_ENABLE_NATIVE_RATINGS
            )
            choice = user_input.get("player_choice")
            if choice in players:
                self._editing_player = choice
                return await self.async_step_parental_player()
            return await self._update_and_return()

        schema = {
            vol.Optional(
                OPT_ENABLE_PARENTAL,
                default=self._options.get(OPT_ENABLE_PARENTAL, DEFAULT_ENABLE_PARENTAL),
            ): bool,
        }
        if player_names:
            schema[vol.Required("player_choice", default="__save__")] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value="__save__", label="Save and return to main menu"
                            )
                        ]
                        + [
                            selector.SelectOptionDict(value=n, label=f"Edit: {n}")
                            for n in player_names
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            )
        schema[
            vol.Optional(
                OPT_ENABLE_NATIVE_RATINGS,
                default=self._options.get(
                    OPT_ENABLE_NATIVE_RATINGS, DEFAULT_ENABLE_NATIVE_RATINGS
                ),
            )
        ] = bool

        return self.async_show_form(
            step_id=MENU_PARENTAL,
            data_schema=vol.Schema(schema),
            description_placeholders={
                "info": ""
                if player_names
                else "No players configured yet. Add players first."
            },
        )

    async def async_step_parental_player(self, user_input=None):
        from .const import OPT_ENABLE_NOTIFICATIONS

        notifications_enabled = self._options.get(OPT_ENABLE_NOTIFICATIONS, False)

        name = self._editing_player or ""
        parental = _parental(self._options)
        rules = parental.get(name, {})
        st = rules.get("screen_time", {})
        cf = rules.get("curfew", {})
        rt = rules.get("ratings", {})

        REPEAT_OPTIONS = [
            selector.SelectOptionDict(value="0", label="Once per day"),
            selector.SelectOptionDict(value="15", label="Every 15 minutes"),
            selector.SelectOptionDict(value="30", label="Every 30 minutes"),
            selector.SelectOptionDict(value="60", label="Every 60 minutes"),
        ]

        endpoints = _endpoints(self._options)
        endpoint_options = [
            selector.SelectOptionDict(value=k, label=v["name"])
            for k, v in endpoints.items()
        ]

        # Set on the prior step (async_step_parental_controls), within this
        # same flow session -- reading it here is never subject to HA's
        # "can't react to this submission's own checkbox" limitation, since
        # it was already submitted and applied to self._options one step
        # ago, not on this same form.
        ratings_enabled = self._options.get(
            OPT_ENABLE_NATIVE_RATINGS, DEFAULT_ENABLE_NATIVE_RATINGS
        )

        if user_input is not None:
            # Preserve existing values if the UI hides them, otherwise grab new user input
            st_action_final = (
                user_input.get("st_action_targets", st.get("action", []))
                if notifications_enabled
                else st.get("action", [])
            )
            cf_action_final = (
                user_input.get("cf_action_targets", cf.get("action", []))
                if notifications_enabled
                else cf.get("action", [])
            )
            rt_enabled_final = (
                user_input.get("rt_enabled", rt.get("enabled", False))
                if ratings_enabled
                else rt.get("enabled", False)
            )
            rt_max_age_floor_final = (
                int(user_input.get("rt_max_age_floor", rt.get("max_age_floor", 13)))
                if ratings_enabled
                else rt.get("max_age_floor", 13)
            )
            rt_action_final = (
                user_input.get("rt_action_targets", rt.get("action", []))
                if (notifications_enabled and ratings_enabled)
                else rt.get("action", [])
            )

            rules["screen_time"] = {
                "enabled": user_input.get("st_enabled", False),
                "weekday_minutes": int(user_input.get("st_weekday_minutes", 120)),
                "weekend_minutes": int(user_input.get("st_weekend_minutes", 180)),
                "warning_minutes": int(user_input.get("st_warning_minutes", 0)),
                "repeat": int(user_input.get("st_repeat", "0")),
                "action": st_action_final,
                "extra_buttons": (
                    user_input.get("st_extra_buttons", False)
                    if notifications_enabled and endpoint_options
                    else st.get("extra_buttons", False)
                ),
            }
            rules["curfew"] = {
                "enabled": user_input.get("cf_enabled", False),
                "weekday": user_input.get("cf_weekday", "22:00"),
                "weekend": user_input.get("cf_weekend", "23:00"),
                "repeat": int(user_input.get("cf_repeat", "0")),
                "action": cf_action_final,
            }
            rules["ratings"] = {
                "enabled": rt_enabled_final,
                "max_age_floor": rt_max_age_floor_final,
                "action": rt_action_final,
            }
            parental[name] = rules
            self._options[OPT_PARENTAL] = _dump_json(parental)
            return await self._update_and_return()

        # --- Migration handling for older string configs ---
        st_action = st.get("action", [])
        if isinstance(st_action, str):
            if st_action and st_action.lower() != "none":
                st_action = (
                    [st_action.replace("endpoint_", "", 1)]
                    if st_action.startswith("endpoint_")
                    else [st_action]
                )
            else:
                st_action = []

        cf_action = cf.get("action", [])
        if isinstance(cf_action, str):
            if cf_action and cf_action.lower() != "none":
                cf_action = (
                    [cf_action.replace("endpoint_", "", 1)]
                    if cf_action.startswith("endpoint_")
                    else [cf_action]
                )
            else:
                cf_action = []

        rt_action = rt.get("action", [])
        if isinstance(rt_action, str):
            if rt_action and rt_action.lower() != "none":
                rt_action = (
                    [rt_action.replace("endpoint_", "", 1)]
                    if rt_action.startswith("endpoint_")
                    else [rt_action]
                )
            else:
                rt_action = []

        schema_dict = {
            vol.Optional("st_enabled", default=st.get("enabled", False)): bool,
            vol.Optional(
                "st_weekday_minutes", default=st.get("weekday_minutes", 120)
            ): selector.NumberSelector(
                # Same 0-1440 range in 5-minute steps as the player's
                # Weekday/Weekend screen time entities (number.py).
                selector.NumberSelectorConfig(
                    min=0,
                    max=1440,
                    step=5,
                    unit_of_measurement="min",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                "st_weekend_minutes", default=st.get("weekend_minutes", 180)
            ): selector.NumberSelector(
                # Same 0-1440 range in 5-minute steps as the player's
                # Weekday/Weekend screen time entities (number.py).
                selector.NumberSelectorConfig(
                    min=0,
                    max=1440,
                    step=5,
                    unit_of_measurement="min",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                "st_warning_minutes", default=st.get("warning_minutes", 0)
            ): selector.NumberSelector(
                # Same 0-120 slider in 5-minute steps as the player's
                # Screen time warning entity (number.py).
                selector.NumberSelectorConfig(
                    min=0,
                    max=120,
                    step=5,
                    unit_of_measurement="min",
                    mode=selector.NumberSelectorMode.SLIDER,
                )
            ),
            vol.Optional(
                "st_repeat", default=str(st.get("repeat", 0))
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=REPEAT_OPTIONS, mode=selector.SelectSelectorMode.DROPDOWN
                )
            ),
        }

        if endpoint_options and notifications_enabled:
            schema_dict[vol.Optional("st_action_targets", default=st_action)] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=endpoint_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            )
            schema_dict[
                vol.Optional("st_extra_buttons", default=st.get("extra_buttons", False))
            ] = bool

        schema_dict.update(
            {
                vol.Optional("cf_enabled", default=cf.get("enabled", False)): bool,
                vol.Optional(
                    "cf_weekday", default=cf.get("weekday", "22:00")
                ): selector.TimeSelector(),
                vol.Optional(
                    "cf_weekend", default=cf.get("weekend", "23:00")
                ): selector.TimeSelector(),
                vol.Optional(
                    "cf_repeat", default=str(cf.get("repeat", 0))
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=REPEAT_OPTIONS,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        if endpoint_options and notifications_enabled:
            schema_dict[vol.Optional("cf_action_targets", default=cf_action)] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=endpoint_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            )

        # Content Rating Limit is entirely hidden while native ratings are
        # off -- there's no game_content_rating data for it to compare
        # against in that case, so showing an inert rule here would just be
        # confusing. ratings_enabled reflects the toggle on the PRIOR step
        # (async_step_parental_controls) in this same flow session, so this
        # is never subject to the "same form, unsaved checkbox" limitation
        # that forces other fields in this integration to stay always-visible.
        if ratings_enabled:
            schema_dict.update(
                {
                    vol.Optional("rt_enabled", default=rt.get("enabled", False)): bool,
                    vol.Optional(
                        "rt_max_age_floor", default=str(rt.get("max_age_floor", 13))
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=str(age), label=label)
                                for age, label in RATING_THRESHOLD_OPTIONS
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            )

        # Shown alongside rt_enabled/rt_max_age_floor as soon as ratings are
        # on -- NOT additionally gated on rt_enabled's own saved state, so
        # checking "Enable content rating limit" and picking a notification
        # method can happen in the same save instead of needing a save,
        # then a return trip to this screen, before the picker appears.
        # Matches st_action_targets/cf_action_targets above, which are
        # likewise only gated on notifications_enabled, not their own rule's
        # enabled flag. Safe to hide entirely while ratings are off, since
        # the read-fallback above already preserves the existing stored
        # value when this is hidden.
        if ratings_enabled and endpoint_options and notifications_enabled:
            schema_dict[vol.Optional("rt_action_targets", default=rt_action)] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=endpoint_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            )

        return self.async_show_form(
            step_id="parental_player",
            data_schema=vol.Schema(schema_dict),
            description_placeholders={"player_name": name},
        )

    # -----------------------------------------------------------------------
    # Custom Artwork
    # -----------------------------------------------------------------------

    async def async_step_custom_artwork(self, user_input=None):
        opts = self._options
        errors = {}

        if user_input is not None:
            for key, field in [
                (OPT_CUSTOM_GRID, "custom_grid"),
                (OPT_CUSTOM_HERO, "custom_hero"),
                (OPT_CUSTOM_LOGO, "custom_logo"),
                (OPT_CUSTOM_ICON, "custom_icon"),
                (OPT_CUSTOM_COLORS, "custom_colors"),
            ]:
                raw = user_input.get(field, "")
                parsed_dict = {}
                for item in raw.splitlines():
                    if "=" in item:
                        k, v = item.split("=", 1)
                        parsed_dict[k.strip()] = v.strip()
                opts[key] = _dump_json(parsed_dict)

            if not errors:
                self._options = opts
                return await self._update_and_return()

        def _get_dict_default(key, fallback):
            raw = opts.get(key)
            if raw:
                parsed = _load_json(raw, fallback)
                return "\n".join([f"{k} = {v}" for k, v in parsed.items()])
            return "\n".join([f"{k} = {v}" for k, v in fallback.items()])

        multiline_text = selector.TextSelector(
            selector.TextSelectorConfig(multiline=True)
        )

        return self.async_show_form(
            step_id=MENU_CUSTOM_ARTWORK,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "custom_grid",
                        description={
                            "suggested_value": _get_dict_default(OPT_CUSTOM_GRID, {})
                        },
                    ): multiline_text,
                    vol.Optional(
                        "custom_hero",
                        description={
                            "suggested_value": _get_dict_default(OPT_CUSTOM_HERO, {})
                        },
                    ): multiline_text,
                    vol.Optional(
                        "custom_logo",
                        description={
                            "suggested_value": _get_dict_default(OPT_CUSTOM_LOGO, {})
                        },
                    ): multiline_text,
                    vol.Optional(
                        "custom_icon",
                        description={
                            "suggested_value": _get_dict_default(OPT_CUSTOM_ICON, {})
                        },
                    ): multiline_text,
                    vol.Optional(
                        "custom_colors",
                        description={
                            "suggested_value": _get_dict_default(OPT_CUSTOM_COLORS, {})
                        },
                    ): multiline_text,
                }
            ),
            description_placeholders={"example_url": "https://link-to-image.png"},
            errors=errors,
        )

    # -----------------------------------------------------------------------
    # Advanced
    # -----------------------------------------------------------------------

    async def async_step_overrides_exclusions(self, user_input=None):
        from .const import OPT_ENABLE_PARENTAL

        opts = self._options
        errors = {}
        parental_enabled = opts.get(OPT_ENABLE_PARENTAL, False)

        if user_input is not None:
            raw_overrides = user_input.get("title_overrides", "")
            parsed_dict = {}
            for item in raw_overrides.splitlines():
                if not item.strip():
                    continue
                if "=" not in item:
                    errors["title_overrides"] = "malformed_override_line"
                    continue
                k, v = item.split("=", 1)
                parsed_dict[k.strip()] = v.strip()

            parsed_ratings = {}
            if parental_enabled:
                raw_ratings = user_input.get("rating_overrides", "")
                for item in raw_ratings.splitlines():
                    if not item.strip():
                        continue
                    if "=" not in item:
                        errors["rating_overrides"] = "malformed_rating_override_line"
                        continue
                    k, v = item.split("=", 1)
                    code = v.strip().upper()
                    if code not in RATING_OVERRIDE_CODES:
                        errors["rating_overrides"] = "malformed_rating_override_line"
                        continue
                    parsed_ratings[k.strip()] = RATING_OVERRIDE_CODES[code]

            if not errors:
                opts[OPT_TITLE_OVERRIDES] = _dump_json(parsed_dict)
                if parental_enabled:
                    opts[OPT_RATING_OVERRIDES] = _dump_json(parsed_ratings)

                for key, field in [
                    (OPT_TITLE_CLEANUPS, "title_cleanups"),
                    (OPT_GLOBAL_EXCLUSIONS, "global_exclusions"),
                ]:
                    raw = user_input.get(field, "")
                    parsed_list = [x.strip() for x in raw.splitlines() if x.strip()]
                    opts[key] = _dump_json(parsed_list)

                self._options = opts
                return await self._update_and_return()

        def _get_list_default(key, fallback):
            raw = opts.get(key)
            if raw:
                parsed = _load_json(raw, fallback)
                return "\n".join(parsed)
            return "\n".join(fallback)

        def _get_dict_default(key, fallback):
            raw = opts.get(key)
            if raw:
                parsed = _load_json(raw, fallback)
                # Universally reconstruct using '=' for the UI with clean spacing
                return "\n".join([f"{k} = {v}" for k, v in parsed.items()])
            return "\n".join([f"{k} = {v}" for k, v in fallback.items()])

        multiline_text = selector.TextSelector(
            selector.TextSelectorConfig(multiline=True)
        )

        schema_dict = {
            vol.Optional(
                "title_overrides",
                description={
                    "suggested_value": _get_dict_default(OPT_TITLE_OVERRIDES, {})
                },
            ): multiline_text,
            vol.Optional(
                "title_cleanups",
                description={
                    "suggested_value": _get_list_default(OPT_TITLE_CLEANUPS, [])
                },
            ): multiline_text,
            vol.Optional(
                "global_exclusions",
                description={
                    "suggested_value": _get_list_default(
                        OPT_GLOBAL_EXCLUSIONS,
                        [
                            "Home",
                            "Online",
                            "Xbox App",
                            "YouTube",
                            "Netflix",
                            "Hulu",
                            "Amazon Prime Video",
                            "Spotify",
                            "Microsoft Store",
                            "Store",
                            "Xbox 360 Dashboard",
                            "Setting up...",
                            "Wallpaper Engine",
                        ],
                    )
                },
            ): multiline_text,
        }

        if parental_enabled:
            reverse_codes = {v: k for k, v in RATING_OVERRIDE_CODES.items()}
            raw_ratings = _load_json(opts.get(OPT_RATING_OVERRIDES, ""), {})
            rating_overrides_default = "\n".join(
                f"{k} = {reverse_codes.get(v, v)}" for k, v in raw_ratings.items()
            )
            schema_dict[
                vol.Optional(
                    "rating_overrides",
                    description={"suggested_value": rating_overrides_default},
                )
            ] = multiline_text

        return self.async_show_form(
            step_id=MENU_OVERRIDES,
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )

    async def async_step_achievements_ratings(self, user_input=None):
        """Native achievement/trophy/rating enrichment + full-library scan --
        split into its own always-visible menu (all fields shown together,
        no conditional hiding) rather than nested under Advanced Settings.
        HA's config-flow forms can't hide/reveal fields live as checkboxes
        are toggled -- fields only recompute the NEXT time a step is opened
        -- so nesting these behind their own toggle in Advanced Settings
        meant a first-time user had no way to discover the sub-options
        existed until they'd already saved and reopened the form.

        Also fixes a real bug from when these WERE nested: the old save
        logic gated processing of the sub-fields on the toggle's OLD
        (pre-save) value, so checking "Enable Native..." and "Enable Full
        Game Library Scan" together in the same save silently failed to
        persist the library-scan flag. With every field always visible and
        always present in user_input, every field is read unconditionally
        here -- no stale-state gating possible.

        Native ratings (OPT_ENABLE_NATIVE_RATINGS) and achievement/trophy
        tracking (OPT_ENABLE_ACHIEVEMENT_TRACKING) are two independent
        toggles, not one combined toggle -- ratings are free for Steam/Xbox
        and only achievement tracking needs the heavier per-platform
        credential resolution + recheck polling. A Parental-Controls-only
        user can enable just ratings without opting into achievement
        polling. OPT_ENABLE_NATIVE_RATINGS is also mirrored (same option,
        not a separate copy) on the main Parental Controls screen
        (async_step_parental_controls), since that's the primary consumer
        of `game_content_rating` via the Content Rating Limit rule --
        placed there (a step before the per-player screen, not co-located
        on it) specifically so Content Rating Limit's own fields on
        async_step_parental_player can be gated on it without hitting the
        "can't react to this same form's own checkbox" limitation described
        above.
        """
        opts = self._options
        errors = {}

        if user_input is not None:
            opts[OPT_ENABLE_NATIVE_RATINGS] = user_input.get(
                OPT_ENABLE_NATIVE_RATINGS, DEFAULT_ENABLE_NATIVE_RATINGS
            )
            opts[OPT_ENABLE_ACHIEVEMENT_TRACKING] = user_input.get(
                OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
            )
            opts[OPT_ACHIEVEMENT_RECHECK_SECONDS] = max(
                MIN_ACHIEVEMENT_RECHECK_SECONDS,
                user_input.get(
                    OPT_ACHIEVEMENT_RECHECK_SECONDS, DEFAULT_ACHIEVEMENT_RECHECK_SECONDS
                ),
            )
            opts[OPT_ENABLE_LIBRARY_SCAN] = user_input.get(
                OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN
            )
            opts[OPT_LIBRARY_SCAN_INTERVAL_HOURS] = max(
                MIN_LIBRARY_SCAN_INTERVAL_HOURS,
                min(
                    MAX_LIBRARY_SCAN_INTERVAL_HOURS,
                    user_input.get(
                        OPT_LIBRARY_SCAN_INTERVAL_HOURS,
                        DEFAULT_LIBRARY_SCAN_INTERVAL_HOURS,
                    ),
                ),
            )

            if not errors:
                self._options = opts
                return await self._update_and_return()

        schema_dict = {
            vol.Optional(
                OPT_ENABLE_NATIVE_RATINGS,
                default=opts.get(
                    OPT_ENABLE_NATIVE_RATINGS, DEFAULT_ENABLE_NATIVE_RATINGS
                ),
            ): bool,
            vol.Optional(
                OPT_ENABLE_ACHIEVEMENT_TRACKING,
                default=opts.get(
                    OPT_ENABLE_ACHIEVEMENT_TRACKING, DEFAULT_ENABLE_ACHIEVEMENT_TRACKING
                ),
            ): bool,
            vol.Optional(
                OPT_ACHIEVEMENT_RECHECK_SECONDS,
                default=opts.get(
                    OPT_ACHIEVEMENT_RECHECK_SECONDS, DEFAULT_ACHIEVEMENT_RECHECK_SECONDS
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_ACHIEVEMENT_RECHECK_SECONDS,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                OPT_ENABLE_LIBRARY_SCAN,
                default=opts.get(OPT_ENABLE_LIBRARY_SCAN, DEFAULT_ENABLE_LIBRARY_SCAN),
            ): bool,
            vol.Optional(
                OPT_LIBRARY_SCAN_INTERVAL_HOURS,
                default=opts.get(
                    OPT_LIBRARY_SCAN_INTERVAL_HOURS, DEFAULT_LIBRARY_SCAN_INTERVAL_HOURS
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_LIBRARY_SCAN_INTERVAL_HOURS,
                    max=MAX_LIBRARY_SCAN_INTERVAL_HOURS,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }

        return self.async_show_form(
            step_id=MENU_ACHIEVEMENTS_RATINGS,
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )

    async def async_step_advanced(self, user_input=None):
        opts = self._options
        errors = {}

        from .const import DEFAULT_ENABLED_PLATFORMS, OPT_ENABLED_PLATFORMS

        enabled_platforms = opts.get(OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS)
        placeholders = {"server_ids": ""}
        # Shown again as entered when saving fails, so a list isn't lost.
        tokens = discord_tokens(self._config_entry.data)
        server_ids = discord_server_ids(self._config_entry.data)

        if user_input is not None:
            opts[OPT_SAME_GAME_PREFIX_WORDS] = user_input.get(
                OPT_SAME_GAME_PREFIX_WORDS, DEFAULT_SAME_GAME_PREFIX_WORDS
            )
            opts[OPT_RESTRICT_HISTORY_EDITS] = user_input.get(
                OPT_RESTRICT_HISTORY_EDITS, DEFAULT_RESTRICT_HISTORY_EDITS
            )

            api_key = user_input.get(CONF_STEAMGRIDDB_API_KEY, "").strip()
            new_data = dict(self._config_entry.data)
            new_data[CONF_STEAMGRIDDB_API_KEY] = api_key
            if "discord" in enabled_platforms:
                tokens = discord_tokens(
                    {CONF_DISCORD_TOKENS: user_input.get(CONF_DISCORD_TOKENS)}
                )
                server_ids = discord_server_ids(
                    {CONF_DISCORD_SERVERS: user_input.get(CONF_DISCORD_SERVERS)}
                )
                new_data.update(discord_data(tokens, server_ids))
                if any(not sid.isdigit() for sid in server_ids):
                    errors[CONF_DISCORD_SERVERS] = "invalid_discord_server_id"
                saved_tokens = discord_tokens(self._config_entry.data)
                for token in tokens:
                    if token in saved_tokens:
                        continue
                    error = await _async_validate_discord_token(self.hass, token)
                    if error:
                        errors[CONF_DISCORD_TOKENS] = error
                        break
                # Only when the lists changed, so an unrelated setting can
                # still be saved while a bot is briefly out of a server.
                # With no tokens there are no bots to be in a server.
                changed = tokens != saved_tokens or server_ids != discord_server_ids(
                    self._config_entry.data
                )
                if changed and tokens and not errors:
                    missing = [
                        sid
                        for sid in server_ids
                        if await _async_discord_bot_in_server(self.hass, tokens, sid)
                        is False
                    ]
                    if missing:
                        errors[CONF_DISCORD_SERVERS] = "discord_server_not_found"
                        placeholders["server_ids"] = ", ".join(missing)
                # The player screen's member dropdown follows these.
                self._discord_members = []
            new_data[CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE] = user_input.get(
                CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE, ""
            ).strip()
            psn_npsso_override = user_input.get(CONF_PSN_NPSSO_OVERRIDE, "").strip()
            new_data[CONF_PSN_NPSSO_OVERRIDE] = psn_npsso_override
            if psn_npsso_override and psn_npsso_override != self._config_entry.data.get(
                CONF_PSN_NPSSO_OVERRIDE
            ):
                error = await _async_validate_psn_npsso(self.hass, psn_npsso_override)
                if error:
                    errors[CONF_PSN_NPSSO_OVERRIDE] = error
            if not errors:
                self._options = opts
                # Combined into one call (data + options together) so this
                # save triggers a single reload instead of two back-to-back
                # ones -- _update_and_return's own update-entry call would
                # otherwise duplicate the one this replaces.
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data=new_data,
                    options=copy.deepcopy(self._options),
                )
                return await self.async_step_init()

        schema_dict = {
            vol.Optional(
                CONF_STEAMGRIDDB_API_KEY,
                description={
                    "suggested_value": self._config_entry.data.get(
                        CONF_STEAMGRIDDB_API_KEY, ""
                    )
                },
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }

        if "discord" in enabled_platforms:
            schema_dict.update(
                {
                    # Lists, not pairs: one bot can be in many servers, and
                    # each server's members are listed with whichever bot
                    # is in it (_fetch_all_discord_members).
                    vol.Optional(
                        CONF_DISCORD_TOKENS,
                        description={"suggested_value": tokens},
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD, multiple=True
                        )
                    ),
                    vol.Optional(
                        CONF_DISCORD_SERVERS,
                        description={"suggested_value": server_ids},
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(multiple=True)
                    ),
                }
            )

        schema_dict.update(
            {
                vol.Optional(
                    CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE,
                    description={
                        "suggested_value": self._config_entry.data.get(
                            CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE, ""
                        )
                    },
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_PSN_NPSSO_OVERRIDE,
                    description={
                        "suggested_value": self._config_entry.data.get(
                            CONF_PSN_NPSSO_OVERRIDE, ""
                        )
                    },
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )

        schema_dict[
            vol.Optional(
                OPT_SAME_GAME_PREFIX_WORDS,
                default=opts.get(
                    OPT_SAME_GAME_PREFIX_WORDS, DEFAULT_SAME_GAME_PREFIX_WORDS
                ),
            )
        ] = vol.All(int, vol.Range(min=0))
        schema_dict[
            vol.Optional(
                OPT_RESTRICT_HISTORY_EDITS,
                default=opts.get(
                    OPT_RESTRICT_HISTORY_EDITS, DEFAULT_RESTRICT_HISTORY_EDITS
                ),
            )
        ] = bool

        return self.async_show_form(
            step_id=MENU_ADVANCED,
            data_schema=vol.Schema(schema_dict),
            errors=errors,
            description_placeholders=placeholders,
        )

    # ---------------------------------------------------------------------------
    # Shared Helpers
    # ---------------------------------------------------------------------------

    def _player_schema(
        self, existing: dict | None = None, is_new: bool = False
    ) -> vol.Schema:
        from .const import (
            DEFAULT_ENABLE_PS3_TRACKING,
            DEFAULT_ENABLED_PLATFORMS,
            OPT_ENABLE_PS3_TRACKING,
            OPT_ENABLED_PLATFORMS,
        )

        existing = existing or {}
        schema = {}
        enabled_platforms = self._options.get(
            OPT_ENABLED_PLATFORMS, DEFAULT_ENABLED_PLATFORMS
        )
        ps3_tracking_enabled = self._options.get(
            OPT_ENABLE_PS3_TRACKING, DEFAULT_ENABLE_PS3_TRACKING
        )

        if is_new:
            schema[vol.Required("player_name")] = str

        def _get_filtered_selector(
            integration: str,
            suffix: str | tuple | None = None,
            current_val: str | list = "",
            domain: str = "sensor",
            prefix: str | None = None,
            multiple: bool = False,
        ):
            options = []

            try:
                registry = er.async_get(self.hass)
                tk_match = suffix.lstrip("_") if suffix else None
                # Step 1: Run the strict suffix/prefix filter, also matching by
                # translation_key so non-English locales (e.g. _spielt_gerade
                # for German) are included.
                for entry in registry.entities.values():
                    if entry.domain == domain and entry.platform == integration:
                        if suffix:
                            if (
                                not entry.entity_id.endswith(suffix)
                                and getattr(entry, "translation_key", None) != tk_match
                            ):
                                continue
                        if prefix and not entry.entity_id.split(".")[1].startswith(
                            prefix
                        ):
                            continue
                        options.append(entry.entity_id)

                # Step 2: Safety Net. If strict filtering left us completely empty,
                # remove the restriction and pull all sensors for this integration.
                if (suffix or prefix) and not options:
                    for entry in registry.entities.values():
                        if entry.domain == domain and entry.platform == integration:
                            options.append(entry.entity_id)
            except Exception:
                pass

            if multiple:
                return _entity_multi_dropdown(options, current_val)
            return _entity_dropdown(options, str(current_val or ""))

        def _field(platform: str):
            current = existing.get(platform, "")
            if platform == "gsa":
                current = gsa_sources(current)
            if current:
                return vol.Optional(platform, description={"suggested_value": current})
            return vol.Optional(platform)

        if "steam" in enabled_platforms:
            schema[_field("steam")] = _get_filtered_selector(
                "steam_online", None, existing.get("steam", ""), prefix="steam_"
            )

        if "xbox" in enabled_platforms:
            schema[_field("xbox")] = _get_filtered_selector(
                "xbox", "_status", existing.get("xbox", "")
            )

        if "playstation" in enabled_platforms:
            schema[_field("playstation")] = _get_filtered_selector(
                "playstation_network", "_now_playing", existing.get("playstation", "")
            )

        if "playstation" in enabled_platforms and ps3_tracking_enabled:
            # PS3 predates the modern PSN status API, so it has no equivalent
            # _now_playing sensor -- it's tracked via its media_player entity
            # instead, feeding into this same PlayStation sensor as a secondary
            # source (see _get_platform_data's "playstation" branch).
            schema[_field("ps3")] = _get_filtered_selector(
                "playstation_network",
                None,
                existing.get("ps3", ""),
                domain="media_player",
            )

        if "nintendo" in enabled_platforms:
            schema[_field("nintendo")] = _get_filtered_selector(
                "mqtt",
                None,
                existing.get("nintendo", ""),
                prefix=NINTENDO_SENSOR_PREFIX,
            )

        if "epic" in enabled_platforms:
            # Not a sensor slot: the player's public Epic profile, used for
            # Epic achievements on games the Agent reports from the Epic
            # launcher and for the Epic library scan.
            schema[_field(PLAYER_EPIC_ACCOUNT_ID)] = str

        if "gog" in enabled_platforms:
            # Not a sensor slot either: the player's public GOG profile, used
            # for GOG achievements on games the Agent reports from GOG and
            # for the GOG library scan.
            schema[_field(PLAYER_GOG_USERNAME)] = str

        if "discord" in enabled_platforms:
            if self._discord_members:
                dc_options = [
                    selector.SelectOptionDict(value=m[0], label=f"{m[1]} ({m[0]})")
                    for m in self._discord_members
                ]
                dc_options.insert(
                    0, selector.SelectOptionDict(value="none", label="None")
                )
                current_dc = existing.get("discord", "")
                if (
                    current_dc
                    and current_dc != "none"
                    and not any(o["value"] == current_dc for o in dc_options)
                ):
                    dc_options.append(
                        selector.SelectOptionDict(
                            value=current_dc, label=f"Unknown ID ({current_dc})"
                        )
                    )
                schema[_field("discord")] = selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=dc_options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                )
            else:
                schema[_field("discord")] = str

        if "playnite" in enabled_platforms:
            schema[_field("playnite")] = _get_filtered_selector(
                "mqtt", None, existing.get("playnite", ""), domain="binary_sensor"
            )

        if "gsa" in enabled_platforms:
            schema[_field("gsa")] = _get_filtered_selector(
                "mqtt", None, existing.get("gsa", ""), prefix="gsa_", multiple=True
            )

        if "custom" in enabled_platforms:
            schema[_field("custom")] = _entity_dropdown(
                _custom_sensor_options(self.hass), existing.get("custom", "")
            )

        if not is_new:
            schema[vol.Optional("delete_player", default=False)] = bool

        return vol.Schema(schema)

    def _player_data_from_input(self, user_input: dict) -> dict:
        data: dict = {}
        for platform in PLAYER_PLATFORMS:
            val = user_input.get(platform)
            if platform == "gsa":
                if (gsa_val := _gsa_slot_value(val)) is not None:
                    data[platform] = gsa_val
            elif val is not None:
                val = str(val).strip()
                if val and val.lower() != "none":
                    data[platform] = val
        # PS3 isn't a standalone entry in PLAYER_PLATFORMS -- it's a secondary
        # media_player source that feeds into the "playstation" sensor, so it's
        # saved the same way as the platforms above but handled separately.
        ps3_val = user_input.get("ps3")
        if ps3_val is not None:
            ps3_val = str(ps3_val).strip()
            if ps3_val and ps3_val.lower() != "none":
                data["ps3"] = ps3_val
        return data

    def _get_notify_services(self) -> list[str]:
        services = []
        notify_services = self.hass.services.async_services().get("notify", {})
        for service in notify_services:
            services.append(f"notify.{service}")
        services.sort()
        return services

    @staticmethod
    def _endpoint_type_schema(
        existing: dict | None = None, include_delete: bool = False
    ) -> vol.Schema:
        """The first screen of adding or editing a notification."""
        existing = existing or {}
        schema: dict = {
            vol.Required("endpoint_name", default=existing.get("name", "")): str,
            vol.Optional(
                "notification_type",
                default=existing.get("type", ENDPOINT_TYPE_MOBILE_APP),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=t, label=ENDPOINT_TYPE_LABELS.get(t, t)
                        )
                        for t in ENDPOINT_TYPES
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
        }
        if include_delete:
            schema[vol.Optional("delete_endpoint", default=False)] = bool
        return vol.Schema(schema)

    def _cleanup_endpoint_refs(self, ep_id: str) -> None:
        together = self._options.get(OPT_PLAY_TOGETHER_DESTINATIONS) or []
        if ep_id in together:
            self._options[OPT_PLAY_TOGETHER_DESTINATIONS] = [
                k for k in together if k != ep_id
            ]
        players = _players(self._options)
        changed = False
        for pdata in players.values():
            for dest_key in [
                "notify_start_destinations",
                "notify_end_destinations",
                "notify_achievement_destinations",
            ]:
                destinations = pdata.get(dest_key, [])
                if ep_id in destinations:
                    destinations.remove(ep_id)
                    pdata[dest_key] = destinations
                    changed = True
        if changed:
            self._options[OPT_PLAYERS] = _dump_json(players)

        for option, report in (
            (OPT_WEEKLY_REPORT, _weekly_report(self._options)),
            (OPT_PLAY_RECAP, _play_recap(self._options)),
        ):
            dests = report.get("destinations", [])
            if ep_id in dests:
                dests.remove(ep_id)
                report["destinations"] = dests
                self._options[option] = _dump_json(report)

    async def _cleanup_player_entities(
        self, player_name: str, platforms: list | None = None
    ):
        """Forcefully remove entities from the registry when a player or platform is removed."""
        registry = er.async_get(self.hass)
        safe_owner = safe_owner_slug(player_name)

        if platforms is None:
            # Whole player removed. Guessing today's entity_id/device
            # identifiers from a freshly recomputed safe_owner_slug() misses
            # anything registered under a different string -- e.g. a name
            # that predates the safe_owner_slug fix and still has a stray
            # device left behind under Home Assistant's own (different)
            # reslugified identifiers. Match by device ownership and the
            # literal player_name (set verbatim in player_device_info,
            # unaffected by any slug) instead, so every device this
            # integration ever created for this player -- current or
            # orphaned -- gets found and removed, along with every entity
            # still attached to it.
            device_registry = dr.async_get(self.hass)
            matching_devices = [
                d
                for d in dr.async_entries_for_config_entry(
                    device_registry, self._config_entry.entry_id
                )
                if player_name in (d.name, d.name_by_user)
            ]
            for device in matching_devices:
                for entry in er.async_entries_for_device(
                    registry, device.id, include_disabled_entities=True
                ):
                    try:
                        registry.async_remove(entry.entity_id)
                    except Exception as e:
                        _LOGGER.warning(f"Could not remove {entry.entity_id}: {e}")
                device_registry.async_remove_device(device.id)
            return

        entity_ids = [f"sensor.gaming_status_{safe_owner}_{p}" for p in platforms]
        entity_ids += [
            f"sensor.gaming_status_{safe_owner}_library_{p}"
            for p in platforms
            if p in LIBRARY_PLATFORMS
        ]

        for entity_id in entity_ids:
            if registry.async_get(entity_id):
                try:
                    registry.async_remove(entity_id)
                except Exception as e:
                    _LOGGER.warning(f"Could not remove {entity_id}: {e}")

    # -----------------------------------------------------------------------
    # Public page
    # -----------------------------------------------------------------------

    async def async_step_public_page(self, user_input=None):
        from .const import (
            DEFAULT_PUBLIC_PAGE_GENERAL_CARDS,
            DEFAULT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
            DEFAULT_PUBLIC_PAGE_PLAYER_CARDS,
            DEFAULT_PUBLIC_PAGE_REQUIRE_KEY,
            DEFAULT_PUBLIC_PAGE_THEME_MODE,
            DEFAULT_PUBLIC_PAGE_TITLE,
            OPT_NOTIFY_LINK_PUBLIC_PAGE,
            OPT_PUBLIC_PAGE_BASE_URL,
            OPT_PUBLIC_PAGE_CARDS_URL,
            OPT_PUBLIC_PAGE_ENABLED,
            OPT_PUBLIC_PAGE_GENERAL_CARDS,
            OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
            OPT_PUBLIC_PAGE_KEY,
            OPT_PUBLIC_PAGE_PLAYER_CARDS,
            OPT_PUBLIC_PAGE_REGENERATE_KEY,
            OPT_PUBLIC_PAGE_REQUIRE_KEY,
            OPT_PUBLIC_PAGE_SHOW_FOOTER,
            OPT_PUBLIC_PAGE_SHOW_GAMERTAGS,
            OPT_PUBLIC_PAGE_SHOW_HEADER,
            OPT_PUBLIC_PAGE_SOURCE_VIEW,
            OPT_PUBLIC_PAGE_THEME,
            OPT_PUBLIC_PAGE_THEME_MODE,
            OPT_PUBLIC_PAGE_TITLE,
            PUBLIC_PAGE_DEFAULT_LAYOUT,
            PUBLIC_PAGE_THEME_DEFAULT,
        )
        from .public_page import (
            PUBLIC_CARD_CATALOG,
            PUBLIC_PAGE_URL,
            async_list_dashboard_views,
            installed_theme_names,
            new_page_key,
            normalize_public_base,
            public_page_base,
            public_players,
            with_key,
        )

        errors: dict[str, str] = {}
        base_url = None
        if user_input is not None:
            base_url = normalize_public_base(
                user_input.get(OPT_PUBLIC_PAGE_BASE_URL) or ""
            )
            if base_url is None:
                errors[OPT_PUBLIC_PAGE_BASE_URL] = "invalid_public_url"

        if user_input is not None and not errors:
            self._options[OPT_PUBLIC_PAGE_BASE_URL] = base_url
            self._options[OPT_NOTIFY_LINK_PUBLIC_PAGE] = user_input.get(
                OPT_NOTIFY_LINK_PUBLIC_PAGE, False
            )
            self._options[OPT_PUBLIC_PAGE_ENABLED] = user_input.get(
                OPT_PUBLIC_PAGE_ENABLED, False
            )
            self._options[OPT_PUBLIC_PAGE_TITLE] = (
                user_input.get(OPT_PUBLIC_PAGE_TITLE) or DEFAULT_PUBLIC_PAGE_TITLE
            ).strip()
            self._options[OPT_PUBLIC_PAGE_SHOW_HEADER] = user_input.get(
                OPT_PUBLIC_PAGE_SHOW_HEADER, True
            )
            self._options[OPT_PUBLIC_PAGE_SHOW_FOOTER] = user_input.get(
                OPT_PUBLIC_PAGE_SHOW_FOOTER, True
            )
            self._options[OPT_PUBLIC_PAGE_SOURCE_VIEW] = user_input.get(
                OPT_PUBLIC_PAGE_SOURCE_VIEW, PUBLIC_PAGE_DEFAULT_LAYOUT
            )
            self._options[OPT_PUBLIC_PAGE_SHOW_GAMERTAGS] = user_input.get(
                OPT_PUBLIC_PAGE_SHOW_GAMERTAGS, False
            )
            self._options[OPT_PUBLIC_PAGE_CARDS_URL] = (
                user_input.get(OPT_PUBLIC_PAGE_CARDS_URL) or ""
            ).strip()
            self._options[OPT_PUBLIC_PAGE_THEME_MODE] = user_input.get(
                OPT_PUBLIC_PAGE_THEME_MODE, DEFAULT_PUBLIC_PAGE_THEME_MODE
            )
            self._options[OPT_PUBLIC_PAGE_THEME] = user_input.get(
                OPT_PUBLIC_PAGE_THEME, PUBLIC_PAGE_THEME_DEFAULT
            )
            self._options[OPT_PUBLIC_PAGE_GENERAL_CARDS] = user_input.get(
                OPT_PUBLIC_PAGE_GENERAL_CARDS, []
            )
            self._options[OPT_PUBLIC_PAGE_PLAYER_CARDS] = user_input.get(
                OPT_PUBLIC_PAGE_PLAYER_CARDS, []
            )
            self._options[OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS] = user_input.get(
                OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
                DEFAULT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
            )
            self._options[OPT_PUBLIC_PAGE_REQUIRE_KEY] = user_input.get(
                OPT_PUBLIC_PAGE_REQUIRE_KEY, DEFAULT_PUBLIC_PAGE_REQUIRE_KEY
            )
            if user_input.get(OPT_PUBLIC_PAGE_REGENERATE_KEY) or not self._options.get(
                OPT_PUBLIC_PAGE_KEY
            ):
                self._options[OPT_PUBLIC_PAGE_KEY] = new_page_key()
            return await self._update_and_return()

        views = await async_list_dashboard_views(self.hass)
        view_options = [
            selector.SelectOptionDict(
                value=PUBLIC_PAGE_DEFAULT_LAYOUT, label="Built-in default layout"
            )
        ] + [selector.SelectOptionDict(value=v, label=label) for v, label in views]
        current_view = self._options.get(
            OPT_PUBLIC_PAGE_SOURCE_VIEW, PUBLIC_PAGE_DEFAULT_LAYOUT
        )
        if current_view not in {o["value"] for o in view_options}:
            # Previously chosen view was deleted/renamed: keep it visible
            # so saving the form doesn't silently switch layouts.
            view_options.append(
                selector.SelectOptionDict(
                    value=current_view, label=f"Missing view ({current_view})"
                )
            )

        theme_options = [
            selector.SelectOptionDict(
                value=PUBLIC_PAGE_THEME_DEFAULT,
                label="Mirrored view's theme, or Home Assistant default",
            )
        ] + [
            selector.SelectOptionDict(value=n, label=n)
            for n in installed_theme_names(self.hass)
        ]
        current_theme = self._options.get(
            OPT_PUBLIC_PAGE_THEME, PUBLIC_PAGE_THEME_DEFAULT
        )
        if current_theme not in {o["value"] for o in theme_options}:
            # Same as a missing view: don't silently switch on save.
            theme_options.append(
                selector.SelectOptionDict(
                    value=current_theme, label=f"Missing theme ({current_theme})"
                )
            )

        def _card_options(per_player: bool):
            return [
                selector.SelectOptionDict(value=card_type, label=label)
                for card_type, (label, is_per_player, _req) in (
                    PUBLIC_CARD_CATALOG.items()
                )
                if is_per_player == per_player
            ]

        shown = public_players(self._config_entry) or []
        if custom_base := public_page_base(self._config_entry):
            page_url = f"{custom_base}{PUBLIC_PAGE_URL}"
        else:
            try:
                page_url = f"{get_url(self.hass)}{PUBLIC_PAGE_URL}"
            except NoURLAvailableError:
                page_url = PUBLIC_PAGE_URL
        page_url = with_key(page_url, self._config_entry)

        schema = {
            vol.Optional(
                OPT_PUBLIC_PAGE_ENABLED,
                default=self._options.get(OPT_PUBLIC_PAGE_ENABLED, False),
            ): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_REQUIRE_KEY,
                default=self._options.get(
                    OPT_PUBLIC_PAGE_REQUIRE_KEY, DEFAULT_PUBLIC_PAGE_REQUIRE_KEY
                ),
            ): bool,
            vol.Optional(OPT_PUBLIC_PAGE_REGENERATE_KEY, default=False): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_BASE_URL,
                description={
                    "suggested_value": self._options.get(OPT_PUBLIC_PAGE_BASE_URL, "")
                },
            ): str,
            vol.Optional(
                OPT_NOTIFY_LINK_PUBLIC_PAGE,
                default=self._options.get(OPT_NOTIFY_LINK_PUBLIC_PAGE, False),
            ): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_TITLE,
                default=self._options.get(
                    OPT_PUBLIC_PAGE_TITLE, DEFAULT_PUBLIC_PAGE_TITLE
                ),
            ): str,
            vol.Optional(
                OPT_PUBLIC_PAGE_SHOW_HEADER,
                default=self._options.get(OPT_PUBLIC_PAGE_SHOW_HEADER, True),
            ): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_SHOW_FOOTER,
                default=self._options.get(OPT_PUBLIC_PAGE_SHOW_FOOTER, True),
            ): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_SOURCE_VIEW, default=current_view
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=view_options,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                OPT_PUBLIC_PAGE_GENERAL_CARDS,
                default=self._options.get(
                    OPT_PUBLIC_PAGE_GENERAL_CARDS, DEFAULT_PUBLIC_PAGE_GENERAL_CARDS
                ),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=_card_options(False),
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                OPT_PUBLIC_PAGE_PLAYER_CARDS,
                default=self._options.get(
                    OPT_PUBLIC_PAGE_PLAYER_CARDS, DEFAULT_PUBLIC_PAGE_PLAYER_CARDS
                ),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=_card_options(True),
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
                default=self._options.get(
                    OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
                    DEFAULT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS,
                ),
            ): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_THEME_MODE,
                default=self._options.get(
                    OPT_PUBLIC_PAGE_THEME_MODE, DEFAULT_PUBLIC_PAGE_THEME_MODE
                ),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value="auto", label="Auto (follow visitor's device)"
                        ),
                        selector.SelectOptionDict(value="light", label="Light"),
                        selector.SelectOptionDict(value="dark", label="Dark"),
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                OPT_PUBLIC_PAGE_THEME, default=current_theme
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=theme_options,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                OPT_PUBLIC_PAGE_SHOW_GAMERTAGS,
                default=self._options.get(OPT_PUBLIC_PAGE_SHOW_GAMERTAGS, False),
            ): bool,
            vol.Optional(
                OPT_PUBLIC_PAGE_CARDS_URL,
                description={
                    "suggested_value": self._options.get(OPT_PUBLIC_PAGE_CARDS_URL, "")
                },
            ): str,
        }
        data_schema = vol.Schema(schema)
        if errors:
            # Keep what was typed instead of reverting the form to the
            # saved options -- except Regenerate key, a one-shot action
            # that should stay unticked.
            data_schema = self.add_suggested_values_to_schema(
                data_schema,
                {
                    k: v
                    for k, v in (user_input or {}).items()
                    if k != OPT_PUBLIC_PAGE_REGENERATE_KEY
                },
            )
        return self.async_show_form(
            step_id="public_page",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "page_url": page_url,
                "players": ", ".join(shown) if shown else "none yet",
                # hassfest bans URLs in translation strings.
                "example_url": "https://gaming.example.com",
            },
        )

    async def _update_and_return(self):
        """Save the updated options to Home Assistant and return to the main menu.

        Home Assistant keeps the dict it's given as the entry's options
        without copying it, so it gets a copy. Handing over self._options
        itself made every later edit in the same Configure session change
        the live options in place: the next save then looked unchanged, so
        it neither reloaded Gaming Status nor wrote the options to disk."""
        self.hass.config_entries.async_update_entry(
            self._config_entry, options=copy.deepcopy(self._options)
        )
        return await self.async_step_init()
