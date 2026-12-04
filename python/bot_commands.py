"""Select the channels available to a Discord search."""

import discord

from .messages import INSUFFICIENT_BOT_PERMISSIONS, NO_FILES_FOUND, SEARCH_MORE_RESULTS
from .models.query import Query
from .search.attachment_urls import refresh_page_links
from .search.discord_searcher import DiscordSearcher
from .search.search_models import SearchResults


async def fsearch(
    interaction: discord.Interaction,
    search_client: DiscordSearcher,
    query: Query,
    *,
    source_guild_id: int | None = None,
    require_manage_messages: bool = False,
    require_fresh_urls: bool = False,
) -> SearchResults:
    guild = interaction.guild
    if source_guild_id is not None and (guild is None or guild.id != source_guild_id):
        guild = interaction.client.get_guild(source_guild_id)
        if guild is None:
            return SearchResults(message="The original server is unavailable. Run /search again there.")

    if guild is None:
        channels = [interaction.channel]
    else:
        member = interaction.user
        if interaction.guild != guild:
            member = guild.get_member(interaction.user.id)
            if member is None:
                try:
                    member = await guild.fetch_member(interaction.user.id)
                except (discord.Forbidden, discord.NotFound):
                    return SearchResults(message="You no longer have access to the original server.")
        if query.channel:
            candidates = [query.channel]
        else:
            candidates = guild.text_channels + [
                thread for forum in guild.forums for thread in forum.threads
            ]
        channels = []
        for channel in candidates:
            user_permissions = channel.permissions_for(member)
            bot_permissions = channel.permissions_for(guild.me)
            if (user_permissions.view_channel and user_permissions.read_message_history
                    and bot_permissions.view_channel and bot_permissions.read_message_history
                    and (not require_manage_messages or user_permissions.manage_messages)):
                channels.append(channel)
        if query.channel and not channels:
            return SearchResults(message=INSUFFICIENT_BOT_PERMISSIONS.format(query.channel.name))

    results = await search_client.search(channels, query)
    if require_fresh_urls and results.files:
        results.files = await refresh_page_links(results.files, channels)
    if results.channel_cursors:
        results.message = SEARCH_MORE_RESULTS
    elif not results.files:
        results.message = NO_FILES_FOUND
    return results
