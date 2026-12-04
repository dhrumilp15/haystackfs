"""Discord commands for finding and acting on attachments."""

import hashlib
import io
import json
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from python.bot_commands import fsearch
from python.cogs.utils import give_signature
from python.export_template import generate_script
from python.messages import EXPORT_COMMAND_DESCRIPTION, SEARCHING_MESSAGE
from python.models.query import Query
from python.search.indexed_searcher import IndexedDiscordSearcher
from python.search.search_models import SearchResult
from python.utils import CONTENT_TYPE_CHOICES, search_opts
from python.views.file_embed import FileEmbed
from python.views.file_view import FileView

logger = logging.getLogger(__name__)


class Haystackfs(commands.Cog):
    def __init__(self, bot, search_client):
        self.bot = bot
        self.search_client = search_client

    @commands.Cog.listener()
    async def on_ready(self):
        logger.info("Connected to Discord as %s in %d servers", self.bot.user, len(self.bot.guilds))

    @app_commands.command(name="search", description="Search for your files!")
    @app_commands.describe(**search_opts)
    @app_commands.choices(filetype=CONTENT_TYPE_CHOICES)
    @give_signature
    async def slash_search(self, interaction: discord.Interaction, query: Query):
        if query.dm:
            progress = await interaction.user.send(SEARCHING_MESSAGE)
        else:
            response = await interaction.original_response()
            # Use the channel message endpoint so edits survive interaction token expiry.
            progress = response.channel.get_partial_message(response.id)
        interaction.extras["search_progress"] = progress

        if interaction.guild is not None and (indexer := getattr(self.bot, "indexer", None)) is not None:
            await indexer.request_full_history(interaction.guild.id)
        results = await fsearch(interaction, self.search_client, query)
        if not results.files:
            await progress.edit(content=results.message)
            return

        query.channel_cursors = results.channel_cursors
        last_page = -1 if results.channel_cursors else 1
        store = self.bot.pagination_store
        row_id = await store.create(
            user_id=interaction.user.id,
            channel_id=interaction.channel_id,
            guild_id=interaction.guild_id,
            query_json=query.to_json(),
            pages_json=json.dumps({"1": results.to_dict()}),
            last_page=last_page,
        )

        view = FileView(results, row_id=row_id, current_page=1, last_page=last_page)
        embed = FileEmbed(results, name=self.bot.user.name, avatar_url=self.bot.user.display_avatar.url)
        try:
            await progress.edit(content=None, embed=embed, view=view)
            await store.attach_message(row_id, progress.id)
        except Exception:
            await store.delete(row_id)
            raise
        self.bot.add_view(view, message_id=progress.id)

    @app_commands.command(name="export", description=EXPORT_COMMAND_DESCRIPTION)
    @app_commands.describe(**search_opts)
    @app_commands.choices(filetype=CONTENT_TYPE_CHOICES)
    @give_signature
    async def slash_export(self, interaction: discord.Interaction, query: Query):
        await interaction.edit_original_response(content=SEARCHING_MESSAGE)
        results = await fsearch(interaction, self.search_client, query, require_fresh_urls=True)
        if not results.files:
            await interaction.edit_original_response(content=results.message)
            return

        def sanitize(name, default):
            return re.sub(r"[^A-Za-z0-9'_ -]", "", name).rstrip() or default

        channels = {}
        for file in results.files:
            channel_id = str(file.channel_id)
            if channel_id not in channels:
                channel = self.bot.get_channel(file.channel_id)
                channels[channel_id] = sanitize(getattr(channel, "name", None) or "", channel_id)
        guild_name = sanitize(interaction.guild.name, "export") if interaction.guild else "export"
        suffix = hashlib.sha256(str(sorted(file.url for file in results.files)).encode()).hexdigest()[:5]
        filename = f"export_{guild_name}_{suffix}.py"
        content = f"Found {len(results.files)} matching attachments. Run this script to download them."
        if results.channel_cursors:
            content += f" {results.message}"

        script = generate_script(guild_name, results.files, channels)
        attachment = discord.File(io.BytesIO(script.encode()), filename=filename)
        try:
            if query.dm:
                await interaction.user.send(content, file=attachment)
                await interaction.edit_original_response(content="Sent the export to your DMs.")
            else:
                await interaction.edit_original_response(content=content, attachments=[attachment])
        finally:
            attachment.close()

    @app_commands.command(name="delete", description="Delete matching file messages from one search page")
    @app_commands.guild_only()
    @app_commands.describe(**search_opts)
    @app_commands.choices(filetype=CONTENT_TYPE_CHOICES)
    @give_signature
    async def slash_delete(self, interaction: discord.Interaction, query: Query):
        await interaction.edit_original_response(content=SEARCHING_MESSAGE)
        results = await fsearch(interaction, self.search_client, query, require_manage_messages=True)
        if not results.files:
            await interaction.edit_original_response(content=results.message)
            return

        deleted = 0
        for channel_id, message_id in dict.fromkeys((file.channel_id, file.message_id) for file in results.files):
            channel = interaction.guild.get_channel_or_thread(channel_id)
            if channel is None or not channel.permissions_for(interaction.user).manage_messages:
                continue
            try:
                if isinstance(self.search_client, IndexedDiscordSearcher):
                    # Recheck mutable message content before a destructive action.
                    message = await channel.fetch_message(message_id)
                    if not any(
                        SearchResult.from_discord_attachment(message, attachment).match_query(
                            query, self.search_client.thresh,
                        )
                        for attachment in message.attachments
                    ):
                        continue
                else:
                    message = channel.get_partial_message(message_id)
                await message.delete()
                deleted += 1
            except (discord.Forbidden, discord.NotFound):
                continue

        content = f"Deleted {deleted} matching messages."
        if results.channel_cursors:
            content += f" {results.message}"
        await interaction.edit_original_response(content=content)


def setup(bot, search_client):
    return Haystackfs(bot, search_client)
