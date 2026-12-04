"""Search Discord history a page of matching files at a time."""

import discord
from thefuzz import fuzz

from ..models.query import Query
from .search_models import SearchResults, SearchResult


class DiscordSearcher:
    RESULT_LIMIT = 25

    def __init__(self, thresh: int = 85):
        self.thresh = thresh

    async def search(self, channels, query: Query) -> SearchResults:
        files = []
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

        for channel_id, cursor in list(cursors.items()):
            matches, next_cursor = await self._search_channel(
                channels_by_id[channel_id], query, cursor, self.RESULT_LIMIT - len(files),
            )
            files.extend(matches)
            del cursors[channel_id]
            if next_cursor is not None:
                # Let the next page try other channels before resuming this one.
                cursors[channel_id] = next_cursor
            if len(files) == self.RESULT_LIMIT:
                break

        return self._results(files, query, cursors)

    async def _search_channel(self, channel, query, cursor, limit):
        matches = []
        before = query.before
        if cursor is not None:
            message_id, attachment_id = cursor
            before = discord.Object(id=message_id + (attachment_id is not None))

        try:
            async for message in channel.history(limit=None, before=before, after=query.after, oldest_first=False):
                skip_through = cursor[1] if cursor is not None and message.id == cursor[0] else None
                attachments = sorted(message.attachments, key=lambda attachment: attachment.id)
                for index, attachment in enumerate(attachments):
                    if skip_through is not None and attachment.id <= skip_through:
                        continue
                    result = SearchResult.from_discord_attachment(message, attachment)
                    if not result.match_query(query, self.thresh):
                        continue
                    matches.append(result)
                    if len(matches) == limit:
                        last_attachment = attachment.id if index < len(attachments) - 1 else None
                        return matches, (message.id, last_attachment)
        except (discord.Forbidden, discord.NotFound):
            # Permissions or channel existence can change after channel selection.
            pass
        return matches, None

    @staticmethod
    def _results(files, query, cursors) -> SearchResults:
        if query.filename:
            files.sort(key=lambda result: fuzz.ratio(query.filename, result.filename), reverse=True)
        elif query.content:
            files.sort(key=lambda result: fuzz.ratio(query.content, result.content), reverse=True)
        return SearchResults(files=files, channel_cursors=cursors)
