"""Sharing players with friends, through Gaming Status Server.

Gaming Status Server links its owner's Server with friends' Servers (see
its PROTOCOL.md, "Friends"). This module is the integration's side of
that, over the MQTT broker the two share:

* gaming_status_server/sharing (retained, from the Server): the players
  shared with at least one friend. Only their sensors are published.
* gaming_status/share/<slug>/<object_id> (retained, published here): one
  sensor of a shared player, filtered exactly like the public page (no
  credentials, account IDs, or parental controls). The Server sends each
  friend only the players its owner chose for them, and removes gamertags
  unless the owner chose to share them.
* gaming_status_server/friends (retained, from the Server): each friend,
  whether their Server is connected, and which of their players the owner
  added (in the Server's web UI).
* gaming_status/share_art/<sha256> and gaming_status_server/friend_art/
  <ref>/<sha256>: artwork that has no public source; see shared_art.py.
* gaming_status_server/friends/<ref>/<slug>/<object_id> (retained, from the
  Server): one sensor of a friend's player. Each becomes a read-only entity
  on a "Sam" device, connected via the friend's "Alex" device and named
  like a player's own sensors (sensor.gaming_status_shared_alex_sam_master),
  so the cards show friends' players the same way as household ones.

Friends' players count like household ones: Players Online and Anyone
Gaming include them (all_masters and async_track_masters), the notifier
watches them, and their new unlocks fire gaming_status_achievement_unlocked.
Each player's notification settings (Configure, Friends' Players) are kept
here, apart from the household's, for 30 days after the player was last
seen. Each friend also gets a connectivity sensor,
binary_sensor.gaming_status_friend_<name>, showing whether their Server is
connected.

Nothing here runs without a Server: without these messages, nothing is
published and no entities are created.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ACHIEVEMENT_EVENT_MAX_AGE_MINUTES,
    DOMAIN,
    EVENT_ACHIEVEMENT_UNLOCKED,
)
from .device import safe_owner_slug
from .shared_art import (
    ART_PREFIX,
    FRIEND_ART_PREFIX,
    SWEEP_INTERVAL,
    IncomingArt,
    OutgoingArt,
    PublishFailedError,
    art_paths,
    strip_version,
)

_LOGGER = logging.getLogger(__name__)

SHARING_TOPIC = "gaming_status_server/sharing"
SHARE_PREFIX = "gaming_status/share/"
FRIENDS_TOPIC = "gaming_status_server/friends"
FRIENDS_PREFIX = "gaming_status_server/friends/"

# Where sensor.py and binary_sensor.py leave their add-entities callbacks.
ADD_ENTITIES_KEY = "shared_player_add_entities"
# Where the running SharedPlayers is kept, for the notifier, the hub sensors,
# and the options flow.
INSTANCE_KEY = "shared_players"
# Sent when friends' players come or go, or are renamed.
SIGNAL_SHARED_PLAYERS = f"{DOMAIN}_shared_players_changed"

# Notification settings for friends' players (the same fields as a
# household player's), kept this long after the player was last here.
NOTIFY_FIELDS = (
    "notify_start_destinations",
    "notify_end_destinations",
    "notify_achievement_destinations",
    "notify_together_destinations",
)
# Whether notifications name the friend too: "Sam (Alex) started playing".
INCLUDE_FRIEND_NAME = "include_friend_name"
SETTINGS_KEEP_DAYS = 30
# What one friend's player can announce. A normal update has up to about 30.
MAX_UNLOCKS_READ = 100
MAX_UNLOCKS_PER_HOUR = 100
STORE_VERSION = 1

# Publishing waits this long, so a burst of changes goes out once.
PUBLISH_DELAY = 2.0
# A shared sensor is kept under this size. Mosquitto 2.1 disconnects a
# client that sends a packet over 2,000,000 bytes (its default
# max_packet_size), which drops everything else in flight; the Server takes
# sensors up to 1 MiB. A larger sensor's longest lists are shortened to fit.
MAX_SENSOR_BYTES = 1_000_000
# After a publish the broker didn't take, the rest waits this long.
RETRY_DELAY = 30.0
MAX_NAME = 60
MAX_STATE = 255

_REF_RE = re.compile(r"^[0-9a-f]{8}$")
_OBJECT_RE = re.compile(r"^(sensor|binary_sensor)\.[a-z0-9_]{1,100}$")
_VERSION_SUFFIX_RE = re.compile(r"_v\d+$")
# Material Design icons, and Gaming Status's own platform icons.
_ICON_RE = re.compile(r"^(mdi|gaming-status):[a-z0-9-]{1,64}$")
# Attributes Home Assistant sets from an entity's own properties; a shared
# sensor takes the ones it can use from the sender's and drops the rest.
_RESERVED_ATTRS = frozenset(
    {
        "friendly_name",
        "icon",
        "entity_picture",
        "unit_of_measurement",
        "device_class",
        "state_class",
        "supported_features",
        "attribution",
        "assumed_state",
        "restored",
        "options",
    }
)


# --- Pure helpers ------------------------------------------------------------


def object_id_for(entity_id: str, unique_id: str | None, slug: str) -> str | None:
    """How one of a player's entities is named when shared: its domain and
    its name after the player's prefix, such as sensor.master. Taken from
    the entity ID, or from the unique ID if the entity was renamed. None if
    neither follows Gaming Status's naming."""
    domain, _, name = entity_id.partition(".")
    if domain not in ("sensor", "binary_sensor"):
        return None
    prefix = f"gaming_status_{slug}_"
    suffix = None
    if name.startswith(prefix):
        suffix = name[len(prefix) :]
    elif unique_id and unique_id.startswith(prefix):
        suffix = _VERSION_SUFFIX_RE.sub("", unique_id[len(prefix) :])
    if not suffix:
        return None
    object_id = f"{domain}.{suffix}"
    return object_id if _OBJECT_RE.match(object_id) else None


def parse_names(payload: str | bytes) -> list[str] | None:
    """The player names in a gaming_status_server/sharing message."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    names = data.get("players") if isinstance(data, dict) else None
    if not isinstance(names, list):
        return None
    return [n for n in names if isinstance(n, str) and n.strip()]


def _clean_name(value: object) -> str:
    return " ".join(str(value or "").split())[:MAX_NAME]


def parse_index(payload: str | bytes) -> dict[str, dict] | None:
    """The friends in a gaming_status_server/friends message, by ref."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    friends = data.get("friends") if isinstance(data, dict) else None
    if not isinstance(friends, list):
        return None
    result: dict[str, dict] = {}
    for f in friends:
        if not isinstance(f, dict) or not isinstance(f.get("ref"), str):
            continue
        if not _REF_RE.match(f["ref"]):
            continue
        listed = f.get("players")
        players = listed if isinstance(listed, list) else []
        result[f["ref"]] = {
            "label": _clean_name(f.get("label")) or "Friend",
            "connected": f.get("connected") is True,
            "players": [_clean_name(p) for p in players if _clean_name(p)],
        }
    return result


def parse_friend_sensor(
    topic: str, payload: str | bytes
) -> tuple[str, str, str, dict | None] | None:
    """(ref, player, object_id, data) for a friend's sensor; data is None
    when the sensor was removed. None for anything else."""
    if not topic.startswith(FRIENDS_PREFIX):
        return None
    parts = topic[len(FRIENDS_PREFIX) :].split("/")
    if len(parts) != 3 or not _REF_RE.match(parts[0]) or not _OBJECT_RE.match(parts[2]):
        return None
    ref, topic_slug, object_id = parts
    if not payload:
        return ref, topic_slug, object_id, None
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("object_id") != object_id:
        return None
    player = _clean_name(data.get("player"))
    if not player:
        return None
    return ref, player, object_id, data


def shared_ids(
    ref: str, friend_label: str, player: str, object_id: str
) -> tuple[str, str]:
    """(entity_id, unique_id) for a friend's player's sensor. The entity ID
    is named like a household player's, so the cards find it; the unique ID
    uses the friendship's ref, so it never clashes."""
    domain, _, suffix = object_id.partition(".")
    player_slug = safe_owner_slug(player)
    friend_slug = safe_owner_slug(friend_label)
    return (
        f"{domain}.gaming_status_shared_{friend_slug}_{player_slug}_{suffix}",
        f"gaming_status_shared_{ref}_{player_slug}_{suffix}",
    )


def device_identifier(ref: str, player: str) -> tuple[str, str]:
    return (DOMAIN, f"shared_{ref}_{safe_owner_slug(player)}")


def friend_identifier(ref: str) -> tuple[str, str]:
    """The device for one friend: their connectivity sensor, and what their
    players' devices are connected through."""
    return (DOMAIN, f"friend_{ref}")


def friend_device_info(ref: str, label: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={friend_identifier(ref)},
        name=label,
        manufacturer="Gaming Status",
        model="Friend's Gaming Status Server",
    )


def entity_name(friendly_name: str, player: str, object_id: str) -> str | None:
    """A shared entity's name within its player's device: the sender's name
    without the player's name in front ("Sam Game Library" -> "Game
    Library"), or None for the entity named only for the player, such as
    one called just "Sam"."""
    if not friendly_name:
        return object_id.partition(".")[2].replace("_", " ").title()
    if friendly_name.casefold() == player.casefold():
        return None
    prefix = f"{player} "
    if friendly_name.casefold().startswith(prefix.casefold()):
        return friendly_name[len(prefix) :].strip() or None
    return friendly_name


def is_library(object_id: str) -> bool:
    return object_id.partition(".")[2].startswith("library")


def fit_message(message: dict, limit: int) -> str | None:
    """A shared sensor's message as JSON of at most limit bytes, or None if
    it can't be made to fit.

    While it's too large, its largest attribute is shortened: a list keeps
    its first half (Gaming Status keeps lists newest first) and a dict its
    last half (play history is by date, oldest first). A value that can't be
    halved is dropped. Images no longer used are dropped from its art."""
    from homeassistant.helpers.json import json_dumps

    payload = json_dumps(message)
    attributes = message.get("attributes")
    if not isinstance(attributes, dict):
        return payload if len(payload.encode()) <= limit else None
    while len(payload.encode()) > limit:
        if not attributes:
            return None
        key = max(attributes, key=lambda k: len(json_dumps(attributes[k])))
        value = attributes[key]
        if isinstance(value, list) and len(value) > 1:
            attributes[key] = value[: len(value) // 2]
        elif isinstance(value, dict) and len(value) > 1:
            items = list(value.items())
            attributes[key] = dict(items[len(items) // 2 :])
        else:
            del attributes[key]
        art = message.get("art")
        if isinstance(art, dict):
            used = {strip_version(p) for p in art_paths(attributes)}
            message["art"] = {k: v for k, v in art.items() if k in used}
            if not message["art"]:
                del message["art"]
        payload = json_dumps(message)
    return payload


def content_digest(message: dict) -> str:
    """What a shared sensor holds, leaving out when it was written; the
    Server compares sensors the same way."""
    import hashlib

    content = {k: message[k] for k in ("state", "attributes", "art") if k in message}
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def player_key(ref: str, player: str) -> str:
    """Where a friend's player's settings are kept: by friendship, so they
    survive the friend being renamed."""
    return f"{ref}/{player}"


def display_name(player: str, friend_label: str) -> str:
    return f"{player} ({friend_label})"


def unlock_id(entry: dict) -> tuple:
    return (entry.get("game"), entry.get("console"), entry.get("name"))


def readable_unlocks(entries: object) -> list[dict]:
    """The unlocks in a friend's list that are what they should be. Newest
    first, so a list that's too long only loses old ones."""
    if not isinstance(entries, list):
        return []
    return [
        e
        for e in entries[:MAX_UNLOCKS_READ]
        if isinstance(e, dict)
        and all(isinstance(part, str | None) for part in unlock_id(e))
    ]


def recent_unlock(entry: dict, now: Any = None) -> bool:
    """Whether an unlock is recent enough for an event, with the same age
    limit as a household player's."""
    unlocked = dt_util.parse_datetime(str(entry.get("unlocked_at") or ""))
    if unlocked is None:
        return False
    if unlocked.tzinfo is None:
        unlocked = unlocked.replace(tzinfo=dt_util.UTC)
    now = now or dt_util.utcnow()
    age = (now - unlocked).total_seconds() / 60
    return -5 <= age <= ACHIEVEMENT_EVENT_MAX_AGE_MINUTES


def get_shared(hass: HomeAssistant) -> SharedPlayers | None:
    """The running SharedPlayers, if Gaming Status Server is set up."""
    return hass.data.get(DOMAIN, {}).get(INSTANCE_KEY)


def all_masters(hass: HomeAssistant, own: list[str]) -> list[str]:
    """The household's master sensors, then friends' players'."""
    shared = get_shared(hass)
    friends = list(shared.players()) if shared else []
    return list(own) + [e for e in friends if e not in own]


@callback
def async_track_masters(
    hass: HomeAssistant, own: list[str], action: Callable[[Event | None], Any]
) -> Callable[[], None]:
    """Call action with each state change of a master sensor, household or
    friend's, and with None when friends' players come or go. Returns the
    function that stops it."""
    from homeassistant.helpers.event import async_track_state_change_event

    tracking: list[Callable[[], None]] = []

    @callback
    def _track() -> None:
        while tracking:
            tracking.pop()()
        masters = all_masters(hass, own)
        if masters:
            tracking.append(async_track_state_change_event(hass, masters, action))

    @callback
    def _changed() -> None:
        _track()
        result = action(None)
        if asyncio.iscoroutine(result):
            hass.async_create_task(result)

    _track()
    stop_signal = async_dispatcher_connect(hass, SIGNAL_SHARED_PLAYERS, _changed)

    @callback
    def _stop() -> None:
        stop_signal()
        while tracking:
            tracking.pop()()

    return _stop


# --- Entities ----------------------------------------------------------------


class _SharedEntity(Entity):
    """A read-only copy of one of a friend's player's sensors."""

    _attr_should_poll = False
    # Named within its device, "Sam", as a household player's are: the
    # device page shows "Game Library" and the full name is "Sam Game
    # Library". The device is connected via the friend's, which says whose
    # it is.
    _attr_has_entity_name = True
    # The sender keeps the history (play history and recent sessions are in
    # the attributes); recording a copy here would only fill the database.
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(
        self, ref: str, friend_label: str, player: str, object_id: str
    ) -> None:
        self.ref = ref
        self.player = player
        self.object_id = object_id
        self.entity_id, self._attr_unique_id = shared_ids(
            ref, friend_label, player, object_id
        )
        identifier = device_identifier(ref, player)
        self._attr_device_info = DeviceInfo(
            identifiers={identifier},
            name=player,
            manufacturer="Gaming Status",
            model="Shared player",
            via_device=friend_identifier(ref),
        )
        self._connected = True
        self._state: Any = None
        self._sender_available = True

    def apply(self, data: dict, friend_label: str) -> None:
        attrs = data.get("attributes")
        attrs = attrs if isinstance(attrs, dict) else {}
        self._attr_name = entity_name(
            _clean_name(attrs.get("friendly_name")), self.player, self.object_id
        )
        icon = attrs.get("icon")
        self._attr_icon = (
            icon if isinstance(icon, str) and _ICON_RE.match(icon) else None
        )
        picture = attrs.get("entity_picture")
        self._attr_entity_picture = (
            picture if isinstance(picture, str) and picture else None
        )
        extra = {k: v for k, v in attrs.items() if k not in _RESERVED_ATTRS}
        extra["shared_from"] = friend_label
        self._attr_extra_state_attributes = extra
        state = data.get("state")
        self._sender_available = state != "unavailable"
        self._state = (
            None
            if state in (None, "unknown", "unavailable")
            else str(state)[:MAX_STATE]
        )
        self._apply_state(attrs)

    def _apply_state(self, attrs: dict) -> None:
        raise NotImplementedError

    @property
    def available(self) -> bool:
        return self._connected and self._sender_available

    @callback
    def set_connected(self, connected: bool) -> None:
        if connected != self._connected:
            self._connected = connected
            if self.hass is not None:
                self.async_write_ha_state()

    @callback
    def update(self, data: dict, friend_label: str) -> None:
        self.apply(data, friend_label)
        if self.hass is not None:
            self.async_write_ha_state()


def _number(value: str) -> int | float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() and "." not in value else number


class SharedBinarySensor(_SharedEntity, BinarySensorEntity):
    def _apply_state(self, attrs: dict) -> None:  # noqa: ARG002 - same signature as SharedSensor's
        self._attr_is_on = None if self._state is None else self._state == "on"


class SharedSensor(_SharedEntity, SensorEntity):
    def _apply_state(self, attrs: dict) -> None:
        # A unit only with a number: Home Assistant refuses a sensor whose
        # state isn't numeric but has a unit.
        unit = attrs.get("unit_of_measurement")
        number = _number(self._state) if isinstance(unit, str) and self._state else None
        if number is not None:
            self._attr_native_value = number
            self._attr_native_unit_of_measurement = unit
        else:
            self._attr_native_value = self._state
            self._attr_native_unit_of_measurement = None


class FriendConnection(BinarySensorEntity):
    """Whether a friend's Gaming Status Server is connected to this one."""

    _attr_should_poll = False
    # "Server", on the friend's device: "Alex Server".
    _attr_has_entity_name = True
    _attr_name = "Server"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_icon = "mdi:account-network"

    def __init__(self, ref: str, friend: dict) -> None:
        self.ref = ref
        self.entity_id = (
            f"binary_sensor.gaming_status_friend_{safe_owner_slug(friend['label'])}"
        )
        self._attr_unique_id = f"gaming_status_friend_{ref}"
        self._attr_device_info = friend_device_info(ref, friend["label"])
        self.apply(friend)

    def apply(self, friend: dict) -> None:
        self._attr_is_on = friend["connected"]
        self._attr_extra_state_attributes = {
            "friend": friend["label"],
            "players": list(friend["players"]),
        }

    @callback
    def update(self, friend: dict) -> None:
        self.apply(friend)
        if self.hass is not None:
            self.async_write_ha_state()


def make_entity(
    ref: str, friend_label: str, player: str, object_id: str, data: dict
) -> _SharedEntity:
    """The right entity class for object_id, filled from data."""
    cls = SharedBinarySensor if object_id.startswith("binary_sensor.") else SharedSensor
    entity: _SharedEntity = cls(ref, friend_label, player, object_id)
    entity.apply(data, friend_label)
    return entity


# --- The link ------------------------------------------------------------------


class SharedPlayers:
    """One config entry's sharing, both ways."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._mqtt: Any = None
        self._unsubs: list[Callable[[], None]] = []
        # Outgoing: shared player name -> {entity_id: object_id}.
        self._shared: dict[str, dict[str, str]] = {}
        self._tracking: Callable[[], None] | None = None
        self._pending: set[str] = set()
        self._flush_timer: Callable[[], None] | None = None
        self._retry_timer: Callable[[], None] | None = None
        # Whether the last publish failed, so it's logged once, not each try.
        self._failing = False
        # Retained share topics this instance publishes, and ones seen on
        # the broker (left over from players no longer shared).
        self._published: set[str] = set()
        self._seen: set[str] = set()
        # What each share topic holds (content_digest), so an unchanged
        # sensor isn't published again, after a restart for example.
        self._digests: dict[str, str] = {}
        # The state and art each topic was last published from: when
        # neither changed, it isn't encoded again to find that out.
        self._last_input: dict[str, tuple[Any, dict]] = {}
        self._sharing_known = False
        self._flush_lock = asyncio.Lock()
        self._flushed_once = False
        self._out_art = OutgoingArt(hass, self._send)
        # The images each published topic uses, and images on the broker
        # from before (cleared once nothing uses them).
        self._topic_art: dict[str, set[str]] = {}
        self._seen_art: set[str] = set()
        # Incoming.
        self._friends: dict[str, dict] | None = None
        self._entities: dict[tuple[str, str, str], _SharedEntity] = {}
        self._waiting: dict[tuple[str, str, str], dict] = {}
        # A friend's sensor topic -> the entity it fills, for removals
        # (an empty payload has no player name to go by).
        self._topics: dict[str, tuple[str, str, str]] = {}
        self._in_art = IncomingArt(hass)
        # Updates waiting for their artwork, and the shared images each
        # friend's sensor uses.
        self._resolving: dict[tuple[str, str, str], asyncio.Task] = {}
        self._files: dict[tuple[str, str, str], set[str]] = {}
        # Each friend's connectivity sensor, by ref.
        self._connections: dict[str, FriendConnection] = {}
        # Unlocks already seen on each friend's player's master sensor.
        self._unlocks: dict[tuple[str, str], set[tuple]] = {}
        # When each one's unlocks were announced, for the last hour.
        self._announced: dict[tuple[str, str], list[datetime]] = {}
        # Clean-ups skipped in a row (see _sweep_art).
        self._sweeps_skipped = 0
        # What the notifier and hub sensors were last told.
        self._snapshot: dict[str, tuple] = {}
        # Notification settings for friends' players, by player_key.
        self._store: Store = Store(
            hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.shared_players"
        )
        self._settings: dict[str, dict] = {}

    async def async_start(self, mqtt: Any) -> None:
        self._mqtt = mqtt
        await self._async_load_settings()
        self.hass.data.setdefault(DOMAIN, {})[INSTANCE_KEY] = self
        await self._in_art.async_start()
        from homeassistant.helpers.event import async_track_time_interval

        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._sweep_art,
                timedelta(seconds=SWEEP_INTERVAL),
                name="Gaming Status shared image clean-up",
            )
        )
        for topic, handler, encoding in (
            (SHARING_TOPIC, self._on_sharing, "utf-8"),
            (f"{SHARE_PREFIX}#", self._on_own_share, "utf-8"),
            (f"{ART_PREFIX}+", self._on_own_art, None),
            (FRIENDS_TOPIC, self._on_index, "utf-8"),
            (f"{FRIENDS_PREFIX}+/+/+", self._on_friend_sensor, "utf-8"),
            (f"{FRIEND_ART_PREFIX}+/+", self._on_friend_art, None),
        ):
            self._unsubs.append(
                await mqtt.async_subscribe(
                    self.hass, topic, handler, qos=1, encoding=encoding
                )
            )

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            with contextlib.suppress(Exception):
                unsub()
        self._unsubs.clear()
        if self._tracking:
            self._tracking()
            self._tracking = None
        if self._flush_timer:
            self._flush_timer()
            self._flush_timer = None
        if self._retry_timer:
            self._retry_timer()
            self._retry_timer = None
        for task in self._resolving.values():
            task.cancel()
        self._resolving.clear()
        self._in_art.stop()
        self._entities.clear()
        self._connections.clear()
        if self.hass.data.get(DOMAIN, {}).get(INSTANCE_KEY) is self:
            self.hass.data[DOMAIN].pop(INSTANCE_KEY)
        if self._snapshot:
            self._snapshot = {}
            async_dispatcher_send(self.hass, SIGNAL_SHARED_PLAYERS)

    async def _send(self, topic: str, payload: str | bytes) -> bool:
        """Publish and wait for the broker to take it. False if it didn't,
        for example while the connection is down."""
        try:
            await self._mqtt.async_publish(
                self.hass, topic, payload, qos=1, retain=True
            )
        except Exception as err:
            _LOGGER.debug("Gaming Status: Couldn't publish %s: %s", topic, err)
            return False
        return True

    def _publish(self, topic: str, payload: str) -> None:
        """Publish without waiting, for clearing a topic. One that isn't
        cleared now is cleared as a leftover after the next restart."""
        self.hass.async_create_task(self._send(topic, payload))

    # --- Outgoing: this household's shared players ---------------------------

    @callback
    def _on_sharing(self, msg: Any) -> None:
        names = parse_names(msg.payload)
        if names is None:
            return
        from .server_link import find_player, load_players

        players = load_players(self.entry.options)
        wanted = {p for p in (find_player(players, n) for n in names) if p}
        for name in [n for n in self._shared if n not in wanted]:
            for object_id in self._shared.pop(name).values():
                self._clear(self._topic(name, object_id))
        for name in sorted(wanted - set(self._shared)):
            self._shared[name] = self._player_entities(name)
            self._pending.update(self._shared[name])
        self._sharing_known = True
        self._track()
        self._clear_leftovers()
        self._flush()

    def _player_entities(self, name: str) -> dict[str, str]:
        from homeassistant.helpers import entity_registry as er

        from .public_page import _player_entity_ids

        registry = er.async_get(self.hass)
        slug = safe_owner_slug(name)
        result = {}
        for entity_id in _player_entity_ids(self.hass, name):
            entry = registry.async_get(entity_id)
            if entry and entry.entity_category is not None:
                # Diagnostic and settings entities, such as when a game
                # library last synced, only matter on the owner's side.
                continue
            object_id = object_id_for(
                entity_id, entry.unique_id if entry else None, slug
            )
            if object_id:
                result[entity_id] = object_id
        return result

    @staticmethod
    def _topic(name: str, object_id: str) -> str:
        return f"{SHARE_PREFIX}{safe_owner_slug(name)}/{object_id}"

    def _clear(self, topic: str) -> None:
        self._digests.pop(topic, None)
        self._last_input.pop(topic, None)
        self._published.discard(topic)
        self._seen.discard(topic)
        self._topic_art.pop(topic, None)
        self._publish(topic, "")

    def _track(self) -> None:
        from homeassistant.helpers.event import async_track_state_change_event

        if self._tracking:
            self._tracking()
            self._tracking = None
        entity_ids = [e for ids in self._shared.values() for e in ids]
        if entity_ids:
            self._tracking = async_track_state_change_event(
                self.hass, entity_ids, self._on_state_change
            )

    @callback
    def _on_state_change(self, event: Event) -> None:
        self._pending.add(event.data["entity_id"])
        if self._flush_timer is None:
            from homeassistant.helpers.event import async_call_later

            self._flush_timer = async_call_later(
                self.hass, PUBLISH_DELAY, self._timer_flush
            )

    @callback
    def _timer_flush(self, _now: Any) -> None:
        self._flush_timer = None
        self._flush()

    @callback
    def _flush(self) -> None:
        self.hass.async_create_task(self._async_flush())

    @callback
    def _retry_flush(self, _now: Any) -> None:
        self._retry_timer = None
        self._flush()

    async def _async_flush(self) -> None:
        async with self._flush_lock:
            pending, self._pending = self._pending, set()
            work = [
                (name, entity_id, entities[entity_id])
                for name, entities in list(self._shared.items())
                for entity_id in sorted(pending & set(entities))
            ]
            self._out_art.begin_pass()
            for index, (name, entity_id, object_id) in enumerate(work):
                if name not in self._shared:
                    continue  # stopped sharing while this pass ran
                # One sensor that can't be shared mustn't stop the rest:
                # players are published in turn, so everything after it
                # would wait until it changed.
                try:
                    sent = await self._publish_sensor(name, entity_id, object_id)
                except PublishFailedError:
                    sent = False
                except Exception:
                    _LOGGER.warning(
                        "Gaming Status: Couldn't share %s with friends",
                        entity_id,
                        exc_info=True,
                    )
                    continue
                if not sent:
                    # The broker didn't take it: this one and the rest are
                    # tried again shortly, instead of counted as sent.
                    self._pending.update(e for _, e, _ in work[index:])
                    self._retry_later()
                    return
            if self._failing:
                self._failing = False
                _LOGGER.info("Gaming Status: Sharing with friends is publishing again")
            self._flushed_once = True
            self._clear_art_leftovers()

    def _retry_later(self) -> None:
        if not self._failing:
            self._failing = True
            _LOGGER.warning(
                "Gaming Status: Couldn't publish players shared with friends to "
                "the MQTT broker; trying again every %d s",
                RETRY_DELAY,
            )
        if self._retry_timer is None:
            from homeassistant.helpers.event import async_call_later

            self._retry_timer = async_call_later(
                self.hass, RETRY_DELAY, self._retry_flush
            )

    async def _publish_sensor(self, name: str, entity_id: str, object_id: str) -> bool:
        """Publish one shared sensor if it changed. False only if the broker
        didn't take it."""
        from homeassistant.helpers.json import json_dumps

        from .public_page import _filter_attrs

        topic = self._topic(name, object_id)
        state = self.hass.states.get(entity_id)
        if state is None:
            if topic in self._published:
                self._clear(topic)
            return True
        # Gamertags are kept here: the Server removes them for each friend
        # the owner didn't choose to share them with.
        attributes = _filter_attrs(dict(state.attributes), True, None)
        art = await self._out_art.art_map(attributes, library=is_library(object_id))
        if name not in self._shared:
            return True  # stopped sharing while reading artwork
        message = {
            "player": name,
            "object_id": object_id,
            "state": state.state,
            "attributes": attributes,
            "last_changed": state.last_changed.isoformat(),
            "last_updated": state.last_updated.isoformat(),
        }
        if art:
            message["art"] = art
        last = self._last_input.get(topic)
        if (
            last is not None
            and last[0] is state
            and last[1] == art
            and topic in self._published
            and topic in self._digests
        ):
            return True  # the same state and images as last time
        # Home Assistant's encoder, which takes what attributes can hold
        # (dates, sets, number keys); the fingerprint is taken from what it
        # wrote, so it matches a copy read back from the broker.

        def _encode() -> tuple[str, dict]:
            text = json_dumps(message)
            return text, json.loads(text)

        # A large library takes a while.
        payload, sent_message = (
            await self.hass.async_add_executor_job(_encode)
            if is_library(object_id)
            else _encode()
        )
        if name not in self._shared:
            return True  # stopped sharing meanwhile
        if len(payload.encode()) > MAX_SENSOR_BYTES:
            fitted = fit_message(sent_message, MAX_SENSOR_BYTES)
            if fitted is None:
                _LOGGER.warning(
                    "Gaming Status: %s is too large to share with friends", entity_id
                )
                return True
            payload = fitted
            sent_message = json.loads(payload)
        digest = content_digest(sent_message)
        art_hashes = {
            e["hash"]
            for e in (sent_message.get("art") or {}).values()
            if isinstance(e, dict) and "hash" in e
        }
        if self._digests.get(topic) == digest:
            self._published.add(topic)
            self._topic_art[topic] = art_hashes
            self._last_input[topic] = (state, art)
            return True  # unchanged
        if not await self._send(topic, payload):
            return False
        if name not in self._shared:
            # Stopped sharing while it was sent: take it back down.
            self._publish(topic, "")
            return True
        self._published.add(topic)
        self._digests[topic] = digest
        self._topic_art[topic] = art_hashes
        self._last_input[topic] = (state, art)
        return True

    @callback
    def _on_own_art(self, msg: Any) -> None:
        if msg.payload:
            self._seen_art.add(msg.topic[len(ART_PREFIX) :])
            self._clear_art_leftovers()

    def _clear_art_leftovers(self) -> None:
        """Clear published images no shared sensor uses anymore."""
        if not self._sharing_known or not self._flushed_once:
            return
        used = set().union(*self._topic_art.values()) if self._topic_art else set()
        for digest in (self._out_art.published | self._seen_art) - used:
            self._out_art.published.discard(digest)
            self._seen_art.discard(digest)
            self._publish(f"{ART_PREFIX}{digest}", "")

    @callback
    def _on_own_share(self, msg: Any) -> None:
        if msg.payload:
            self._seen.add(msg.topic)
            if msg.topic not in self._digests:
                with contextlib.suppress(TypeError, ValueError):
                    retained = json.loads(msg.payload)
                    if isinstance(retained, dict):
                        self._digests[msg.topic] = content_digest(retained)
            self._clear_leftovers()

    def _clear_leftovers(self) -> None:
        """Clear share topics left on the broker by players that are no
        longer shared (or were renamed or removed while Home Assistant was
        off), once the Server has said which players are shared."""
        if not self._sharing_known:
            return
        current = {
            self._topic(n, o) for n, ids in self._shared.items() for o in ids.values()
        }
        for topic in list(self._seen - current - self._published):
            self._clear(topic)
        self._clear_art_leftovers()

    # --- Incoming: friends' players -------------------------------------------

    @callback
    def _on_index(self, msg: Any) -> None:
        friends = parse_index(msg.payload)
        if friends is None:
            return
        first = self._friends is None
        self._friends = friends
        for key, entity in list(self._entities.items()):
            ref, player, _ = key
            friend = friends.get(ref)
            if friend is None or player not in friend["players"]:
                self._remove(key)
            else:
                entity.set_connected(friend["connected"])
        # Before any player is added: their devices are connected via the
        # friend's.
        self._update_connections(friends)
        for key, data in list(self._waiting.items()):
            self._waiting.pop(key)
            self._received(key, data)
        if first:
            self._remove_orphans()
        self._changed()

    @callback
    def _on_friend_sensor(self, msg: Any) -> None:
        parsed = parse_friend_sensor(msg.topic, msg.payload)
        if parsed is None:
            return
        ref, player, object_id, data = parsed
        if data is None:
            key = self._topics.pop(msg.topic, None)
            if key is not None:
                self._waiting.pop(key, None)
                self._remove(key)
            return
        key = (ref, player, object_id)
        self._topics[msg.topic] = key
        self._received(key, data)

    @callback
    def _on_friend_art(self, msg: Any) -> None:
        if msg.payload:
            self.hass.async_create_task(self._in_art.received(msg.topic, msg.payload))

    def _received(self, key: tuple[str, str, str], data: dict) -> None:
        ref, player, _ = key
        if self._friends is None:
            self._waiting[key] = data
            return
        friend = self._friends.get(ref)
        if friend is None or player not in friend["players"]:
            return
        # A newer update replaces one still waiting for its artwork.
        old = self._resolving.pop(key, None)
        if old is not None:
            old.cancel()
        self._resolving[key] = self.hass.async_create_task(
            self._resolve_and_apply(key, data), eager_start=True
        )

    async def _resolve_and_apply(self, key: tuple[str, str, str], data: dict) -> None:
        try:
            await self._resolve_and_apply_one(key, data)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning(
                "Gaming Status: Couldn't add %s's %s from a friend",
                key[1],
                key[2],
                exc_info=True,
            )

    async def _resolve_and_apply_one(
        self, key: tuple[str, str, str], data: dict
    ) -> None:
        attributes = data.get("attributes")
        resolved = await self._in_art.resolve(
            key[0],
            attributes if isinstance(attributes, dict) else {},
            data.get("art"),
            library=is_library(key[2]),
        )
        if self._resolving.get(key) is asyncio.current_task():
            self._resolving.pop(key)
        self._apply(key, {**data, "attributes": resolved})

    def _apply(self, key: tuple[str, str, str], data: dict) -> None:
        ref, player, object_id = key
        friend = (self._friends or {}).get(ref)
        if friend is None or player not in friend["players"]:
            return
        before = self._files.get(key, set())
        self._files[key] = IncomingArt.files_used(data["attributes"])
        self._forget_files(before - self._files[key])
        entity = self._entities.get(key)
        if entity is not None:
            entity.update(data, friend["label"])
            if object_id == "sensor.master":
                self._check_unlocks(key, entity, friend, data["attributes"])
            return
        add = (
            self.hass.data.get(DOMAIN, {})
            .get(ADD_ENTITIES_KEY, {})
            .get(object_id.partition(".")[0])
        )
        if add is None:
            return
        entity = make_entity(ref, friend["label"], player, object_id, data)
        entity.set_connected(friend["connected"])
        self._entities[key] = entity
        add([entity])
        if object_id == "sensor.master":
            self._check_unlocks(key, entity, friend, data["attributes"])
        self._changed()

    def _remove(self, key: tuple[str, str, str]) -> None:
        from homeassistant.helpers import entity_registry as er

        task = self._resolving.pop(key, None)
        if task is not None:
            task.cancel()
        self._forget_files(self._files.pop(key, set()))
        entity = self._entities.pop(key, None)
        if entity is None:
            return
        if key[2] == "sensor.master":
            self._unlocks.pop((key[0], key[1]), None)
            self._changed()
        registry = er.async_get(self.hass)
        if registry.async_get(entity.entity_id):
            registry.async_remove(entity.entity_id)
        elif entity.hass is not None:
            self.hass.async_create_task(entity.async_remove())
        ref, player, _ = key
        if not any(k[0] == ref and k[1] == player for k in self._entities):
            self._remove_device(device_identifier(ref, player))

    async def _sweep_art(self, _now: Any = None) -> None:
        """Remove friends' images that no player uses. Skipped while
        artwork is still being worked out, since its images aren't counted
        as used yet -- but not for good, or a friend's sensor that updates all
        the time would keep every image."""
        if self._resolving and self._sweeps_skipped < 2:
            self._sweeps_skipped += 1
            return
        self._sweeps_skipped = 0
        used = set().union(*self._files.values()) if self._files else set()
        await self._in_art.sweep(used)

    def _forget_files(self, names: set[str]) -> None:
        """Delete shared images that no friend's player uses anymore."""
        still = set().union(*self._files.values()) if self._files else set()
        unused = names - still
        if unused:
            self.hass.async_create_task(self._in_art.remove_files(unused))

    def _remove_device(self, identifier: tuple[str, str]) -> None:
        from homeassistant.helpers import device_registry as dr

        registry = dr.async_get(self.hass)
        by_identifier = getattr(registry, "async_get_device_by_identifier", None)
        if by_identifier is not None:
            device = by_identifier(identifier, self.entry.entry_id)
        else:
            device = registry.async_get_device(identifiers={identifier})
        if device is not None:
            registry.async_remove_device(device.id)

    def _remove_orphans(self) -> None:
        """Remove friends' players left from before a restart that are no
        longer shared, or whose friend was removed while Home Assistant was
        off."""
        from homeassistant.helpers import device_registry as dr, entity_registry as er

        keep = {
            device_identifier(ref, p)[1]
            for ref, friend in (self._friends or {}).items()
            for p in friend["players"]
        }
        registry = er.async_get(self.hass)
        for entry in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            uid = entry.unique_id or ""
            if (
                uid.startswith("gaming_status_shared_")
                and not any(uid.startswith(f"gaming_status_{k}_") for k in keep)
            ) or (
                uid.startswith("gaming_status_friend_")
                and uid[len("gaming_status_friend_") :] not in (self._friends or {})
            ):
                registry.async_remove(entry.entity_id)
        devices = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(devices, self.entry.entry_id):
            shared = [
                i
                for d, i in device.identifiers
                if d == DOMAIN and i.startswith("shared_")
            ]
            friend = [
                i[len("friend_") :]
                for d, i in device.identifiers
                if d == DOMAIN and i.startswith("friend_")
            ]
            if (shared and shared[0] not in keep) or (
                friend and friend[0] not in (self._friends or {})
            ):
                devices.async_remove_device(device.id)

    # --- Friends' connectivity sensors ---------------------------------------

    def _update_connections(self, friends: dict[str, dict]) -> None:
        from homeassistant.helpers import device_registry as dr, entity_registry as er

        for ref in [r for r in self._connections if r not in friends]:
            gone = self._connections.pop(ref)
            registry = er.async_get(self.hass)
            if registry.async_get(gone.entity_id):
                registry.async_remove(gone.entity_id)
            elif gone.hass is not None:
                self.hass.async_create_task(gone.async_remove())
            self._remove_device(friend_identifier(ref))
        # Each friend's device, created (or renamed) now, so their players'
        # devices can be connected via it as soon as they're added.
        devices = dr.async_get(self.hass)
        for ref, friend in friends.items():
            devices.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                **friend_device_info(ref, friend["label"]),
            )
        add = (
            self.hass.data.get(DOMAIN, {})
            .get(ADD_ENTITIES_KEY, {})
            .get("binary_sensor")
        )
        for ref, friend in friends.items():
            entity = self._connections.get(ref)
            if entity is not None:
                entity.update(friend)
            elif add is not None:
                entity = FriendConnection(ref, friend)
                self._connections[ref] = entity
                add([entity])

    # --- Friends' players, like household ones --------------------------------

    def players(self) -> dict[str, dict]:
        """Friends' players here, by master sensor: the name their events
        use ("Sam (Alex)"; the device itself is "Sam"), settings key, device
        identifier, and their other sensors (for notification artwork)."""
        result: dict[str, dict] = {}
        friends = self._friends or {}
        for (ref, player, object_id), entity in self._entities.items():
            if object_id != "sensor.master" or ref not in friends:
                continue
            result[entity.entity_id] = {
                "name": display_name(player, friends[ref]["label"]),
                "player": player,
                "key": player_key(ref, player),
                "identifier": device_identifier(ref, player),
                "sensors": [
                    e.entity_id
                    for (r, p, o), e in self._entities.items()
                    if r == ref
                    and p == player
                    and o.startswith("sensor.")
                    and o != "sensor.master"
                    and not o.startswith("sensor.library")
                ],
            }
        return result

    def _changed(self) -> None:
        """Tell the notifier and hub sensors when friends' players come, go,
        or are renamed; and note that they're still here."""
        players = self.players()
        snapshot = {
            entity_id: (info["name"], info["key"], tuple(info["sensors"]))
            for entity_id, info in players.items()
        }
        today = dt_util.now().date().isoformat()
        for info in players.values():
            saved = self._settings.get(info["key"])
            if saved is not None and (
                saved.get("seen") != today or saved.get("name") != info["name"]
            ):
                saved["seen"] = today
                saved["name"] = info["name"]
                self._save_settings()
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            async_dispatcher_send(self.hass, SIGNAL_SHARED_PLAYERS)

    def device_id(self, identifier: tuple[str, str]) -> str | None:
        from homeassistant.helpers import device_registry as dr

        device = dr.async_get(self.hass).async_get_device(identifiers={identifier})
        return device.id if device else None

    def _check_unlocks(
        self,
        key: tuple[str, str, str],
        entity: _SharedEntity,
        friend: dict,
        attributes: dict,
    ) -> None:
        """Fire gaming_status_achievement_unlocked for unlocks new on a
        friend's player's master sensor. The first update only records what's
        there, so a restart or a newly added player doesn't fire old ones."""
        from .messages import event_message

        entries = readable_unlocks(attributes.get("recent_achievements"))
        ref, player, _ = key
        seen = self._unlocks.get((ref, player))
        self._unlocks[(ref, player)] = {unlock_id(e) for e in entries}
        if seen is None:
            return
        now = dt_util.utcnow()
        announced = [
            at
            for at in self._announced.get((ref, player), [])
            if now - at < timedelta(hours=1)
        ]
        self._announced[(ref, player)] = announced
        for e in entries:
            if unlock_id(e) in seen or not e.get("name") or not recent_unlock(e, now):
                continue
            if len(announced) >= MAX_UNLOCKS_PER_HOUR:
                _LOGGER.debug("Gaming Status: too many unlocks from %s", player)
                break
            announced.append(now)
            payload = {
                "player": display_name(player, friend["label"]),
                "entity_id": entity.entity_id,
                "device_id": self.device_id(device_identifier(ref, player)),
                "game": e.get("game"),
                "platform": e.get("platform"),
                "console": e.get("console"),
                "achievement": e.get("name"),
                "description": e.get("description"),
                "tier": e.get("tier"),
                "icon_url": e.get("icon_url"),
                "unlocked_at": e.get("unlocked_at"),
                "game_color": e.get("game_dominant_color"),
                "shared_from": friend["label"],
            }
            payload["message"] = event_message(EVENT_ACHIEVEMENT_UNLOCKED, payload)
            self.hass.bus.async_fire(EVENT_ACHIEVEMENT_UNLOCKED, payload)

    # --- Notification settings for friends' players ---------------------------

    async def _async_load_settings(self) -> None:
        data = await self._store.async_load()
        players = data.get("players") if isinstance(data, dict) else None
        self._settings = {
            k: v
            for k, v in (players if isinstance(players, dict) else {}).items()
            if isinstance(k, str) and isinstance(v, dict)
        }
        cutoff = (dt_util.now().date().toordinal()) - SETTINGS_KEEP_DAYS
        stale = []
        for key, saved in self._settings.items():
            try:
                seen = dt_util.parse_date(str(saved.get("seen") or ""))
            except ValueError:
                seen = None
            if seen is None or seen.toordinal() < cutoff:
                stale.append(key)
        for key in stale:
            self._settings.pop(key)
        if stale:
            self._save_settings()

    def _save_settings(self) -> None:
        self._store.async_delay_save(lambda: {"players": self._settings}, 5)

    def settings(self, key: str) -> dict:
        """A friend's player's notification settings (empty if none)."""
        return self._settings.get(key, {})

    def known_players(self) -> dict[str, str]:
        """Friends' players to offer in settings, by key: those here now,
        and those with settings kept from the last 30 days."""
        result = {k: str(v.get("name") or k) for k, v in self._settings.items()}
        for info in self.players().values():
            result[info["key"]] = info["name"]
        return dict(sorted(result.items(), key=lambda kv: kv[1].lower()))

    def set_settings(self, key: str, name: str, values: dict) -> None:
        saved = self._settings.setdefault(key, {})
        saved["name"] = name
        saved["seen"] = dt_util.now().date().isoformat()
        for field in NOTIFY_FIELDS:
            if field in values:
                saved[field] = [str(v) for v in values[field] or []]
        if INCLUDE_FRIEND_NAME in values:
            saved[INCLUDE_FRIEND_NAME] = bool(values[INCLUDE_FRIEND_NAME])
        self._save_settings()
