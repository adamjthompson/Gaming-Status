"""Shared per-player HA Device helpers -- one Device per tracked player,
grouping every sensor/button entity that belongs to them regardless of
platform, plus a single non-player "hub" device for the two
integration-wide entities (players-online count, anyone-gaming binary
sensor).

Device identity is keyed on the player's existing safe_owner slug -- the
same value already used for every unique_id/entity_id/Store filename in
this integration -- rather than a new synthetic id. Gaming Status has no
player-rename flow today; adding one would already require solving
unique_id/Store-file continuity independently of this module, so reusing
the existing slug introduces no new instability.

safe_owner_slug() is centralized here because it was previously
recomputed independently in ~15 places across the integration, with one
inconsistent copy (binary_sensor.py skipped the regex sanitization step,
so a player name with characters outside [a-z0-9 ] produced a different
slug there than everywhere else).
"""

from __future__ import annotations

import re

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN, PLATFORM_CONFIG

HUB_DEVICE_ID = "hub"


def _raw_owner_slug(player_name: str) -> str:
    """Pre-sanitization slug -- may contain invalid adjacent/leading/
    trailing underscores (e.g. "Test (Gamertag)" -> "test__gamertag_").
    Exported only for the one-time migration in sensor.py that detects
    and fixes already-affected players; every other caller should use
    safe_owner_slug() instead."""
    return re.sub(r"[^a-z0-9_]", "_", player_name.lower().replace(" ", "_"))


def safe_owner_slug(player_name: str) -> str:
    """Canonical, HA-entity_id-safe slug. Home Assistant's own entity_id
    validator rejects adjacent/leading/trailing underscores -- producing
    them here would otherwise be silently "fixed" by HA's own slugify()
    at first registration today, and will become a hard error in a
    future release (HA has announced 2027.2.0) -- so this has to get it
    right the first time, not rely on that safety net."""
    slug = re.sub(r"_+", "_", _raw_owner_slug(player_name)).strip("_")
    return slug or "player"  # only reachable for a name that's 100% punctuation


def resolve_registered_entity_id(hass, unique_id: str, guessed_entity_id: str) -> str:
    """Look up a Gaming Status sensor's real, already-registered entity_id
    by its unique_id, instead of trusting a freshly-guessed string built
    from the player's name. Home Assistant silently re-slugifies (via its
    own slugify()) any assigned entity_id containing adjacent/leading/
    trailing underscores -- which safe_owner_slug's output can produce for
    names with adjacent punctuation, e.g. "Player1 (Gamertag)" ->
    "player1__gamertag_" -- permanently diverging from the guess from
    then on. Falls back to the guess only if nothing is registered yet (a
    brand-new sensor on its first-ever setup) -- self-corrects on the next
    reload once it is."""
    registry = er.async_get(hass)
    return (
        registry.async_get_entity_id("sensor", DOMAIN, unique_id) or guessed_entity_id
    )


def resolve_master_entity_id(hass, player_name: str) -> str:
    safe_owner = safe_owner_slug(player_name)
    return resolve_registered_entity_id(
        hass,
        f"gaming_status_{safe_owner}_master_v6",
        f"sensor.gaming_status_{safe_owner}_master",
    )


def resolve_pc_entity_id(hass, player_name: str) -> str:
    safe_owner = safe_owner_slug(player_name)
    return resolve_registered_entity_id(
        hass,
        f"gaming_status_{safe_owner}_pc_v2",
        f"sensor.gaming_status_{safe_owner}_pc",
    )


def gsa_sources(value) -> list[str]:
    """A player's Gaming Status Agent sensors, as a list.

    The "gsa" slot holds one entity ID as a string (every config saved
    before several were allowed, and any player with just one) or a list
    of them, one per computer. Blanks, "none" and repeats are dropped;
    order is kept, and the first is the primary that keys the tracker's
    unique_id."""
    raw = value if isinstance(value, (list, tuple)) else [value]
    sources: list[str] = []
    for item in raw:
        entity_id = str(item or "").strip()
        if entity_id and entity_id.lower() != "none" and entity_id not in sources:
            sources.append(entity_id)
    return sources


def platform_source(player_data: dict, platform: str):
    """The one source entity ID a platform slot is keyed by: the primary
    (first) Gaming Status Agent sensor for "gsa", the stored value as-is
    for every other platform. None when the slot is empty."""
    value = player_data.get(platform)
    if platform == "gsa":
        sources = gsa_sources(value)
        return sources[0] if sources else None
    return value


def resolve_platform_entity_id(
    hass, player_name: str, platform: str, source_entity_id: str
) -> str:
    safe_owner = safe_owner_slug(player_name)
    return resolve_registered_entity_id(
        hass,
        f"gaming_status_{safe_owner}_{source_entity_id}_tracker_v6",
        f"sensor.gaming_status_{safe_owner}_{platform}",
    )


def find_platform_sensor(hass, player_name: str, platform: str):
    """The live platform sensor object for one player's platform, from
    hass.data[DOMAIN]["platform_sensors"] -- keyed by the registered entity
    id, which may not be the default one (renamed by the user, or
    re-slugified by Home Assistant). Tries the default id, then matches on
    the sensor's own player and platform. None if there isn't one."""
    sensors = hass.data.get(DOMAIN, {}).get("platform_sensors", {})
    safe_owner = safe_owner_slug(player_name)
    sensor = sensors.get(f"sensor.gaming_status_{safe_owner}_{platform}")
    if sensor is not None:
        return sensor
    return next(
        (
            candidate
            for candidate in sensors.values()
            if getattr(candidate, "_gaming_type", None) == platform
            and safe_owner_slug(getattr(candidate, "_owner_name", "") or "")
            == safe_owner
        ),
        None,
    )


# Platforms whose account name comes from the player's library scan rather
# than a status sensor: Epic's public-profile display name, the GOG profile's
# username, and the Ubisoft name set in Gaming Status Agent's Gamertags menu.
LIBRARY_GAMERTAG_PLATFORMS = ("epic", "gog", "ubisoft")


def library_gamertag(hass, player_name: str, platform: str) -> str | None:
    """The account name one player's library scan found for Epic, GOG or
    Ubisoft, or None (library scan off for that platform, not scanned yet,
    or an Agent too old to send a Ubisoft name). Read from the coordinator's
    data, which is restored from storage before any sensor is added, so it's
    there from startup."""
    if platform not in LIBRARY_GAMERTAG_PLATFORMS:
        return None
    coordinators = hass.data.get(DOMAIN, {}).get("library_coordinators", {})
    coordinator = coordinators.get(safe_owner_slug(player_name or ""))
    data = getattr(coordinator, "data", None)
    if not isinstance(data, dict):
        return None
    summary = (data.get("platforms") or {}).get(platform)
    if not isinstance(summary, dict):
        return None
    gamertag = summary.get("gamertag")
    return gamertag.strip() or None if isinstance(gamertag, str) else None


def player_device_info(
    player_name: str, safe_owner: str, platforms: list[str]
) -> DeviceInfo:
    model = " + ".join(
        PLATFORM_CONFIG[p]["name_suffix"] for p in platforms if p in PLATFORM_CONFIG
    )
    return DeviceInfo(
        identifiers={(DOMAIN, safe_owner)},
        name=player_name,
        manufacturer="Gaming Status",
        model=model or "Player Profile",
    )


def async_get_player_device(hass, player_name: str, config_entry_id=None):
    """The player's device in the device registry, or None.

    Home Assistant deprecated looking a device up by identifiers alone
    (identifiers are only unique within a config entry now), so this uses
    async_get_device_by_identifier with Gaming Status's own entry where that
    exists, and the old lookup on Home Assistant versions that predate it."""
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(hass)
    identifier = (DOMAIN, safe_owner_slug(player_name))
    by_identifier = getattr(registry, "async_get_device_by_identifier", None)
    if by_identifier is None:
        return registry.async_get_device(identifiers={identifier})
    if config_entry_id is None:
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            return None
        config_entry_id = entries[0].entry_id
    return by_identifier(identifier, config_entry_id)


def async_get_hub_device(hass):
    """The hub device in the device registry, or None (see
    async_get_player_device for the two lookups)."""
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(hass)
    identifier = (DOMAIN, HUB_DEVICE_ID)
    by_identifier = getattr(registry, "async_get_device_by_identifier", None)
    if by_identifier is None:
        return registry.async_get_device(identifiers={identifier})
    entries = hass.config_entries.async_entries(DOMAIN)
    return by_identifier(identifier, entries[0].entry_id) if entries else None


def ensure_player_device(hass, config_entry, player_name: str) -> DeviceInfo:
    """Link-only DeviceInfo for platforms that add entities to a player's
    existing device (event.py, image.py). Platforms set up concurrently, so
    the device may not exist yet when they run -- create a bare one with
    just the player's name; sensor.py's full player_device_info fills in
    the model as soon as it registers."""
    from homeassistant.helpers import device_registry as dr

    identifiers = {(DOMAIN, safe_owner_slug(player_name))}
    registry = dr.async_get(hass)
    if async_get_player_device(hass, player_name, config_entry.entry_id) is None:
        registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers=identifiers,
            name=player_name,
            manufacturer="Gaming Status",
        )
    return DeviceInfo(identifiers=identifiers)


def async_fire_player_event(hass, event_type: str, player_name: str, data: dict):
    """Fires one of this integration's bus events with the fields every
    one of them carries -- player, master entity_id and device_id (what
    trigger.py/device_trigger.py match on) -- plus the event's own data."""
    device = async_get_player_device(hass, player_name)
    from .messages import event_message

    payload = {
        "player": player_name,
        "entity_id": resolve_master_entity_id(hass, player_name),
        "device_id": device.id if device else None,
        **data,
    }
    payload["message"] = event_message(event_type, payload)
    hass.bus.async_fire(event_type, payload)


def hub_device_info() -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, HUB_DEVICE_ID)},
        name="Gaming Status",
        manufacturer="Gaming Status",
        model="Hub",
    )
