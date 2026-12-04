import asyncio
import sqlite3
import stat
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from python.models.query import Query
from python.persistence.attachment_store import AttachmentStore, ChannelState
from python.search.search_models import SearchResult


def attachment(message_id, attachment_id, *, channel_id=1, **attributes):
    result = SearchResult(
        objectId=attachment_id,
        author_id=5,
        content="Message text with Straße",
        filename="Straße.STO",
        content_type=None,
        filetype="STO",
        channel_id=channel_id,
        message_id=message_id,
        url=f"https://cdn.discordapp.com/attachments/{attachment_id}",
        jump_url=f"https://discord.com/channels/10/{channel_id}/{message_id}",
        created_at="2026-01-01T00:00:00+00:00",
    )
    return replace(result, **attributes)


def test_candidates_filter_and_resume_within_a_message(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "index")
        await store.init()
        try:
            assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
            assert stat.S_IMODE((tmp_path / "index-wal").stat().st_mode) == 0o600
            await store.write_history(
                1, {106: [attachment(106, 6)], 100: [attachment(100, 10), attachment(100, 9)],
                    90: [attachment(90, 7)], 80: [attachment(80, 8)],
                    95: [attachment(95, 5, author_id=12)],
                    97: [attachment(97, 4, filename="Other.STO")]},
                upper_id=None, lower_id=None, state=ChannelState(complete=True),
            )
            await store.apply_message(2, 103, [attachment(103, 11, channel_id=2)])

            query = Query(exact=True, filename="STRASSE.sto", content="STRASSE",
                          custom_filetype=" .sto ", author=SimpleNamespace(id=5))
            query.before = SimpleNamespace(id=106)
            query.after = SimpleNamespace(id=80)
            assert await store.fetch_candidates(1, query, limit=1) == [attachment(100, 9)]
            assert await store.fetch_candidates(1, query, (100, 9), limit=2) == [
                attachment(100, 10), attachment(90, 7),
            ]
            assert await store.fetch_candidates(1, query, (100, None)) == [attachment(90, 7)]
            assert await store.fetch_candidates(1, query, (90, 7)) == []
            assert await store.fetch_candidates(1, Query(filename="different", exact=False), limit=1) == [
                attachment(106, 6),
            ]

            # The search released its read transaction before returning the page.
            with sqlite3.connect(store.path) as other_connection:
                assert other_connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
            assert store.disk_usage()[1] == 0
        finally:
            await store.close()

    asyncio.run(run())


def test_reconciliation_replaces_deleted_and_edited_rows_and_preserves_checkpoint(tmp_path):
    async def run():
        path = tmp_path / "index.sqlite3"
        store = AttachmentStore(path)
        await store.init()
        try:
            await store.write_history(
                1, {mid: [attachment(mid, mid)] for mid in (100, *range(260, 600), 90, 83, 82, 81, 80, 79)},
                upper_id=None, lower_id=None, state=None,
            )
            updated = attachment(90, 9, content="An edit")
            last_page = ChannelState(before_id=80, newest_id=100, complete=False)
            await store.write_history(
                1, {90: [updated], 83: [], 82: [], 81: [], 80: [attachment(80, 80)]},
                upper_id=None, lower_id=80, state=last_page, skipped_ids=[81, 100],
            )
            assert await store.fetch_candidates(1, Query()) == [
                attachment(100, 100), updated, attachment(81, 81), attachment(80, 80), attachment(79, 79),
            ]
        finally:
            await store.close()

        store = AttachmentStore(path)
        await store.init()
        try:
            assert await store.channel_state(1) == last_page
            # Omitting the checkpoint refreshes the range while preserving the older-history cursor.
            await store.write_history(1, {90: [updated]}, upper_id=None, lower_id=90, state=None)
            assert await store.channel_state(1) == last_page
            await store.delete_messages(1, (90, 81))
            assert await store.fetch_candidates(1, Query()) == [attachment(80, 80), attachment(79, 79)]
            await store.drop_channel(1)
            assert await store.channel_state(1) is None
            assert await store.fetch_candidates(1, Query()) == []
        finally:
            await store.close()

    asyncio.run(run())


def test_failed_history_write_rolls_back_rows_and_checkpoint(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "index.sqlite3")
        await store.init()
        try:
            previous = ChannelState(before_id=100, newest_id=100, complete=False)
            await store.write_history(1, {100: [attachment(100, 10)]},
                                      upper_id=None, lower_id=100, state=previous)
            duplicate_attachment = attachment(90, 9)
            with pytest.raises(sqlite3.IntegrityError):
                await store.write_history(1, {90: [duplicate_attachment, duplicate_attachment]},
                                          upper_id=None, lower_id=90, state=ChannelState(complete=True))
            assert await store.channel_state(1) == previous
            assert await store.fetch_candidates(1, Query()) == [attachment(100, 10)]
            await store.write_history(1, {90: [duplicate_attachment]}, upper_id=100, lower_id=90, state=None)
            assert await store.fetch_candidates(1, Query()) == [attachment(100, 10), duplicate_attachment]

            # Simulate SQLite running out of space without filling the test filesystem.
            async with store._db.execute("PRAGMA page_count") as cursor:
                pages = (await cursor.fetchone())[0]
            async with store._db.execute(f"PRAGMA max_page_count = {pages}") as cursor:
                await cursor.fetchone()
            with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
                await store.apply_message(1, 110, [attachment(110, 11, content="x" * 512 * 1024)])
            assert await store.channel_state(1) == previous
            assert await store.fetch_candidates(1, Query()) == [attachment(100, 10), duplicate_attachment]
        finally:
            await store.close()

    asyncio.run(run())


def test_legacy_full_and_recent_checkpoints_survive_independently(tmp_path):
    path = tmp_path / "index.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE channel_history (
                channel_id INTEGER PRIMARY KEY,
                before_id INTEGER,
                newest_id INTEGER,
                complete INTEGER NOT NULL
            )
        """)
        db.execute("INSERT INTO channel_history VALUES (1, 50, 100, 0)")

    full = ChannelState(before_id=50, newest_id=100, complete=False)
    recent = ChannelState(before_id=None, newest_id=105, complete=True, floor_id=75)

    async def run():
        store = AttachmentStore(path)
        await store.init()
        try:
            assert await store.channel_state(1, full=True) == full
            assert await store.channel_state(1, full=False) is None
            await store.apply_message(1, 50, [attachment(50, 50)])
            await store.write_history(
                1, {105: [attachment(105, 105)]},
                upper_id=None, lower_id=75, state=recent, full=False,
            )
        finally:
            await store.close()

        store = AttachmentStore(path)
        await store.init()
        try:
            assert await store.channel_state(1, full=True) == full
            assert await store.channel_state(1, full=False) == recent
            assert await store.fetch_candidates(1, Query()) == [attachment(105, 105), attachment(50, 50)]
            await store.drop_channel(1)
            assert await store.channel_state(1, full=True) is None
            assert await store.channel_state(1, full=False) is None
        finally:
            await store.close()

    asyncio.run(run())


def test_full_history_request_is_idempotent_and_persists_across_reopen(tmp_path):
    async def run():
        path = tmp_path / "index.sqlite3"
        store = AttachmentStore(path)
        await store.init()
        try:
            assert not await store.is_full_history_requested(10)
            assert await store.request_full_history(10)
            assert not await store.request_full_history(10)
            assert await store.request_full_history(20)
        finally:
            await store.close()

        store = AttachmentStore(path)
        await store.init()
        try:
            assert await store.is_full_history_requested(10)
            assert await store.is_full_history_requested(20)
            assert not await store.is_full_history_requested(30)
            await store.remove_full_history_request(10)
            assert not await store.is_full_history_requested(10)
            assert await store.is_full_history_requested(20)
        finally:
            await store.close()

    asyncio.run(run())
