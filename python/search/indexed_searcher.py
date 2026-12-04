"""Read covered channels locally and use Discord history for the rest."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from time import monotonic
from typing import TYPE_CHECKING, Callable

from ..exceptions import QueryException
from ..models.query import Query
from .discord_searcher import DiscordSearcher
from .search_models import SearchResults

if TYPE_CHECKING:
    from ..persistence.attachment_store import AttachmentStore

logger = logging.getLogger(__name__)


class IndexedDiscordSearcher(DiscordSearcher):
    BATCH_SIZE = 128
    MAX_CONCURRENT_SEARCHES = 2
    MAX_WAITING_SEARCHES = 8

    def __init__(self, store: AttachmentStore, coverage_token: Callable[[int, Query], int | None]):
        super().__init__()
        self.store = store
        self.coverage_token = coverage_token
        self._slots = asyncio.Semaphore(self.MAX_CONCURRENT_SEARCHES)
        self._search_count = 0

    async def search(self, channels, query: Query) -> SearchResults:
        if self._search_count >= self.MAX_CONCURRENT_SEARCHES + self.MAX_WAITING_SEARCHES:
            raise QueryException("Search is busy. Try again in a moment.")

        self._search_count += 1
        queued_at = monotonic()
        try:
            async with self._slots:
                started_at = monotonic()
                try:
                    return await super().search(channels, query)
                finally:
                    logger.info("Search finished in %.3fs (queued %.3fs)",
                                monotonic() - started_at, started_at - queued_at)
        finally:
            self._search_count -= 1

    async def _search_channel(self, channel, query, cursor, limit):
        token = self.coverage_token(channel.id, query)
        if token is not None:
            try:
                result = await self._search_index(channel.id, query, cursor, limit, token)
            except sqlite3.Error:
                logger.warning("Attachment index read failed for channel %d", channel.id, exc_info=True)
            else:
                if result is not None:
                    return result

        # An interrupted local scan may have missed rows. Restart the channel's
        # part of this page from its original cursor, discarding staged matches.
        return await super()._search_channel(channel, query, cursor, limit)

    async def _search_index(self, channel_id, query, cursor, limit, token):
        matches = []
        examined = 0
        uses_python_filters = query.filetype or (not query.exact and (query.filename or query.content))
        batch_size = self.BATCH_SIZE if uses_python_filters else min(self.BATCH_SIZE, limit)
        try:
            while self.coverage_token(channel_id, query) == token:
                batch = await self.store.fetch_candidates(channel_id, query, cursor, limit=batch_size)
                if self.coverage_token(channel_id, query) != token:
                    return None
                for candidate in batch:
                    cursor = (candidate.message_id, candidate.objectId)
                    examined += 1
                    if candidate.match_query(query, self.thresh):
                        matches.append(candidate)
                        if len(matches) == limit:
                            return matches, cursor
                if len(batch) < batch_size:
                    return matches, None
        finally:
            logger.debug("Attachment index examined %d candidates in channel %d", examined, channel_id)
