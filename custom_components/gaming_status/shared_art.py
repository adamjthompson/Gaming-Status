"""Artwork for players shared with friends (see shared_players.py).

A shared player's sensors refer to artwork by this household's own paths,
such as /local/gaming_status_cache/hades_grid.jpg?v=123 or a custom avatar
in /local/gaming_status/. A friend's Home Assistant can't load those, so
each shared sensor carries an "art" map, one entry per path (without ?v=):

  {"source": "https://cdn2.steamgriddb.com/..."}   where it was downloaded
                                                   from, for game art
  {"hash": "<sha256>", "ext": "png"}               for custom art and
                                                   avatars, which have no
                                                   public source; the image
                                                   itself is published at
                                                   gaming_status/share_art/<sha256>

The friend's side then uses, for each path:

1. its own cached copy of the same game's artwork, if it has one (cached
   files are named after the game, so nothing is downloaded);
2. the public source, downloaded with the same checks as all other artwork;
3. the image sent over the link (gaming_status_server/friend_art/<ref>/<sha256>).

Downloaded and sent images are saved once each, named after their content,
in www/gaming_status_cache/shared/, never in the main cache, so a friend's
custom art can't replace this household's. A sensor update waits up to
ART_WAIT seconds for its images, so notifications have them. After that, it
uses the public source's address, or no image.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ART_PREFIX = "gaming_status/share_art/"
FRIEND_ART_PREFIX = "gaming_status_server/friend_art/"
LOCAL_ART = ("/local/gaming_status_cache/", "/local/gaming_status/")
SHARED_URL = "/local/gaming_status_cache/shared/"

ART_WAIT = 10.0
# Images downloaded from their public source.
MAX_ART_BYTES = 2 * 1024 * 1024
# Images sent as bytes over MQTT. Mosquitto 2.1 disconnects a client that
# sends a packet over 2,000,000 bytes (its default max_packet_size), and a
# disconnect drops everything else in flight, so these stay well under.
MAX_SENT_ART_BYTES = 512 * 1024
# Images sent as bytes, per sensor; images with a public source can be many
# more (a game library has up to four per game).
MAX_ART_PER_SENSOR = 20
MAX_ART_SOURCES = 10_000
# Downloads for each friend's players, per day.
DOWNLOADS_PER_DAY = 500
DOWNLOADS_AT_ONCE = 8
# How long until an image that couldn't be saved is tried again: each update of
# a sensor that uses it would download it again otherwise.
RETRY_TOO_LARGE = 86400
RETRY_FAILED = 900
# Saved images for each friend's players. Past it, theirs show from their
# public address, if they have one.
MAX_FRIEND_BYTES = 256 * 1024 * 1024
SHARED_MAX_DAYS = 30
# How often images no friend's player uses are removed, and how old they
# must be (so one isn't removed while a sensor is about to use it).
SWEEP_INTERVAL = 3600
SWEEP_MIN_AGE = 3600

_LOCAL_ART_RE = re.compile(
    r"^/local/gaming_status(_cache)?/[A-Za-z0-9._-]+(\?v=[0-9]+)?$"
)
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_EXTENSIONS = ("jpg", "png", "webp", "gif")


def image_type(data: bytes) -> str | None:
    """The image file type of data, from its first bytes, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def is_local_art(value: object) -> bool:
    return isinstance(value, str) and bool(_LOCAL_ART_RE.match(value))


def strip_version(path: str) -> str:
    return path.split("?", 1)[0]


def art_paths(value: Any, found: set[str] | None = None) -> set[str]:
    """Every artwork path of this household's in an attribute value."""
    found = set() if found is None else found
    if isinstance(value, dict):
        for item in value.values():
            art_paths(item, found)
    elif isinstance(value, list):
        for item in value:
            art_paths(item, found)
    elif is_local_art(value):
        found.add(value)
    return found


_DROP = object()


def rewrite(value: Any, mapping: dict[str, str | None]) -> Any:
    """value with each path in mapping replaced; a path mapped to None is
    removed (from a list) or its attribute dropped."""

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            out = {}
            for k, v in item.items():
                new = walk(v)
                if new is not _DROP:
                    out[k] = new
            return out
        if isinstance(item, list):
            return [new for new in (walk(v) for v in item) if new is not _DROP]
        if isinstance(item, str) and item in mapping:
            replaced = mapping[item]
            return _DROP if replaced is None else replaced
        return item

    return walk(value)


def valid_art(digest: object, data: bytes) -> str | None:
    """The image type if data is an image matching digest, else None."""
    if not isinstance(digest, str) or not _HASH_RE.match(digest):
        return None
    if not 0 < len(data) <= MAX_SENT_ART_BYTES:
        return None
    kind = image_type(data)
    if kind is None or hashlib.sha256(data).hexdigest() != digest:
        return None
    return kind


def parse_art_map(value: object) -> dict[str, dict]:
    """A received sensor's "art" map, keeping only well-formed entries."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, dict] = {}
    sent = 0
    for path, entry in list(value.items())[: MAX_ART_SOURCES + MAX_ART_PER_SENSOR]:
        if not is_local_art(path) or "?" in path or not isinstance(entry, dict):
            continue
        source = entry.get("source")
        digest = entry.get("hash")
        if isinstance(source, str) and source.startswith("https://"):
            out[path] = {"source": source}
        elif (
            isinstance(digest, str)
            and _HASH_RE.match(digest)
            and entry.get("ext") in _EXTENSIONS
            and sent < MAX_ART_PER_SENSOR
        ):
            out[path] = {"hash": digest, "ext": entry["ext"]}
            sent += 1
    return out


# --- The sending side ----------------------------------------------------------


def _read_image(path: Path) -> tuple[str, str, bytes, float] | None:
    """(sha256, type, bytes, mtime) for an image file, or None."""
    try:
        stat = path.stat()
        if not 0 < stat.st_size <= MAX_SENT_ART_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    kind = image_type(data)
    if kind is None:
        return None
    return hashlib.sha256(data).hexdigest(), kind, data, stat.st_mtime


def _image_mtime(path: Path) -> float | None:
    """An image file's modification time, or None if it's missing or too
    large to send."""
    try:
        stat = path.stat()
    except OSError:
        return None
    if not 0 < stat.st_size <= MAX_SENT_ART_BYTES:
        return None
    return stat.st_mtime


class PublishFailedError(Exception):
    """The MQTT broker didn't take a message (for example, while
    disconnected); what needed it is tried again later."""


class OutgoingArt:
    """Builds the "art" map for this household's shared sensors, publishing
    images that have no public source.

    publish waits for the broker to take the message and says whether it
    did, so an image is only counted as sent once it really was."""

    def __init__(
        self, hass: HomeAssistant, publish: Callable[[str, bytes], Awaitable[bool]]
    ) -> None:
        self.hass = hass
        self._publish = publish
        self._www = Path(hass.config.path("www"))
        # path -> (mtime, hash, type), so unchanged files aren't reread.
        self._hashes: dict[str, tuple[float, str, str]] = {}
        self.published: set[str] = set()
        # Where cached game artwork came from, built once for each publish
        # pass instead of once for each sensor (see begin_pass).
        self._source_map: dict[str, str] | None = None

    def begin_pass(self) -> None:
        """A new publish pass: artwork may have been cached since the last."""
        self._source_map = None

    def _sources(self) -> dict[str, str]:
        if self._source_map is None:
            self._source_map = self._build_sources()
        return self._source_map

    @staticmethod
    def _build_sources() -> dict[str, str]:
        """Each cached game artwork path, and where it was downloaded from."""
        from . import utils

        # Files saved before the last restart, then this session's.
        sources: dict[str, str] = {
            path: source
            for path, source in utils.ART_SOURCES.items()
            if is_local_art(path)
            and isinstance(source, str)
            and source.startswith("https://")
        }
        for key, entry in list(utils.ASSET_URL_CACHE.items()):
            remote = utils._ASSET_REMOTE_URLS.get(key) or {}
            for asset, url in (entry or {}).items():
                source = remote.get(asset)
                if (
                    isinstance(url, str)
                    and is_local_art(url)
                    and isinstance(source, str)
                    and source.startswith("https://")
                ):
                    sources[strip_version(url)] = source
        return sources

    async def art_map(self, attributes: dict, library: bool = False) -> dict[str, dict]:
        """Where each image a sensor uses can be found. A game library's
        images are only ever named by their public source: a library can
        use thousands, too many to send."""
        paths = sorted({strip_version(p) for p in art_paths(attributes)})
        if not paths:
            return {}
        sources = self._sources()
        art: dict[str, dict] = {}
        hashed = 0
        for path in paths:
            if path in sources:
                if len(art) - hashed < MAX_ART_SOURCES:
                    art[path] = {"source": sources[path]}
                continue
            if library or hashed >= MAX_ART_PER_SENSOR:
                continue
            entry = await self._hash(path)
            if entry is not None:
                art[path] = entry
                hashed += 1
        return art

    async def _hash(self, path: str) -> dict | None:
        file = self._www / path[len("/local/") :]
        known = self._hashes.get(path)
        if known is not None:
            # An unchanged file that's already published isn't read again.
            mtime = await self.hass.async_add_executor_job(_image_mtime, file)
            if mtime is None:
                self._hashes.pop(path, None)
                return None
            if mtime == known[0] and known[1] in self.published:
                return {"hash": known[1], "ext": known[2]}
        result = await self.hass.async_add_executor_job(_read_image, file)
        if result is None:
            self._hashes.pop(path, None)
            return None
        digest, kind, data, mtime = result
        self._hashes[path] = (mtime, digest, kind)
        if digest not in self.published:
            # One at a time, each confirmed: a steady pace instead of a
            # burst, and nothing counted as sent that wasn't.
            if not await self._publish(f"{ART_PREFIX}{digest}", data):
                raise PublishFailedError(path)
            self.published.add(digest)
        return {"hash": digest, "ext": kind}


# --- The receiving side --------------------------------------------------------


def _save(path: Path, data: bytes) -> None:
    if path.exists():
        # Keep it from being cleaned up while it's in use.
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > 86400:
                os.utime(path, None)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Its own name: two addresses can serve the same image at the same time.
    tmp = path.with_suffix(f".{uuid4().hex}.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _existing(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _clean_shared(folder: Path, keep: set[str], max_age: float) -> set[str]:
    """Remove shared images not in keep that are older than max_age, and
    return their names."""
    removed: set[str] = set()
    if not folder.is_dir():
        return removed
    now = time.time()
    for file in folder.iterdir():
        try:
            if not file.is_file():
                continue
            if file.name in keep:
                continue
            if max_age and now - file.stat().st_mtime < max_age:
                continue
            file.unlink()
            removed.add(file.name)
        except OSError:
            continue
    return removed


class IncomingArt:
    """Turns a friend's player's artwork paths into images this Home
    Assistant has."""

    def __init__(
        self,
        hass: HomeAssistant,
        fetch: Callable[[str], Awaitable[bytes | None]] | None = None,
    ) -> None:
        self.hass = hass
        www = Path(hass.config.path("www"))
        self._cache = www / "gaming_status_cache"
        self.folder = self._cache / "shared"
        self._fetch = fetch or self._fetch_public
        self._arrived: dict[str, asyncio.Event] = {}
        self._downloads: dict[str, asyncio.Task] = {}
        self._downloaded: dict[str, str] = {}
        self._slots = asyncio.Semaphore(DOWNLOADS_AT_ONCE)
        # Each friend's saved images and their sizes.
        self._saved: dict[str, dict[str, int]] = {}
        # Kept across reloads, which would start the day's downloads over.
        kept = hass.data.setdefault(DOMAIN, {}).setdefault(
            "friend_art", {"budget": {}, "retry_at": {}}
        )
        self._budget: dict[str, list[float]] = kept["budget"]
        self._retry_at: dict[str, float] = kept["retry_at"]

    async def async_start(self) -> None:
        await self.hass.async_add_executor_job(
            _clean_shared, self.folder, set(), SHARED_MAX_DAYS * 86400
        )

    async def sweep(self, keep: set[str]) -> None:
        """Delete shared images no friend's player uses, such as a download
        that finished after its sensor had stopped waiting for it. Only ones
        older than SWEEP_MIN_AGE, so nothing is removed while it's put to
        use."""
        removed = await self.hass.async_add_executor_job(
            _clean_shared, self.folder, keep, SWEEP_MIN_AGE
        )
        self._forget(removed)

    def _forget(self, names: set[str]) -> None:
        """These images are gone. They're downloaded again if a sensor needs
        them later."""
        if not names:
            return
        for source, url in list(self._downloaded.items()):
            if url[len(SHARED_URL) :] in names:
                del self._downloaded[source]
        for saved in self._saved.values():
            for name in names & saved.keys():
                del saved[name]

    def _full(self, ref: str) -> bool:
        return sum(self._saved.get(ref, {}).values()) >= MAX_FRIEND_BYTES

    def stop(self) -> None:
        for task in self._downloads.values():
            task.cancel()
        self._downloads.clear()

    async def _fetch_public(self, url: str) -> bytes | None:
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .utils import _fetch_public_image, is_public_url

        if not await is_public_url(self.hass, url):
            return None
        return await _fetch_public_image(
            self.hass, async_get_clientsession(self.hass), url, 15, MAX_ART_BYTES
        )

    async def received(self, topic: str, payload: bytes) -> None:
        """An image a friend's Server passed on."""
        if not topic.startswith(FRIEND_ART_PREFIX) or not payload:
            return
        ref, _, digest = topic[len(FRIEND_ART_PREFIX) :].rpartition("/")
        kind = valid_art(digest, payload)
        if kind is None or self._full(ref):
            return
        name = f"{digest}.{kind}"
        self._saved.setdefault(ref, {})[name] = len(payload)
        await self.hass.async_add_executor_job(_save, self.folder / name, payload)
        self._arrived.setdefault(digest, asyncio.Event()).set()

    def _allowed(self, ref: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self._budget.get(ref, []) if now - t < 86400]
        if len(recent) >= DOWNLOADS_PER_DAY:
            self._budget[ref] = recent
            return False
        recent.append(now)
        self._budget[ref] = recent
        return True

    async def _download(self, ref: str, source: str) -> str | None:
        if source in self._downloaded:
            return self._downloaded[source]
        task = self._downloads.get(source)
        if task is None:
            if self._wait_to_retry(source) or self._full(ref):
                return None
            if not self._allowed(ref):
                return None
            task = self.hass.async_create_task(self._download_once(ref, source))
            self._downloads[source] = task
            task.add_done_callback(lambda _: self._downloads.pop(source, None))
        return await asyncio.shield(task)

    def _wait_to_retry(self, source: str) -> bool:
        now = time.monotonic()
        if self._retry_at.get(source, now) > now:
            return True
        self._retry_at.pop(source, None)
        return False

    def _retry_in(self, source: str, seconds: float) -> None:
        now = time.monotonic()
        for other in [s for s, at in self._retry_at.items() if at <= now]:
            del self._retry_at[other]
        self._retry_at[source] = now + seconds

    async def _download_once(self, ref: str, source: str) -> str | None:
        from .utils import ImageTooLargeError

        data = None
        retry = RETRY_FAILED
        try:
            async with self._slots:
                data = await self._fetch(source)
        except ImageTooLargeError:
            retry = RETRY_TOO_LARGE
        except Exception as err:  # a missing image isn't an error
            _LOGGER.debug("Gaming Status: couldn't download %s: %s", source, err)
        kind = image_type(data) if data else None
        if not data or kind is None:
            self._retry_in(source, retry)
            return None
        name = f"{hashlib.sha256(data).hexdigest()}.{kind}"
        self._saved.setdefault(ref, {})[name] = len(data)
        await self.hass.async_add_executor_job(_save, self.folder / name, data)
        self._downloaded[source] = SHARED_URL + name
        return self._downloaded[source]

    async def _own_copies(self, paths: list[str]) -> dict[str, str]:
        """This household's cached artwork with the same names (game art is
        named after the game), checked in one go. Never used for
        /local/gaming_status/, where names belong to players, not games."""
        game_art = [p for p in paths if p.startswith("/local/gaming_status_cache/")]
        if not game_art:
            return {}

        def _check() -> dict[str, str]:
            found = {}
            for path in game_art:
                base = strip_version(path)
                mtime = _existing(self._cache / base.rsplit("/", 1)[-1])
                if mtime is not None:
                    found[path] = f"{base}?v={int(mtime)}"
            return found

        return await self.hass.async_add_executor_job(_check)

    async def _sent_copy(self, digest: str, kind: str, deadline: float) -> str | None:
        file = self.folder / f"{digest}.{kind}"
        name = SHARED_URL + file.name
        if await self.hass.async_add_executor_job(_existing, file) is not None:
            return name
        event = self._arrived.setdefault(digest, asyncio.Event())
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), remaining)
        if await self.hass.async_add_executor_job(_existing, file) is not None:
            return name
        return None

    async def _one(
        self, ref: str, entry: dict | None, deadline: float, library: bool
    ) -> str | None:
        if entry is None:
            return None
        if "hash" in entry:
            return await self._sent_copy(entry["hash"], entry["ext"], deadline)
        source = entry["source"]
        if library:
            # Too many to download: the address itself works.
            return source
        remaining = deadline - asyncio.get_running_loop().time()
        saved = None
        if remaining > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                saved = await asyncio.wait_for(self._download(ref, source), remaining)
        # Not saved in time (or at all): the address itself still works,
        # just not as quickly or as privately.
        return saved or source

    async def resolve(
        self, ref: str, attributes: dict, art: object, library: bool = False
    ) -> dict:
        """attributes with each of the friend's artwork paths replaced by
        one this Home Assistant can show, or removed. A game library's
        images aren't downloaded: they use this household's own copy, or
        their public address."""
        paths = art_paths(attributes)
        if not paths:
            return attributes
        entries = parse_art_map(art)
        deadline = asyncio.get_running_loop().time() + ART_WAIT
        mapping: dict[str, str | None] = dict(await self._own_copies(sorted(paths)))
        ordered = sorted(p for p in paths if p not in mapping)
        results = await asyncio.gather(
            *(
                self._one(ref, entries.get(strip_version(p)), deadline, library)
                for p in ordered
            )
        )
        mapping.update(zip(ordered, results, strict=True))
        rewritten: dict = rewrite(attributes, mapping)
        return rewritten

    @staticmethod
    def files_used(attributes: dict) -> set[str]:
        """The shared images (file names) a resolved sensor uses."""
        used: set[str] = set()

        def walk(item: Any) -> None:
            if isinstance(item, dict):
                for v in item.values():
                    walk(v)
            elif isinstance(item, list):
                for v in item:
                    walk(v)
            elif isinstance(item, str) and item.startswith(SHARED_URL):
                used.add(item[len(SHARED_URL) :])

        walk(attributes)
        return used

    async def remove_files(self, names: set[str]) -> None:
        """Delete shared images that no friend's player uses anymore."""

        def _remove() -> None:
            for name in names:
                with contextlib.suppress(OSError):
                    (self.folder / Path(name).name).unlink()

        if names:
            self._forget(names)
            await self.hass.async_add_executor_job(_remove)
