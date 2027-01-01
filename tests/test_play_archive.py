"""The play history file: damage, cancellation, and kept answers."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.gaming_status import play_archive
from custom_components.gaming_status.const import DOMAIN
from custom_components.gaming_status.play_archive import DAMAGED_ISSUE_ID, PlayArchive

from .conftest import STARTED

PAGE = 4096


@pytest.fixture
async def archive(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    archive = PlayArchive(hass)
    start = dt_util.utcnow().replace(microsecond=0) - timedelta(days=900)
    archive.record_sessions(
        "maya",
        "steam",
        [
            {
                "game": f"Game {n % 40}",
                "platform": "Steam",
                "gamertag": "MayaPlays",
                "start_time": (start + timedelta(hours=n * 10)).isoformat(),
                "end_time": (start + timedelta(hours=n * 10 + 1)).isoformat(),
                "duration_seconds": 3600,
            }
            for n in range(2000)
        ],
    )
    archive.record_achievements(
        "maya",
        "steam",
        [
            {"game": "Hades", "name": f"Win {n}", "unlocked_at": start.isoformat()}
            for n in range(300)
        ],
    )
    await archive.async_flush()
    return archive


def count(path, table="sessions") -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def table_pages(path, table) -> list[int]:
    """The pages that hold a table's rows, in order."""
    with closing(sqlite3.connect(path)) as conn:
        root = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)
        ).fetchone()[0]
    data = path.read_bytes()
    header = data[(root - 1) * PAGE :][:12]
    if header[0] == 13:
        return [root]
    cells = int.from_bytes(header[3:5])
    offsets = data[(root - 1) * PAGE + 12 :][: cells * 2]
    return [
        int.from_bytes(
            data[(root - 1) * PAGE + int.from_bytes(offsets[i * 2 : i * 2 + 2]) :][:4]
        )
        for i in range(cells)
    ]


def ruin(path, pages) -> None:
    data = bytearray(path.read_bytes())
    for page in pages:
        data[(page - 1) * PAGE : page * PAGE] = b"\xa5" * PAGE
    path.write_bytes(bytes(data))


def issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, DAMAGED_ISSUE_ID)


def new_session(archive):
    """The same session each time, so saving it twice adds one."""
    now = STARTED
    archive.record_sessions(
        "maya",
        "steam",
        [
            {
                "game": "Celeste",
                "start_time": (now - timedelta(hours=1)).isoformat(),
                "end_time": now.isoformat(),
                "duration_seconds": 3600,
            }
        ],
    )


async def test_damage_in_the_middle_keeps_the_rest(hass, archive, tmp_path):
    pages = table_pages(archive.path, "sessions")
    assert len(pages) > 20
    ruin(archive.path, [pages[5], pages[6], pages[15]])
    summary = await archive.async_summaries(
        ["maya"], dt_util.utc_from_timestamp(0), dt_util.utcnow()
    )
    await hass.async_block_till_done()
    # Three pages of about 25 rows each are gone, and everything else is kept.
    saved = summary["maya"]["session_count"]
    assert 1850 < saved < 2000
    assert count(archive.path) == saved
    assert count(archive.path, "achievements") == 300
    assert await archive.async_get_meta("started")
    kept = list(tmp_path.glob("*.corrupt-*"))
    assert len(kept) == 1
    assert issue(hass).translation_placeholders == {
        "file": kept[0].name,
        "saved": str(saved + 300),
    }


async def test_a_change_that_finds_damage_isnt_lost(hass, archive):
    with closing(sqlite3.connect(archive.path)) as conn:
        roots = [
            row[0]
            for row in conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE tbl_name = 'sessions'"
                " AND type = 'index'"
            )
        ]
    ruin(archive.path, roots)
    new_session(archive)
    await archive.async_flush()
    await hass.async_block_till_done()
    # Only the indexes were damaged, so every session is still there.
    assert count(archive.path) == 2001
    assert issue(hass) is not None


@pytest.mark.parametrize("content", [b"not a database" * 1000, b"\0" * 9000])
async def test_an_unreadable_file_starts_over(hass, archive, tmp_path, content):
    archive.path.write_bytes(content)
    new_session(archive)
    await archive.async_flush()
    await hass.async_block_till_done()
    assert count(archive.path) == 1
    assert [f.read_bytes() for f in tmp_path.glob("*.corrupt-*")] == [content]
    assert issue(hass).translation_placeholders["saved"] == "0"


async def test_two_requests_finding_damage_set_it_aside_once(hass, archive, tmp_path):
    ruin(archive.path, table_pages(archive.path, "sessions")[3:5])
    whole = (dt_util.utc_from_timestamp(0), dt_util.utcnow())
    first, second = await asyncio.gather(
        archive.async_summaries(["maya"], *whole),
        archive.async_sessions(["maya"], *whole),
    )
    assert first["maya"]["session_count"] == len(second["maya"]) > 1900
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 1


async def test_a_busy_file_isnt_damaged(hass, archive, tmp_path):
    with (
        patch.object(play_archive, "_BUSY_TIMEOUT_SECONDS", 0.05),
        closing(sqlite3.connect(archive.path)) as other,
    ):
        other.execute("BEGIN EXCLUSIVE")
        new_session(archive)
        await archive.async_flush()
        assert len(archive._pending) == 1
    assert not list(tmp_path.glob("*.corrupt-*"))
    new_session(archive)
    await archive.async_flush()
    assert count(archive.path) == 2001
    assert issue(hass) is None


async def test_a_visitor_leaving_doesnt_cancel_a_write(hass, archive):
    release = asyncio.Event()
    real = hass.async_add_executor_job

    async def slow(target, *args):
        await release.wait()
        return await real(target, *args)

    with patch.object(hass, "async_add_executor_job", slow):
        new_session(archive)
        visitor = hass.async_create_task(archive.async_get_meta("started"))
        await asyncio.sleep(0)
        visitor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await visitor
        release.set()
        await archive.async_flush()
    assert count(archive.path) == 2001


async def test_answers_are_kept_until_something_is_saved(hass, archive):
    since, until = dt_util.utcnow() - timedelta(days=30), dt_util.utcnow()
    with patch.object(
        play_archive, "_read_op", side_effect=play_archive._read_op
    ) as reads:
        first = await archive.async_play_by_day(["maya"], since, until)
        assert await archive.async_play_by_day(["maya"], since, until) is first
        assert reads.call_count == 1
        await archive.async_unlocks_by_day(["maya"], since, until)
        assert reads.call_count == 2
        await archive.async_play_by_day(["maya"], since, until + timedelta(days=1))
        assert reads.call_count == 3
        new_session(archive)
        again = await archive.async_play_by_day(["maya"], since, dt_util.utcnow())
        assert "celeste" in again["players"]["maya"]["steam"]["spellings"]
        await archive.async_play_by_day(["maya"], since, until)
        assert reads.call_count == 5


async def test_saving_the_same_again_changes_nothing(hass, archive):
    """The sensors send all they have at every start."""
    unlock = {
        "game": "Celeste",
        "name": "Reached the summit",
        "platform": "Steam",
        "unlocked_at": "2026-06-10T12:00:00+00:00",
    }

    def _save(**changes):
        new_session(archive)
        archive.record_achievements("maya", "steam", [{**unlock, **changes}])

    _save()
    await archive.async_flush()
    since, until = dt_util.utcnow() - timedelta(days=30), dt_util.utcnow()
    first = await archive.async_play_by_day(["maya"], since, until)
    revision = archive._revision
    for _ in range(3):
        _save()
        # Nothing new to say, so what's saved stays.
        _save(platform=None)
    await archive.async_flush()
    assert archive._revision == revision
    assert await archive.async_play_by_day(["maya"], since, until) is first

    _save(description="Climb the mountain")
    await archive.async_flush()
    assert archive._revision == revision + 1
    # What was kept for the cards is freed.
    assert not archive._answers
