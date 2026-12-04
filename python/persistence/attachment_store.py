"""Disk-backed attachment metadata and channel history checkpoints."""

import asyncio
import os
from collections.abc import Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import aiosqlite
import discord

from ..models.query import Query
from ..search.search_models import SearchResult


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS full_history_requests (
    guild_id INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS channel_history (
    channel_id INTEGER PRIMARY KEY,
    before_id INTEGER,
    newest_id INTEGER,
    complete INTEGER NOT NULL,
    floor_id INTEGER
);

CREATE TABLE IF NOT EXISTS recent_channel_history (
    channel_id INTEGER PRIMARY KEY,
    before_id INTEGER,
    newest_id INTEGER,
    complete INTEGER NOT NULL,
    floor_id INTEGER
);

-- A rowid table keeps larger message bodies inline on ordinary table pages.
CREATE TABLE IF NOT EXISTS indexed_messages (
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    content TEXT NOT NULL,
    jump_url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, message_id)
);
CREATE TABLE IF NOT EXISTS indexed_attachments (
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    attachment_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    filename_folded TEXT NOT NULL,
    content_type TEXT,
    filetype TEXT NOT NULL,
    filetype_folded TEXT NOT NULL,
    url TEXT NOT NULL,
    PRIMARY KEY (channel_id, message_id DESC, attachment_id),
    FOREIGN KEY (channel_id, message_id) REFERENCES indexed_messages ON DELETE CASCADE
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS indexed_attachments_by_filename
    ON indexed_attachments (channel_id, filename_folded, message_id DESC, attachment_id);
CREATE INDEX IF NOT EXISTS indexed_attachments_by_extension
    ON indexed_attachments (channel_id, filetype_folded, message_id DESC, attachment_id);

CREATE TEMP TABLE IF NOT EXISTS history_page_ids (message_id INTEGER PRIMARY KEY);
"""

INSERT_MESSAGE = """
INSERT INTO indexed_messages (channel_id, message_id, author_id, content, jump_url, created_at)
VALUES (?, ?, ?, ?, ?, ?)
"""
INSERT_ATTACHMENT = """
INSERT INTO indexed_attachments (channel_id, message_id, attachment_id, filename,
                                 filename_folded, content_type, filetype, filetype_folded, url)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
DELETE_MESSAGE = "DELETE FROM indexed_messages WHERE channel_id = ? AND message_id = ?"
DELETE_BATCH_SIZE = 256


@dataclass(frozen=True)
class ChannelState:
    before_id: int | None = None
    newest_id: int | None = None
    complete: bool = False
    # Inclusive lower bound for this history pass. None means no cutoff.
    floor_id: int | None = None


def _date_id(bound, *, high: bool) -> int:
    if isinstance(bound, datetime):
        bound = discord.utils.time_snowflake(bound, high=high)
    else:
        bound = bound.id
    # SQLite INTEGER parameters must be signed 64-bit, even for far-future dates.
    return max(-(2**63), min(bound, 2**63 - 1))


class AttachmentStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._db = None
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        db = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            db.row_factory = aiosqlite.Row
            await db.create_function("casefold", 1, str.casefold, deterministic=True)
            async with db.execute("PRAGMA journal_mode = WAL") as cursor:
                await cursor.fetchone()
            for pragma in (
                "PRAGMA synchronous = NORMAL",
                "PRAGMA foreign_keys = ON",
                "PRAGMA cache_size = -2000",
                "PRAGMA journal_size_limit = 4194304",
            ):
                async with db.execute(pragma):
                    pass
            async with db.executescript(SCHEMA_SQL):
                pass
            await self._migrate_channel_history(db)
        except BaseException:
            await db.close()
            raise
        self._db = db

    @staticmethod
    async def _migrate_channel_history(db) -> None:
        # Earlier builds stored full-history progress in this same table.
        async with db.execute("BEGIN IMMEDIATE"):
            pass
        try:
            async with db.execute("PRAGMA table_info(channel_history)") as fields:
                columns = {row["name"] async for row in fields}
            if "floor_id" not in columns:
                async with db.execute("ALTER TABLE channel_history ADD COLUMN floor_id INTEGER"):
                    pass
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    async def close(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    @asynccontextmanager
    async def _transaction(self):
        # One connection serves readers and the writer. Keep a read from joining a
        # write transaction, and roll back failed batches before releasing the lock.
        async with self._lock:
            try:
                async with self._db.execute("BEGIN IMMEDIATE"):
                    pass
                yield self._db
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

    @staticmethod
    def _history_table(full: bool) -> str:
        return "channel_history" if full else "recent_channel_history"

    async def is_full_history_requested(self, guild_id: int) -> bool:
        async with self._lock, self._db.execute(
            "SELECT 1 FROM full_history_requests WHERE guild_id = ?", (guild_id,),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def request_full_history(self, guild_id: int) -> bool:
        async with self._transaction() as db:
            async with db.execute(
                "INSERT INTO full_history_requests (guild_id) VALUES (?) ON CONFLICT (guild_id) DO NOTHING",
                (guild_id,),
            ) as cursor:
                return cursor.rowcount == 1

    async def remove_full_history_request(self, guild_id: int) -> None:
        async with self._transaction() as db:
            async with db.execute("DELETE FROM full_history_requests WHERE guild_id = ?", (guild_id,)):
                pass

    async def channel_state(self, channel_id: int, *, full: bool = True) -> ChannelState | None:
        table = self._history_table(full)
        async with self._lock, self._db.execute(
            f"SELECT before_id, newest_id, complete, floor_id FROM {table} WHERE channel_id = ?",
            (channel_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return ChannelState(row["before_id"], row["newest_id"], bool(row["complete"]), row["floor_id"])

    async def write_history(
        self,
        channel_id: int,
        messages: Mapping[int, Sequence[SearchResult]],
        *,
        upper_id: int | None,
        lower_id: int | None,
        state: ChannelState | None,
        full: bool = True,
        skipped_ids: Iterable[int] = (),
    ) -> None:
        """Reconcile a scanned interval and advance the checkpoint only after all writes."""
        skipped_ids = frozenset(skipped_ids)
        clauses = [
            "channel_id = ?",
            "message_id NOT IN (SELECT message_id FROM history_page_ids)",
        ]
        params = [channel_id]
        if upper_id is not None:
            clauses.append("message_id < ?")
            params.append(upper_id)
        if lower_id is not None:
            clauses.append("message_id >= ?")
            params.append(lower_id)

        replacements = {mid: rows for mid, rows in messages.items() if mid not in skipped_ids}
        while True:
            async with self._transaction() as db:
                async with db.executemany(
                    "INSERT OR IGNORE INTO history_page_ids VALUES (?)",
                    ((message_id,) for group in (messages, skipped_ids) for message_id in group),
                ):
                    pass
                deleted = await self._delete_batch(db, channel_id, clauses, params)
                async with db.execute("DELETE FROM history_page_ids"):
                    pass
                if deleted == DELETE_BATCH_SIZE:
                    # A sparse page can span many previously indexed, now deleted messages.
                    # Commit its removals in batches and leave the old checkpoint until done.
                    continue
                await self._replace_messages(db, channel_id, replacements)
                if state is not None:
                    await self._write_channel_state(db, channel_id, state, full=full)
                return

    async def _write_channel_state(self, db, channel_id, state, *, full: bool):
        table = self._history_table(full)
        async with db.execute(
            f"""
            INSERT INTO {table} (channel_id, before_id, newest_id, complete, floor_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET before_id = excluded.before_id,
                newest_id = excluded.newest_id, complete = excluded.complete, floor_id = excluded.floor_id
            """,
            (channel_id, state.before_id, state.newest_id, state.complete, state.floor_id),
        ):
            pass

    @staticmethod
    async def _delete_batch(db, channel_id, clauses, params) -> int:
        async with db.execute(
            f"""
            DELETE FROM indexed_messages WHERE channel_id = ? AND message_id IN (
                SELECT message_id FROM indexed_messages WHERE {' AND '.join(clauses)} LIMIT ?
            )
            """,
            (channel_id, *params, DELETE_BATCH_SIZE),
        ) as deleted:
            return deleted.rowcount

    async def apply_message(
        self, channel_id: int, message_id: int, results: Sequence[SearchResult]
    ) -> None:
        async with self._transaction() as db:
            await self._replace_messages(db, channel_id, {message_id: results})

    @staticmethod
    async def _replace_messages(db, channel_id, messages):
        async with db.executemany(DELETE_MESSAGE, ((channel_id, mid) for mid in messages)):
            pass
        with_attachments = ((mid, rows[0]) for mid, rows in messages.items() if rows)
        async with db.executemany(
            INSERT_MESSAGE,
            ((channel_id, mid, row.author_id, row.content, row.jump_url, row.created_at)
             for mid, row in with_attachments),
        ):
            pass
        async with db.executemany(
            INSERT_ATTACHMENT,
            ((channel_id, mid, row.objectId, row.filename, row.filename.casefold(),
              row.content_type, row.filetype, row.filetype.casefold(), row.url)
             for mid, rows in messages.items() for row in rows),
        ):
            pass

    async def delete_messages(self, channel_id: int, messages: Iterable[int]) -> None:
        async with self._transaction() as db:
            async with db.executemany(DELETE_MESSAGE, ((channel_id, mid) for mid in messages)):
                pass

    async def drop_channel(self, channel_id: int) -> None:
        async with self._transaction() as db:
            async with db.execute("DELETE FROM channel_history WHERE channel_id = ?", (channel_id,)):
                pass
            async with db.execute("DELETE FROM recent_channel_history WHERE channel_id = ?", (channel_id,)):
                pass
        while True:
            async with self._transaction() as db:
                if await self._delete_batch(db, channel_id, ("channel_id = ?",), (channel_id,)) < DELETE_BATCH_SIZE:
                    return

    async def fetch_candidates(
        self, channel_id: int, query: Query, cursor=None, *, limit: int = 128
    ) -> list[SearchResult]:
        """Read one keyset page, releasing the database cursor before scoring results."""
        if limit < 1:
            raise ValueError("Candidate limit must be positive")
        if query.channel and query.channel.id != channel_id:
            return []
        clauses = ["a.channel_id = ?"]
        params = [channel_id]
        if query.before is not None:
            clauses.append("a.message_id < ?")
            params.append(_date_id(query.before, high=False))
        if query.after is not None:
            clauses.append("a.message_id > ?")
            params.append(_date_id(query.after, high=True))
        if cursor is not None:
            last_message, last_attachment = cursor
            if last_attachment is None:
                clauses.append("a.message_id < ?")
                params.append(last_message)
            else:
                # The first predicate makes the upper message bound usable by the index.
                clauses.append("a.message_id <= ? AND (a.message_id < ? OR a.attachment_id > ?)")
                params.extend((last_message, last_message, last_attachment))
        if query.author:
            clauses.append("m.author_id = ?")
            params.append(query.author.id)
        if query.custom_filetype:
            clauses.append("a.filetype_folded = ?")
            params.append(query.custom_filetype.strip().lstrip(".").casefold())
        if query.exact and query.filename:
            clauses.append("a.filename_folded = ?")
            params.append(query.filename.casefold())
        if query.exact and query.content:
            clauses.append("instr(casefold(m.content), ?) > 0")
            params.append(query.content.casefold())
        params.append(limit)
        async with self._lock, self._db.execute(
            f"""
            SELECT a.attachment_id AS objectId, m.author_id, m.content, a.filename, a.content_type,
                   a.filetype, a.channel_id, a.message_id, a.url, m.jump_url, m.created_at
            FROM indexed_attachments AS a
            JOIN indexed_messages AS m USING (channel_id, message_id)
            WHERE {' AND '.join(clauses)}
            ORDER BY a.message_id DESC, a.attachment_id
            LIMIT ?
            """,
            params,
        ) as rows:
            return [SearchResult(**row) async for row in rows]

    def disk_usage(self) -> tuple[int, int]:
        """Report the sizes of the main database and its write-ahead log, in bytes."""
        wal_path = self.path.with_name(self.path.name + "-wal")
        return self._file_size(self.path), self._file_size(wal_path)

    @staticmethod
    def _file_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0
