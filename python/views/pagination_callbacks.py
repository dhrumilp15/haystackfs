"""Render persistent search pages and continue scanning when needed."""

import json
import logging

import discord

from ..bot_commands import fsearch
from ..exceptions import QueryException
from ..models.query import Query
from ..search.search_models import SearchResults
from .file_embed import render_search_page

logger = logging.getLogger(__name__)


async def _paginate(interaction: discord.Interaction, row_id: str, step: int) -> None:
    # Acknowledge before waiting on another click or on Discord history.
    await interaction.response.defer()
    store = interaction.client.pagination_store
    async with store.lock_for(row_id):
        row = await store.load(row_id)
        if row is None or row["message_id"] != interaction.message.id:
            await interaction.followup.send("This search has expired. Run /search again.", ephemeral=True)
            return
        if interaction.user.id != row["user_id"]:
            await interaction.followup.send("Only the user who ran the search can paginate it.", ephemeral=True)
            return

        pages = json.loads(row["pages_json"])
        current = row["current_page"] + step
        last = row["last_page"]
        if current < 1 or (last != -1 and current > last):
            return

        query_json = row["query_json"]
        try:
            if str(current) not in pages:
                query = Query.from_json(query_json, bot=interaction.client)
                if json.loads(query_json).get("channel_id") and query.channel is None:
                    await interaction.followup.send("The original channel is unavailable. Run /search again.",
                                                    ephemeral=True)
                    return
                results = await fsearch(
                    interaction, interaction.client.search_client, query, source_guild_id=row["guild_id"],
                )
                query.channel_cursors = results.channel_cursors
                query_json = query.to_json()
                if not results.channel_cursors:
                    last = current
                pages[str(current)] = results.to_dict()

            from .file_view import FileView

            results = SearchResults.from_dict(pages[str(current)])
            view = FileView(results, row_id=row_id, current_page=current, last_page=last)
            embed = interaction.message.embeds[0].copy() if interaction.message.embeds else discord.Embed()
            embed = render_search_page(embed, results, current)
            await interaction.message.edit(embed=embed, view=view)
            await store.update(
                row_id, pages_json=json.dumps(pages), current_page=current, last_page=last, query_json=query_json,
            )
            interaction.client.add_view(view, message_id=interaction.message.id)
        except QueryException as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception:
            logger.exception("Failed to change search page for row %s", row_id)
            await interaction.followup.send("Could not load that page. Try again.", ephemeral=True)


async def handle_next_click(interaction: discord.Interaction, row_id: str) -> None:
    await _paginate(interaction, row_id, 1)


async def handle_back_click(interaction: discord.Interaction, row_id: str) -> None:
    await _paginate(interaction, row_id, -1)
