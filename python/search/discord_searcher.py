"""Search Discord history a bounded page at a time."""

import asyncio
import math

import discord
from thefuzz import fuzz

from ..models.query import Query
from .search_models import SearchResults, SearchResult


class DiscordSearcher:
    RESULT_LIMIT = 25

    def __init__(self, thresh: int = 85, *, message_budget: int = 1000, timeout_seconds: float = 20):
        if message_budget < 1:
            raise ValueError("HAYSTACK_SEARCH_MESSAGE_LIMIT must be positive.")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("HAYSTACK_SEARCH_TIMEOUT_SECONDS must be positive and finite.")
        self.thresh = thresh
        self.message_budget = message_budget
        self.timeout_seconds = timeout_seconds

    async def search(self, channels, query: Query) -> SearchResults:
        files = []
        remaining = self.message_budget
        channels_by_id = {channel.id: channel for channel in channels}
        if query.channel_cursors is not None:
            cursors = {
                channel_id: cursor for channel_id, cursor in query.channel_cursors.items()
                if channel_id in channels_by_id
            }
        elif query.channel_date_map:
            # Older pages saved the timestamp of the next unprocessed message.
            cursors = {
                channel_id: (discord.utils.time_snowflake(date, high=True) + 1, None)
                for channel_id, date in query.channel_date_map.items()
                if channel_id in channels_by_id
            }
        else:
            cursors = dict.fromkeys(channels_by_id)

        try:
            async with asyncio.timeout(self.timeout_seconds):
                for channel_id, cursor in list(cursors.items()):
                    channel = channels_by_id[channel_id]
                    before = query.before
                    if cursor is not None:
                        message_id, attachment_id = cursor
                        before = discord.Object(id=message_id + (attachment_id is not None))

                    try:
                        async for message in channel.history(
                            limit=remaining, before=before, after=query.after, oldest_first=False,
                        ):
                            remaining -= 1
                            skip_through = cursor[1] if cursor is not None and message.id == cursor[0] else None
                            attachments = sorted(message.attachments, key=lambda attachment: attachment.id)
                            for index, attachment in enumerate(attachments):
                                if skip_through is not None and attachment.id <= skip_through:
                                    continue
                                result = SearchResult.from_discord_attachment(message, attachment)
                                if not result.match_query(query, self.thresh):
                                    continue
                                files.append(result)
                                if len(files) == self.RESULT_LIMIT:
                                    last_attachment = attachment.id if index < len(attachments) - 1 else None
                                    cursors[channel_id] = (message.id, last_attachment)
                                    return self._results(files, query, cursors, resume_after=channel_id)
                            cursors[channel_id] = (message.id, None)
                            if remaining == 0:
                                return self._results(files, query, cursors, resume_after=channel_id)
                    except (discord.Forbidden, discord.NotFound):
                        # Permissions or channel existence can change after channel selection.
                        pass
                    del cursors[channel_id]
        except TimeoutError:
            return self._results(files, query, cursors, resume_after=channel_id)

        return self._results(files, query, cursors)

    @staticmethod
    def _results(files, query, cursors, *, resume_after=None) -> SearchResults:
        if resume_after in cursors:
            # Let the next page try the other channels before resuming this one.
            cursors[resume_after] = cursors.pop(resume_after)
        if query.filename:
            files.sort(key=lambda result: fuzz.ratio(query.filename, result.filename), reverse=True)
        elif query.content:
            files.sort(key=lambda result: fuzz.ratio(query.content, result.content), reverse=True)
        return SearchResults(files=files, channel_cursors=cursors)
