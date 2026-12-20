"""Gaming Status Server's messages to Gaming Status, over MQTT.

Gaming Status Server (a Home Assistant app that lets Gaming Status Agent
report from outside the home network) and this integration talk through
the MQTT broker they already share:

* gaming_status/players (retained, published here): the player names, so
  the Server's invite form can offer them.
* gaming_status_server/state (retained, from the Server): the devices
  waiting for the owner's approval. While any are, a Repairs issue says so.
* gaming_status_server/assign/<profile> (retained, from the Server): an
  approved device whose invite named a player. Its Agent sensor is added to
  that player (or a new player is created), then the message is cleared.

Nothing here is required: without MQTT, or without a Server, none of these
messages ever arrive and Gaming Status works as it always has.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from .const import DOMAIN, OPT_PLAYERS
from .device import gsa_sources, safe_owner_slug

_LOGGER = logging.getLogger(__name__)

PLAYERS_TOPIC = "gaming_status/players"
STATE_TOPIC = "gaming_status_server/state"
ASSIGN_PREFIX = "gaming_status_server/assign/"

WAITING_ISSUE_ID = "server_devices_waiting"
ASSIGN_ISSUE_PREFIX = "server_assignment_"

# The Agent's own profile rules (PROFILE_SANITIZED): lowercase letters,
# digits and underscores only.
_PROFILE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~])")
MAX_LISTED_DEVICES = 10


def escape_markdown(text: str) -> str:
    """A device label, shown as plain text in a Repairs issue (Markdown)."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", " ".join(str(text).split()))


def waiting_devices(payload: str | bytes) -> list[dict] | None:
    """The devices in a gaming_status_server/state message, or None if it
    isn't one."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    waiting = data.get("waiting") if isinstance(data, dict) else None
    if not isinstance(waiting, list):
        return None
    return [d for d in waiting if isinstance(d, dict)]


def parse_assignment(topic: str, payload: str | bytes) -> dict | None:
    """An assignment message, checked: the topic's profile must match the
    sensor it names, so a message can only ever name that device's own
    sensor. None for an empty (cleared) or malformed message."""
    profile = topic[len(ASSIGN_PREFIX) :] if topic.startswith(ASSIGN_PREFIX) else ""
    if not _PROFILE_RE.match(profile) or not payload:
        return None
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    player = " ".join(str(data.get("player") or "").split())[:60]
    if data.get("sensor_unique_id") != f"gsa_{profile}" or not player:
        return None
    return {
        "profile": profile,
        "unique_id": f"gsa_{profile}",
        "player": player,
        "new_player": data.get("new_player") is True,
    }


def load_players(options: dict) -> dict:
    raw = options.get(OPT_PLAYERS) or "{}"
    try:
        players = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError):
        return {}
    return players if isinstance(players, dict) else {}


def find_player(players: dict, name: str) -> str | None:
    """The existing player a name refers to: exact, else by the same slug
    (so "Sam" and "sam" are one player, as the options flow insists)."""
    if name in players:
        return name
    slug = safe_owner_slug(name)
    return next((p for p in players if safe_owner_slug(p) == slug), None)


def owner_of(players: dict, entity_id: str) -> str | None:
    """The player whose Agent or custom slot already holds this sensor."""
    for name, data in players.items():
        if not isinstance(data, dict):
            continue
        if entity_id in gsa_sources(data.get("gsa")) or data.get("custom") == entity_id:
            return name
    return None


def add_to_player(players: dict, player: str, entity_id: str) -> dict:
    """A copy of players with the sensor added to that player's Agent
    sensors (created if needed), stored the way the options flow stores it:
    a plain string for one sensor, a list for several."""
    updated = {
        name: dict(data) for name, data in players.items() if isinstance(data, dict)
    }
    data = updated.setdefault(player, {})
    sources = gsa_sources(data.get("gsa"))
    if entity_id not in sources:
        sources.append(entity_id)
    data["gsa"] = sources[0] if len(sources) == 1 else sources
    return updated


class ServerLink:
    """One config entry's link to Gaming Status Server."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._unsubs: list[Callable[[], None]] = []
        # unique_id -> assignment, for sensors MQTT hasn't registered yet.
        self._waiting_for_sensor: dict[str, dict] = {}

    async def async_start(self) -> None:
        try:
            from homeassistant.components import mqtt
        except ImportError:
            return
        try:
            if not await mqtt.async_wait_for_mqtt_client(self.hass):
                return
            names = sorted(load_players(self.entry.options), key=str.lower)
            await mqtt.async_publish(
                self.hass,
                PLAYERS_TOPIC,
                json.dumps({"players": names}, ensure_ascii=False),
                qos=1,
                retain=True,
            )
            self._unsubs.append(
                await mqtt.async_subscribe(
                    self.hass, STATE_TOPIC, self._on_state, qos=1
                )
            )
            self._unsubs.append(
                await mqtt.async_subscribe(
                    self.hass, f"{ASSIGN_PREFIX}+", self._on_assign, qos=1
                )
            )
        except Exception as err:  # MQTT problems must not break setup
            _LOGGER.debug("Gaming Status: no Gaming Status Server link: %s", err)
            return
        self._unsubs.append(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry_updated
            )
        )

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            with contextlib.suppress(Exception):
                unsub()
        self._unsubs.clear()
        self._waiting_for_sensor.clear()

    # --- Devices waiting for approval -------------------------------------

    @callback
    def _on_state(self, msg: Any) -> None:
        devices = waiting_devices(msg.payload)
        if devices is None:
            return
        if not devices:
            ir.async_delete_issue(self.hass, DOMAIN, WAITING_ISSUE_ID)
            return
        labels = [
            escape_markdown(d.get("label") or d.get("profile") or "?")
            for d in devices[:MAX_LISTED_DEVICES]
        ]
        if len(devices) > MAX_LISTED_DEVICES:
            labels.append(f"+{len(devices) - MAX_LISTED_DEVICES}")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            WAITING_ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=WAITING_ISSUE_ID,
            translation_placeholders={
                "count": str(len(devices)),
                "devices": ", ".join(labels),
            },
        )

    # --- Player assignments -------------------------------------------------

    @callback
    def _on_assign(self, msg: Any) -> None:
        assignment = parse_assignment(msg.topic, msg.payload)
        if assignment is None:
            return
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", "mqtt", assignment["unique_id"]
        )
        if entity_id is None:
            # Approved, but the device hasn't connected since: its sensor
            # appears through MQTT discovery when it does.
            self._waiting_for_sensor[assignment["unique_id"]] = assignment
            return
        self.hass.async_create_task(self._async_apply(assignment, entity_id))

    @callback
    def _on_registry_updated(self, event: Event) -> None:
        if not self._waiting_for_sensor or event.data.get("action") != "create":
            return
        entity_id = event.data.get("entity_id")
        registry_entry = (
            er.async_get(self.hass).async_get(entity_id) if entity_id else None
        )
        if registry_entry is None or registry_entry.platform != "mqtt":
            return
        assignment = self._waiting_for_sensor.pop(str(registry_entry.unique_id), None)
        if assignment is not None:
            self.hass.async_create_task(
                self._async_apply(assignment, registry_entry.entity_id)
            )

    async def _async_apply(self, assignment: dict, entity_id: str) -> None:
        from homeassistant.components import mqtt

        profile = assignment["profile"]
        wanted = assignment["player"]
        players = load_players(self.entry.options)
        player = find_player(players, wanted)
        owner = owner_of(players, entity_id)

        # Clear the request first: the options update below reloads the
        # integration, and a retained request would otherwise be applied
        # again on every reload.
        await mqtt.async_publish(
            self.hass, ASSIGN_PREFIX + profile, "", qos=1, retain=True
        )

        problem = None
        if owner is not None and owner != player:
            problem = ("server_assignment_taken", {"owner": owner})
        elif player is None and not assignment["new_player"]:
            problem = ("server_assignment_no_player", {})
        if problem is not None:
            key, extra = problem
            _LOGGER.warning(
                "Gaming Status Server asked to add %s to player %s; not done (%s)",
                entity_id,
                wanted,
                key,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ASSIGN_ISSUE_PREFIX + profile,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
                translation_placeholders={
                    "sensor": entity_id,
                    "player": escape_markdown(wanted),
                    **{k: escape_markdown(v) for k, v in extra.items()},
                },
            )
            return

        ir.async_delete_issue(self.hass, DOMAIN, ASSIGN_ISSUE_PREFIX + profile)
        if owner is not None:
            return  # already that player's
        target = player or wanted
        updated = add_to_player(players, target, entity_id)
        raw = self.entry.options.get(OPT_PLAYERS)
        new_value: Any = (
            json.dumps(updated, indent=2, ensure_ascii=False)
            if isinstance(raw, str) or raw is None
            else updated
        )
        _LOGGER.info(
            "Gaming Status Server: added %s to %s player %s",
            entity_id,
            "existing" if player else "new",
            target,
        )
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, OPT_PLAYERS: new_value}
        )
