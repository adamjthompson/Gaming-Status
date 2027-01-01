"""Long-term play history: every finished session and dated achievement, kept
in a small SQLite file in Home Assistant's config folder.

The sensors keep only their last 20 sessions and about 8 days of daily totals,
so this is the only record of older play. It reads from the sensors and never
feeds back into them.

Writes are queued and run in order in the executor. A failed write never
reaches the tracking code. The file is opened only while it's in use, so it's
always complete when a backup copies it.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from datetime import UTC, date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .utils import _normalize_game_name, _safe_parse_datetime

_LOGGER = logging.getLogger(__name__)

ARCHIVE_FILENAME = "gaming_status_history.db"
_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_SECONDS = 10
# Writes kept for another try while the file can't be written (a full disk).
_MAX_PENDING = 5000
# No platform had achievements before this. Xbox gives some unlocks a
# placeholder date, such as year 1, which counts as no date.
_FIRST_UNLOCK_TS = datetime(2005, 1, 1, tzinfo=UTC).timestamp()
_ACHIEVEMENT_STORES = {
    "xbox": "Xbox",
    "playstation": "PlayStation",
    "steam": "Steam",
    "epic": "Epic Games",
    "ubisoft": "Ubisoft",
    "gog": "GOG",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    player TEXT NOT NULL,
    platform TEXT NOT NULL,
    platform_label TEXT,
    gamertag TEXT,
    game TEXT NOT NULL,
    game_key TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    duration_seconds INTEGER NOT NULL,
    UNIQUE (player, platform, start_time, game_key)
);
CREATE INDEX IF NOT EXISTS sessions_by_time ON sessions (player, start_ts);
CREATE TABLE IF NOT EXISTS achievements (
    id INTEGER PRIMARY KEY,
    player TEXT NOT NULL,
    platform TEXT NOT NULL,
    platform_label TEXT,
    game TEXT NOT NULL,
    game_key TEXT NOT NULL,
    console TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    description TEXT,
    tier TEXT,
    icon_url TEXT,
    unlocked_at TEXT,
    unlocked_ts REAL,
    UNIQUE (player, platform, game_key, console, name)
);
CREATE INDEX IF NOT EXISTS achievements_by_time
    ON achievements (player, unlocked_ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# What's copied out of a damaged file: table, columns, how many of the first
# ones must be text, and how many of the last ones must be numbers.
_RESCUED = (
    (
        "sessions",
        (
            "player, platform, game, game_key, start_time, end_time, platform_label,"
            " gamertag, start_ts, end_ts, duration_seconds"
        ),
        6,
        3,
    ),
    (
        "achievements",
        (
            "player, platform, game, game_key, console, name, platform_label,"
            " description, tier, icon_url, unlocked_at, unlocked_ts"
        ),
        6,
        0,
    ),
    ("meta", "key, value", 1, 0),
)
# How many rows in a row may be unreadable before the rest is given up on,
# when even the last row's number can't be read.
_MAX_UNREADABLE = 20_000
_RECOVERY_LOCK = threading.Lock()
DAMAGED_ISSUE_ID = "play_history_damaged"
# Answers kept until something is saved: the public page and every open
# dashboard ask for the same ones over and over.
_MAX_KEPT_ANSWERS = 16

type _Op = Callable[[sqlite3.Connection], Any]
# Told the damaged file's new name, and how many rows were rescued.
type _OnDamaged = Callable[[str, int], None]


def get_archive(hass: HomeAssistant | None) -> PlayArchive | None:
    """The running archive, or None while Gaming Status isn't set up."""
    if hass is None:
        return None
    return hass.data.get(DOMAIN, {}).get("play_archive")


def _timestamp(value: Any) -> float | None:
    parsed = _safe_parse_datetime(value)
    return parsed.timestamp() if parsed else None


def _unlock_timestamp(value: Any) -> float | None:
    timestamp = _timestamp(value)
    return timestamp if timestamp and timestamp >= _FIRST_UNLOCK_TS else None


def _achievement_store(label: str | None, platform: str) -> str:
    """The store an achievement belongs to, by the name the cards use. A
    Gaming Status Agent sensor's unlocks are labeled with their store."""
    name = label or platform
    lower = name.lower()
    return next((s for word, s in _ACHIEVEMENT_STORES.items() if word in lower), name)


# ---------------------------------------------------------------------------
# Database work (executor only)
# ---------------------------------------------------------------------------


def _prepare(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > _SCHEMA_VERSION:
        raise sqlite3.OperationalError(
            "the file was made by a newer version of Gaming Status"
        )
    if version < _SCHEMA_VERSION:
        conn.executescript(_SCHEMA)
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO meta VALUES ('started', ?)",
                (str(time.time()),),
            )
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_SECONDS)
    try:
        _prepare(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _is_damage(err: sqlite3.Error) -> bool:
    """Whether an error means the file itself is damaged, rather than busy,
    full, or asked for something it can't do."""
    code = (getattr(err, "sqlite_errorcode", None) or 0) & 0xFF
    return code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}


def _is_sound(path: Path) -> bool:
    try:
        with closing(_connect(path)) as conn:
            return conn.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        return False


def _readable_rows(
    conn: sqlite3.Connection, table: str, columns: str
) -> Iterator[tuple]:
    """Every row of a damaged table that can still be read, oldest first."""
    select = f"SELECT rowid, {columns} FROM {table} NOT INDEXED"  # noqa: S608 - fixed names
    try:
        last = conn.execute(
            f"SELECT rowid FROM {table} NOT INDEXED ORDER BY rowid DESC LIMIT 1"  # noqa: S608
        ).fetchone()
    except sqlite3.DatabaseError:
        last = None
    if last is not None:
        last = last[0]
    row_id = -(2**63)
    while True:
        try:
            for row in conn.execute(
                f"{select} WHERE rowid >= ? ORDER BY rowid", (row_id,)
            ):
                yield row[1:]
                row_id = row[0] + 1
        except sqlite3.DatabaseError:
            pass
        else:
            return
        # Something past this row can't be read. Look the next ones up one at
        # a time until one works, then carry on from there.
        row_id = max(row_id, 1)
        stop = row_id + _MAX_UNREADABLE if last is None else last
        found = None
        while found is None and row_id <= stop:
            try:
                found = conn.execute(f"{select} WHERE rowid = ?", (row_id,)).fetchone()
            except sqlite3.DatabaseError:
                found = None
            row_id += 1
        if found is None:
            return
        yield found[1:]


def _believable(row: tuple, texts: int, numbers: int) -> bool:
    """Whether a rescued row holds what its columns should: the first `texts`
    are text, and the last `numbers` are numbers."""
    return all(isinstance(value, str) for value in row[:texts]) and all(
        isinstance(value, (int, float)) for value in row[len(row) - numbers :]
    )


def _salvage(damaged: Path, conn: sqlite3.Connection) -> int:
    """Copy what can still be read from a damaged file into a new one.
    Returns how many sessions and achievements that was."""
    saved = 0
    try:
        old = sqlite3.connect(damaged, timeout=_BUSY_TIMEOUT_SECONDS)
    except sqlite3.Error:
        return 0
    with closing(old), conn:
        for table, columns, texts, numbers in _RESCUED:
            marks = ", ".join("?" * (columns.count(",") + 1))
            for row in _readable_rows(old, table, columns):
                if not _believable(row, texts, numbers):
                    continue
                verb = "REPLACE" if table == "meta" else "IGNORE"
                saved += conn.execute(
                    f"INSERT OR {verb} INTO {table} ({columns}) VALUES ({marks})",  # noqa: S608 - fixed names
                    row,
                ).rowcount * (table != "meta")
    return saved


def _recover(path: Path, on_damaged: _OnDamaged) -> sqlite3.Connection:
    """Set a damaged file aside, and start a new one with what can still be
    read from it. The damaged file is kept."""
    with _RECOVERY_LOCK:
        if _is_sound(path):
            # Another read or write got here first.
            return _connect(path)
        aside = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        path.replace(aside)
        # An unfinished change belongs to the old file, not to a new one.
        journal = path.with_name(f"{path.name}-journal")
        if journal.exists():
            journal.replace(aside.with_name(f"{aside.name}-journal"))
        conn = _connect(path)
        try:
            saved = _salvage(aside, conn)
        except sqlite3.Error:
            _LOGGER.exception("Gaming Status: couldn't copy the old play history")
            saved = 0
        _LOGGER.error(
            "Gaming Status: the play history file is damaged. It was renamed "
            "to %s, and a new one was started with the %d sessions and "
            "achievements that could still be read",
            aside,
            saved,
        )
        on_damaged(aside.name, saved)
        return conn


def _open(path: Path, on_damaged: _OnDamaged) -> sqlite3.Connection:
    """Open the archive, replacing a damaged file."""
    try:
        return _connect(path)
    except sqlite3.DatabaseError as err:
        if not _is_damage(err):
            raise
    return _recover(path, on_damaged)


def _run_ops(
    path: Path, ops: list[_Op], on_damaged: _OnDamaged
) -> tuple[list[_Op], bool]:
    """Run writes in order. Returns the ones to try again later, and whether
    any row changed."""
    conn = _open(path, on_damaged)
    before = conn.total_changes
    index = 0
    recovered = False
    try:
        while index < len(ops):
            try:
                with conn:
                    ops[index](conn)
            except sqlite3.OperationalError as err:
                # The file can't be written right now, so the rest would
                # fail too.
                _LOGGER.warning("Gaming Status: play history not saved yet: %s", err)
                return ops[index:], True
            except Exception as err:
                if isinstance(err, sqlite3.Error) and _is_damage(err) and not recovered:
                    # Only part of the file is damaged, so it opened. Try the
                    # same change again on the new file.
                    recovered = True
                    conn.close()
                    try:
                        conn = _recover(path, on_damaged)
                    except (sqlite3.Error, OSError) as again:
                        _LOGGER.warning(
                            "Gaming Status: play history not saved yet: %s", again
                        )
                        return ops[index:], True
                    continue
                _LOGGER.exception("Gaming Status: a play history change was skipped")
            index += 1
        return [], recovered or conn.total_changes != before
    finally:
        conn.close()


def _read_op(path: Path, op: _Op, on_damaged: _OnDamaged) -> Any:
    conn = _open(path, on_damaged)
    try:
        try:
            return op(conn)
        except sqlite3.DatabaseError as err:
            if not _is_damage(err):
                raise
        conn.close()
        conn = _recover(path, on_damaged)
        return op(conn)
    finally:
        conn.close()


def _session_row(player: str, platform: str, entry: dict) -> tuple | None:
    game = entry.get("game")
    start_ts = _timestamp(entry.get("start_time"))
    end_ts = _timestamp(entry.get("end_time"))
    seconds = int(entry.get("duration_seconds") or 0)
    if not game or start_ts is None or end_ts is None or seconds <= 0:
        return None
    return (
        player,
        platform,
        entry.get("platform"),
        entry.get("gamertag"),
        game,
        _normalize_game_name(game),
        entry["start_time"],
        entry["end_time"],
        start_ts,
        end_ts,
        seconds,
    )


def _save_sessions(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    conn.executemany(
        "INSERT INTO sessions (player, platform, platform_label, gamertag, game,"
        " game_key, start_time, end_time, start_ts, end_ts, duration_seconds)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (player, platform, start_time, game_key) DO UPDATE SET"
        " platform_label = excluded.platform_label, gamertag = excluded.gamertag,"
        " game = excluded.game, end_time = excluded.end_time,"
        " end_ts = excluded.end_ts, duration_seconds = excluded.duration_seconds"
        # The sensors send what they have at every start: most of it is saved.
        " WHERE (sessions.platform_label, sessions.gamertag, sessions.game,"
        " sessions.end_time, sessions.end_ts, sessions.duration_seconds)"
        " IS NOT (excluded.platform_label, excluded.gamertag, excluded.game,"
        " excluded.end_time, excluded.end_ts, excluded.duration_seconds)",
        rows,
    )


def _cleared_key(player: str, platform: str = "", game_key: str = "") -> str:
    return f"achievements_cleared\n{player}\n{platform}\n{game_key}"


def _mark_cleared(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(time.time())))


def _skip_unlock(
    conn: sqlite3.Connection,
    player: str,
    platform: str,
    game_key: str,
    name: str,
    unlocked_ts: float | None,
) -> bool:
    """Whether an unlock that isn't saved under this game should stay out.
    Platforms keep reporting old unlocks, so without this, ones the user
    cleared or deleted would come back, and a renamed game's would be saved
    again under its old name."""
    cleared = conn.execute(
        "SELECT MAX(CAST(value AS REAL)) FROM meta WHERE key IN (?, ?)",
        (_cleared_key(player), _cleared_key(player, platform, game_key)),
    ).fetchone()[0]
    if cleared and (unlocked_ts is None or unlocked_ts < cleared):
        return True
    return (
        unlocked_ts is not None
        and conn.execute(
            "SELECT 1 FROM achievements WHERE player = ? AND unlocked_ts = ?"
            " AND platform = ? AND name = ? AND game_key != ?",
            (player, unlocked_ts, platform, name, game_key),
        ).fetchone()
        is not None
    )


def _save_achievement(
    conn: sqlite3.Connection, player: str, platform: str, entry: dict
) -> None:
    game_key = _normalize_game_name(entry["game"])
    console = entry.get("console") or ""
    known = dict(
        conn.execute(
            "SELECT console, id FROM achievements WHERE player = ? AND platform = ?"
            " AND game_key = ? AND name = ?",
            (player, platform, game_key, entry["name"]),
        ).fetchall()
    )
    # Not every source reports the console, so a row without one is the same
    # achievement. Two different known consoles are two achievements.
    row_id = known.get(console) or known.get("")
    if row_id is None and not console and known:
        row_id = next(iter(known.values()))
    values = (
        entry.get("platform"),
        entry["game"],
        entry.get("description"),
        entry.get("tier"),
        entry.get("icon_url"),
        entry.get("unlocked_at"),
        _unlock_timestamp(entry.get("unlocked_at")),
    )
    if row_id is None:
        if _skip_unlock(conn, player, platform, game_key, entry["name"], values[-1]):
            return
        conn.execute(
            "INSERT INTO achievements (platform_label, game, description, tier,"
            " icon_url, unlocked_at, unlocked_ts, player, platform, game_key,"
            " console, name) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, player, platform, game_key, console, entry["name"]),
        )
        return
    # Only if something's different: the sensors send what they have at every
    # start, and most of it is saved.
    conn.execute(
        "UPDATE achievements SET (platform_label, game, description, tier,"
        " icon_url, unlocked_at, unlocked_ts, console)"
        " = (COALESCE(?1, platform_label), ?2, COALESCE(?3, description),"
        " COALESCE(?4, tier), COALESCE(?5, icon_url),"
        # The time already saved stays: without a console, this can be the
        # PS5 version's unlock matched to the PS4 version's row.
        " CASE WHEN unlocked_ts IS NULL"
        " THEN COALESCE(?6, unlocked_at) ELSE unlocked_at END,"
        " COALESCE(unlocked_ts, ?7), CASE WHEN ?8 = '' THEN console ELSE ?8 END)"
        " WHERE id = ?9 AND (platform_label, game, description, tier,"
        " icon_url, unlocked_at, unlocked_ts, console)"
        " IS NOT (COALESCE(?1, platform_label), ?2, COALESCE(?3, description),"
        " COALESCE(?4, tier), COALESCE(?5, icon_url),"
        " CASE WHEN unlocked_ts IS NULL"
        " THEN COALESCE(?6, unlocked_at) ELSE unlocked_at END,"
        " COALESCE(unlocked_ts, ?7), CASE WHEN ?8 = '' THEN console ELSE ?8 END)",
        (*values, console, row_id),
    )


def _save_unlocks(
    conn: sqlite3.Connection,
    player: str,
    platform: str,
    context: dict,
    unlocks: list[dict],
    relabel: bool,
) -> None:
    """Save every unlock a platform lists for one game. The same list comes
    back on every scan, so ones already saved in full aren't written again."""
    console = context.get("console") or ""
    label = context["platform"]
    saved: dict[str, dict[str, tuple]] = defaultdict(dict)
    for name, known_console, known_label, timestamp in conn.execute(
        "SELECT name, console, platform_label, unlocked_ts FROM achievements"
        " WHERE player = ? AND platform = ? AND game_key = ?",
        (player, platform, _normalize_game_name(context["game"])),
    ):
        saved[name][known_console] = (known_label, timestamp)
    for unlock in unlocks:
        known = saved.get(unlock["name"], {})
        row = known.get(console) or (next(iter(known.values())) if known else None)
        if (
            row is not None
            and (console in known or not console)
            and (row[1] or not _unlock_timestamp(unlock.get("unlocked_at")))
            and (row[0] == label or not relabel)
        ):
            continue
        entry = {**unlock, **context}
        if row is not None and not relabel:
            # Two stores can report the same unlock: the first one keeps it.
            entry["platform"] = None if "" in known or console in known else label
        _save_achievement(conn, player, platform, entry)


def _matching_ids(
    conn: sqlite3.Connection,
    player: str,
    platform: str,
    game: str,
    start_times: Iterable[str],
    unlocks: Iterable[tuple[str, str]],
) -> tuple[set[int], set[int]]:
    """Sessions and achievements a rename or deletion of `game` covers: every
    row with that name (ignoring case and punctuation), plus the ones the
    sensor itself matched.

    The sensors also match names that merely start alike. Over years of
    history that could take in a series' other games, so it isn't done here.
    """
    scope = (player, platform)
    key = _normalize_game_name(game)
    sessions = conn.execute(
        "SELECT id FROM sessions WHERE player = ? AND platform = ? AND game_key = ?",
        (*scope, key),
    ).fetchall()
    achievements = conn.execute(
        "SELECT id FROM achievements"
        " WHERE player = ? AND platform = ? AND game_key = ?",
        (*scope, key),
    ).fetchall()
    for start_time in start_times:
        sessions += conn.execute(
            "SELECT id FROM sessions"
            " WHERE player = ? AND platform = ? AND start_time = ?",
            (*scope, start_time),
        ).fetchall()
    for old_game, name in unlocks:
        achievements += conn.execute(
            "SELECT id FROM achievements"
            " WHERE player = ? AND platform = ? AND game_key = ? AND name = ?",
            (*scope, _normalize_game_name(old_game), name),
        ).fetchall()
    return {row[0] for row in sessions}, {row[0] for row in achievements}


_DELETE_SESSION = "DELETE FROM sessions WHERE id = ?"
_DELETE_ACHIEVEMENT = "DELETE FROM achievements WHERE id = ?"
_RENAME_SESSION = "UPDATE OR IGNORE sessions SET game = ?, game_key = ? WHERE id = ?"
_RENAME_ACHIEVEMENT = (
    "UPDATE OR IGNORE achievements SET game = ?, game_key = ? WHERE id = ?"
)


def _rename_rows(
    conn: sqlite3.Connection, rename: str, delete: str, ids: set[int], new_name: str
) -> None:
    key = _normalize_game_name(new_name)
    for row_id in sorted(ids):
        if not conn.execute(rename, (new_name, key, row_id)).rowcount:
            # The same row already exists under the new name.
            conn.execute(delete, (row_id,))


def _local_day(timestamp: float) -> date:
    return dt_util.as_local(dt_util.utc_from_timestamp(timestamp)).date()


def _local_midnight(day: date) -> float:
    return datetime.combine(
        day, dt_time(), tzinfo=dt_util.DEFAULT_TIME_ZONE
    ).timestamp()


def _seconds_by_day(
    start_ts: float, end_ts: float, seconds: int, since: float, until: float
) -> dict[str, float]:
    """Spread a session over the local days it covers, keeping only the part
    between `since` and `until`. A session's seconds can be fewer than its
    length on the clock (time credited to another platform is left out), so
    each day gets its share."""
    span = end_ts - start_ts
    if span <= 0:
        if not since <= start_ts < until:
            return {}
        return {_local_day(start_ts).isoformat(): float(seconds)}
    shares = {}
    cursor, stop = max(start_ts, since), min(end_ts, until)
    while cursor < stop:
        day = _local_day(cursor)
        day_end = min(_local_midnight(day + timedelta(days=1)), stop)
        shares[day.isoformat()] = seconds * (day_end - cursor) / span
        cursor = day_end
    return shares


def _unlocks_between(
    conn: sqlite3.Connection, player: str, since: float, until: float
) -> list[dict[str, Any]]:
    """One player's dated achievements in a period, oldest first. One that
    two sensors both reported counts once."""
    found = {}
    for (
        platform,
        label,
        game,
        key,
        console,
        name,
        about,
        tier,
        icon,
        ts,
    ) in conn.execute(
        "SELECT platform, platform_label, game, game_key, console, name,"
        " description, tier, icon_url, unlocked_ts FROM achievements"
        " WHERE player = ? AND unlocked_ts >= ? AND unlocked_ts < ?"
        " ORDER BY unlocked_ts, id",
        (player, max(since, _FIRST_UNLOCK_TS), until),
    ):
        store = _achievement_store(label, platform)
        found.setdefault(
            (store, key, console, name),
            {
                "name": name,
                "description": about,
                "game": game,
                "game_key": key,
                "platform": store,
                "tier": tier,
                "icon_url": icon,
                "unlocked_ts": ts,
            },
        )
    return list(found.values())


def _unlocks_by_day(
    conn: sqlite3.Connection, player: str, since: float, until: float
) -> dict[str, Any]:
    """How many achievements one player unlocked each day, by game, by
    platform, and by trophy tier, and the names each game was saved under."""
    totals: dict[str, Any] = {
        group: defaultdict(lambda: defaultdict(int))
        for group in ("games", "platforms", "tiers", "spellings")
    }
    for unlock in _unlocks_between(conn, player, since, until):
        day = _local_day(unlock["unlocked_ts"]).isoformat()
        totals["games"][day][unlock["game_key"]] += 1
        totals["platforms"][day][unlock["platform"]] += 1
        if unlock["tier"]:
            totals["tiers"][day][unlock["tier"]] += 1
        totals["spellings"][unlock["game_key"]][unlock["game"]] += 1
    return totals


def _game_unlocks(
    conn: sqlite3.Connection, player: str, key: str
) -> list[dict[str, Any]]:
    """One player's achievements in one game, newest first, then those whose
    store gave no date. One that two sensors both reported counts once."""
    found = {}
    for platform, label, console, name, about, tier, icon, ts in conn.execute(
        "SELECT platform, platform_label, console, name, description, tier,"
        " icon_url, unlocked_ts FROM achievements"
        " WHERE player = ? AND game_key = ? ORDER BY unlocked_ts DESC, id DESC",
        (player, key),
    ):
        store = _achievement_store(label, platform)
        dated = ts is not None and ts >= _FIRST_UNLOCK_TS
        found.setdefault(
            (store, console, name),
            {
                "name": name,
                "description": about,
                "platform": store,
                "tier": tier,
                "icon_url": icon,
                "unlocked_ts": ts if dated else None,
            },
        )
    return sorted(found.values(), key=lambda u: -(u["unlocked_ts"] or 0))


def _game_sessions(
    conn: sqlite3.Connection, player: str, key: str
) -> list[dict[str, Any]]:
    """One player's sessions of one game, oldest first."""
    return [
        {
            "game": game,
            "platform": platform,
            "label": label or platform,
            "start_time": start_time,
            "start_ts": start_ts,
            "seconds": seconds,
            "days": _seconds_by_day(start_ts, end_ts, seconds, 0.0, float("inf")),
        }
        for game, platform, label, start_time, start_ts, end_ts, seconds in conn.execute(
            "SELECT game, platform, platform_label, start_time, start_ts, end_ts,"
            " duration_seconds FROM sessions"
            " WHERE player = ? AND game_key = ? ORDER BY start_ts",
            (player, key),
        )
    ]


def _saved_games(conn: sqlite3.Connection, player: str) -> list[dict[str, Any]]:
    """Every game one player has sessions of, on each platform, under the name
    it was played with most."""
    names: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for key, platform, game, seconds, sessions in conn.execute(
        "SELECT game_key, platform, game, SUM(duration_seconds), COUNT(*)"
        " FROM sessions WHERE player = ? GROUP BY game_key, platform, game",
        (player,),
    ):
        names[key][game] += seconds
        totals[key, platform][0] += seconds
        totals[key, platform][1] += sessions
    return [
        {
            "game": max(names[key].items(), key=lambda item: item[1])[0],
            "platform": platform,
            "seconds": seconds,
            "sessions": sessions,
        }
        for (key, platform), (seconds, sessions) in totals.items()
    ]


def _started(conn: sqlite3.Connection) -> str | None:
    """The day saving began."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'started'").fetchone()
    return _local_day(float(row[0])).isoformat() if row else None


def _summarize(
    conn: sqlite3.Connection, player: str, since: float, until: float
) -> dict[str, Any] | None:
    """One player's totals for a period, or None if nothing was played."""
    games: dict[str, float] = defaultdict(float)
    spellings: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    platforms: dict[str, float] = defaultdict(float)
    days: dict[str, float] = defaultdict(float)
    longest: dict[str, Any] | None = None
    session_count = 0
    for game, key, label, platform, start_ts, end_ts, seconds in conn.execute(
        "SELECT game, game_key, platform_label, platform, start_ts, end_ts,"
        " duration_seconds FROM sessions"
        " WHERE player = ? AND start_ts < ? AND end_ts >= ? ORDER BY start_ts",
        (player, until, since),
    ):
        shares = _seconds_by_day(start_ts, end_ts, seconds, since, until)
        counted = sum(shares.values())
        if not counted:
            continue
        games[key] += counted
        spellings[key][game] += counted
        platforms[label or platform] += counted
        for day, share in shares.items():
            days[day] += share
        # A session belongs to the period it started in, so one that crosses
        # into the next isn't counted twice.
        if start_ts >= since:
            session_count += 1
            if longest is None or seconds > longest["seconds"]:
                longest = {"game": key, "seconds": seconds, "start_ts": start_ts}
    achievements = len(_unlocks_between(conn, player, since, until))
    if not games and not achievements:
        return None

    def _display(key: str) -> str:
        return max(spellings[key].items(), key=lambda item: item[1])[0]

    if longest:
        longest["game"] = _display(longest["game"])
    ranked = sorted(games.items(), key=lambda item: item[1], reverse=True)
    return {
        "total_seconds": sum(games.values()),
        "game_count": len(games),
        "session_count": session_count,
        "games": [(_display(key), seconds) for key, seconds in ranked],
        "longest_session": longest,
        "busiest_day": max(days.items(), key=lambda item: item[1]) if days else None,
        "top_platform": max(platforms.items(), key=lambda item: item[1])
        if platforms
        else None,
        "achievements": achievements,
    }


def _play_by_day(
    conn: sqlite3.Connection, player: str, since: float, until: float
) -> dict[str, dict[str, Any]]:
    """{platform: totals} for one player: seconds per day and game, the names
    each game was saved under, seconds per platform label (in all, and per
    day), and sessions."""
    found: dict[str, dict[str, Any]] = {}
    for platform, label, game, key, start_ts, end_ts, seconds in conn.execute(
        "SELECT platform, platform_label, game, game_key, start_ts, end_ts,"
        " duration_seconds FROM sessions"
        " WHERE player = ? AND start_ts < ? AND end_ts >= ?",
        (player, until, since),
    ):
        shares = _seconds_by_day(start_ts, end_ts, seconds, since, until)
        counted = sum(shares.values())
        if not counted:
            continue
        totals = found.setdefault(
            platform,
            {
                "days": defaultdict(lambda: defaultdict(float)),
                "spellings": defaultdict(lambda: defaultdict(float)),
                "labels": defaultdict(float),
                "label_days": defaultdict(lambda: defaultdict(float)),
                "sessions": 0,
                "longest": None,
            },
        )
        for day, share in shares.items():
            totals["days"][day][key] += share
            totals["label_days"][day][label or platform] += share
        totals["spellings"][key][game] += counted
        totals["labels"][label or platform] += counted
        # Counted in the period it started in, as in _summarize.
        if start_ts >= since:
            totals["sessions"] += 1
            if totals["longest"] is None or seconds > totals["longest"]["seconds"]:
                totals["longest"] = {"key": key, "seconds": seconds}
    return found


def _sessions_between(
    conn: sqlite3.Connection, player: str, since: float, until: float
) -> list[dict[str, Any]]:
    """One player's sessions in a period, oldest first. `seconds` is only the
    part inside it."""
    found = []
    for game, label, platform, start_ts, end_ts, seconds in conn.execute(
        "SELECT game, platform_label, platform, start_ts, end_ts,"
        " duration_seconds FROM sessions"
        " WHERE player = ? AND start_ts < ? AND end_ts >= ? ORDER BY start_ts",
        (player, until, since),
    ):
        counted = sum(_seconds_by_day(start_ts, end_ts, seconds, since, until).values())
        if counted:
            found.append(
                {
                    "game": game,
                    "platform": label or platform,
                    "start": dt_util.utc_from_timestamp(start_ts).isoformat(),
                    "end": dt_util.utc_from_timestamp(end_ts).isoformat(),
                    "seconds": round(counted),
                }
            )
    return found


# ---------------------------------------------------------------------------
# Event loop side
# ---------------------------------------------------------------------------


class PlayArchive:
    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self.path = Path(hass.config.path(ARCHIVE_FILENAME))
        self._pending: list[_Op] = []
        self._drain_task: Any = None
        # Goes up whenever the file may have changed.
        self._revision = 0
        self._answers: OrderedDict[tuple, tuple[int, Any]] = OrderedDict()

    def _on_damaged(self, kept_as: str, saved: int) -> None:
        """Called from the executor."""
        self._hass.loop.call_soon_threadsafe(self._report_damage, kept_as, saved)

    @callback
    def _changed(self) -> None:
        """What's kept is out of date, so there's no use in holding on to it."""
        self._revision += 1
        self._answers.clear()

    @callback
    def _report_damage(self, kept_as: str, saved: int) -> None:
        self._changed()
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            DAMAGED_ISSUE_ID,
            # Selecting Submit only clears the issue: there's nothing to do.
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=DAMAGED_ISSUE_ID,
            translation_placeholders={"file": kept_as, "saved": str(saved)},
        )

    # --- Writes ---

    @callback
    def _queue(self, op: _Op) -> None:
        if len(self._pending) >= _MAX_PENDING:
            del self._pending[0]
        self._pending.append(op)
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = self._hass.async_create_task(
                self._drain(), "gaming_status_play_archive"
            )

    async def _drain(self) -> None:
        while self._pending:
            ops, self._pending = self._pending, []
            try:
                retry, changed = await self._hass.async_add_executor_job(
                    _run_ops, self.path, ops, self._on_damaged
                )
            except (sqlite3.Error, OSError) as err:
                _LOGGER.warning("Gaming Status: play history not saved yet: %s", err)
                retry, changed = ops, True
            if changed:
                self._changed()
            if retry:
                # Tried again with the next change.
                self._pending = (retry + self._pending)[-_MAX_PENDING:]
                return

    async def async_flush(self) -> None:
        """Wait until every change so far has been written (or has failed)."""
        if self._drain_task is not None and not self._drain_task.done():
            # Shielded: a dashboard or page visitor that leaves cancels its
            # own request, and mustn't cancel the write it was waiting for.
            await asyncio.shield(self._drain_task)

    async def _async_apply(self, op: _Op) -> Any:
        """Queue a change behind the ones already waiting and return its
        result, or None if it couldn't be written yet."""
        result: list[Any] = []

        def _capture(conn: sqlite3.Connection) -> None:
            result[:] = [op(conn)]

        self._queue(_capture)
        await self.async_flush()
        return result[0] if result else None

    @callback
    def record_sessions(self, player: str, platform: str, entries: list[dict]) -> None:
        """Add finished sessions. One already saved is updated, not repeated."""
        rows = [
            row
            for entry in entries
            if isinstance(entry, dict)
            and (row := _session_row(player, platform, entry)) is not None
        ]
        if rows:
            self._queue(lambda conn: _save_sessions(conn, rows))

    @callback
    def record_achievements(
        self, player: str, platform: str, entries: list[dict]
    ) -> None:
        copies = [
            dict(entry)
            for entry in entries
            if isinstance(entry, dict) and entry.get("game") and entry.get("name")
        ]

        def _op(conn: sqlite3.Connection) -> None:
            for entry in copies:
                _save_achievement(conn, player, platform, entry)

        if copies:
            self._queue(_op)

    @callback
    def record_unlocks(
        self,
        player: str,
        platform: str,
        unlocks: list[dict],
        *,
        game: str,
        console: str | None,
        label: str,
        relabel: bool = False,
    ) -> None:
        """Add every unlock a platform lists for one game. `relabel` moves
        ones already saved to this store's label."""
        copies = [dict(unlock) for unlock in unlocks if unlock.get("name")]
        context = {"game": game, "console": console, "platform": label}
        if copies and game:
            self._queue(
                lambda conn: _save_unlocks(
                    conn, player, platform, context, copies, relabel
                )
            )

    @callback
    def drop_session(self, player: str, platform: str, entry: dict) -> None:
        """Remove one session, such as a segment that turned out to continue."""
        start_time = entry.get("start_time")
        key = _normalize_game_name(entry.get("game"))
        self._queue(
            lambda conn: conn.execute(
                "DELETE FROM sessions WHERE player = ? AND platform = ?"
                " AND start_time = ? AND game_key = ?",
                (player, platform, start_time, key),
            )
        )

    async def async_rename_game(
        self,
        player: str,
        platform: str,
        old_name: str,
        new_name: str,
        start_times: list[str],
        unlocks: list[tuple[str, str]],
    ) -> int:
        """Returns how many rows changed."""

        def _op(conn: sqlite3.Connection) -> int:
            sessions, achievements = _matching_ids(
                conn, player, platform, old_name, start_times, unlocks
            )
            _rename_rows(conn, _RENAME_SESSION, _DELETE_SESSION, sessions, new_name)
            _rename_rows(
                conn, _RENAME_ACHIEVEMENT, _DELETE_ACHIEVEMENT, achievements, new_name
            )
            return len(sessions) + len(achievements)

        return await self._async_apply(_op) or 0

    async def async_delete_game(
        self,
        player: str,
        platform: str,
        game: str,
        start_times: list[str],
        unlocks: list[tuple[str, str]],
    ) -> int:
        """Returns how many rows were deleted."""

        def _op(conn: sqlite3.Connection) -> int:
            sessions, achievements = _matching_ids(
                conn, player, platform, game, start_times, unlocks
            )
            conn.executemany(_DELETE_SESSION, [(i,) for i in sessions])
            conn.executemany(_DELETE_ACHIEVEMENT, [(i,) for i in achievements])
            _mark_cleared(
                conn, _cleared_key(player, platform, _normalize_game_name(game))
            )
            return len(sessions) + len(achievements)

        return await self._async_apply(_op) or 0

    async def async_clear_sessions(self) -> None:
        """Reset History: every player's sessions, but not achievements."""

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM sessions")
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES ('started', ?)", (str(time.time()),)
            )

        await self._async_apply(_op)

    async def async_clear_achievements(self, player: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM achievements WHERE player = ?", (player,))
            _mark_cleared(conn, _cleared_key(player))

        await self._async_apply(_op)

    async def async_set_meta(self, key: str, value: str) -> None:
        await self._async_apply(
            lambda conn: conn.execute(
                "INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value)
            )
        )

    # --- Reads ---

    async def _async_read(self, op: _Op) -> Any:
        """None if the file can't be read."""
        await self.async_flush()
        try:
            return await self._hass.async_add_executor_job(
                _read_op, self.path, op, self._on_damaged
            )
        except (sqlite3.Error, OSError) as err:
            _LOGGER.warning("Gaming Status: couldn't read play history: %s", err)
            return None

    async def _async_read_kept(self, key: tuple, op: _Op) -> Any:
        """_async_read, reusing the last answer to the same question until
        something is saved. Callers must not change the answer."""
        await self.async_flush()
        # Days depend on the time zone.
        key = (*key, str(dt_util.DEFAULT_TIME_ZONE))
        revision = self._revision
        kept = self._answers.get(key)
        if kept is not None and kept[0] == revision:
            self._answers.move_to_end(key)
            return kept[1]
        answer = await self._async_read(op)
        if answer is not None and revision == self._revision:
            self._answers[key] = (revision, answer)
            self._answers.move_to_end(key)
            while len(self._answers) > _MAX_KEPT_ANSWERS:
                self._answers.popitem(last=False)
        return answer

    async def async_find_sessions(
        self, player: str, platform: str, start_time: Any
    ) -> list[dict[str, Any]]:
        """The saved sessions that started at a moment, in the sensors' own
        shape, however the time is written. A time without seconds, as cards
        show it, finds the ones that started in that minute, closest first."""
        start_ts = _timestamp(start_time)
        if start_ts is None:
            return []
        within = 60 if start_ts % 60 == 0 else 1
        rows = await self._async_read(
            lambda conn: conn.execute(
                "SELECT game, platform_label, gamertag, start_time, end_time,"
                " start_ts, duration_seconds FROM sessions WHERE player = ?"
                " AND platform = ? AND start_ts > ? AND start_ts < ?"
                " ORDER BY ABS(start_ts - ?)",
                (player, platform, start_ts - 1, start_ts + within, start_ts),
            ).fetchall()
        )
        return [
            {
                "game": game,
                "platform": label,
                "gamertag": gamertag,
                "start_time": start,
                "end_time": end,
                "duration_seconds": seconds,
                "date": _local_day(timestamp).isoformat(),
            }
            for game, label, gamertag, start, end, timestamp, seconds in rows or []
        ]

    async def async_get_meta(self, key: str) -> str | None:
        row = await self._async_read(
            lambda conn: conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        )
        return row[0] if row else None

    async def async_summaries(
        self, players: Iterable[str], since: datetime, until: datetime
    ) -> dict[str, dict[str, Any]] | None:
        """{player: totals} for a period, leaving out players with none."""
        wanted = list(players)
        start, end = since.timestamp(), until.timestamp()

        def _op(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            found = ((p, _summarize(conn, p, start, end)) for p in wanted)
            return {player: summary for player, summary in found if summary}

        return await self._async_read(_op)

    async def async_play_by_day(
        self, players: Iterable[str], since: datetime | None, until: datetime
    ) -> dict[str, Any] | None:
        """{"players": {player: _play_by_day}, "started": when saving began,
        "earlier": whether any of them played before `since`}. A `since` of
        None is all time."""
        wanted = list(players)
        start, end = since.timestamp() if since else 0.0, until.timestamp()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            return {
                "players": {p: _play_by_day(conn, p, start, end) for p in wanted},
                "earlier": any(
                    conn.execute(
                        "SELECT 1 FROM sessions WHERE player = ? AND start_ts < ?"
                        " LIMIT 1",
                        (player, start),
                    ).fetchone()
                    for player in wanted
                ),
                "started": _started(conn),
            }

        return await self._async_read_kept(
            ("play", tuple(sorted(wanted)), start, end), _op
        )

    async def async_sessions(
        self, players: Iterable[str], since: datetime, until: datetime
    ) -> dict[str, list[dict[str, Any]]] | None:
        """{player: sessions} for a period."""
        wanted = list(players)
        start, end = since.timestamp(), until.timestamp()
        return await self._async_read(
            lambda conn: {p: _sessions_between(conn, p, start, end) for p in wanted}
        )

    async def async_saved_games(self, player: str) -> list[dict[str, Any]] | None:
        """_saved_games for one player."""
        return await self._async_read_kept(
            ("games", player), lambda conn: _saved_games(conn, player)
        )

    async def async_game(self, player: str, key: str) -> dict[str, Any] | None:
        """Everything saved about one player and one game, by its normalized
        name."""
        return await self._async_read(
            lambda conn: {
                "sessions": _game_sessions(conn, player, key),
                "unlocks": _game_unlocks(conn, player, key),
                "started": _started(conn),
            }
        )

    async def async_unlocks_by_day(
        self, players: Iterable[str], since: datetime | None, until: datetime
    ) -> dict[str, Any] | None:
        """Like async_play_by_day, but for achievements (_unlocks_by_day)."""
        wanted = list(players)
        start, end = since.timestamp() if since else 0.0, until.timestamp()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            return {
                "players": {p: _unlocks_by_day(conn, p, start, end) for p in wanted},
                "earlier": any(
                    conn.execute(
                        "SELECT 1 FROM achievements WHERE player = ?"
                        " AND unlocked_ts >= ? AND unlocked_ts < ? LIMIT 1",
                        (player, _FIRST_UNLOCK_TS, start),
                    ).fetchone()
                    for player in wanted
                ),
                "started": _started(conn),
            }

        return await self._async_read_kept(
            ("unlocks", tuple(sorted(wanted)), start, end), _op
        )

    async def async_unlocks(
        self, players: Iterable[str], since: datetime, until: datetime
    ) -> dict[str, list[dict[str, Any]]] | None:
        """{player: achievements} for a period."""
        wanted = list(players)
        start, end = since.timestamp(), until.timestamp()
        return await self._async_read(
            lambda conn: {p: _unlocks_between(conn, p, start, end) for p in wanted}
        )

    async def async_status(self) -> dict[str, Any]:
        """Counts for diagnostics."""

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            sessions, first = conn.execute(
                "SELECT COUNT(*), MIN(start_time) FROM sessions"
            ).fetchone()
            return {
                "sessions": sessions,
                "first_session": first,
                "achievements": conn.execute(
                    "SELECT COUNT(*) FROM achievements"
                ).fetchone()[0],
                "size_bytes": self.path.stat().st_size,
            }

        status = await self._async_read(_op) or {"readable": False}
        return {**status, "unsaved_changes": len(self._pending)}
