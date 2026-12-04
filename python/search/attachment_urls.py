"""Use stable attachment URLs in embeds and fresh signed URLs in exports."""

from time import time
from urllib.parse import parse_qs, urlsplit, urlunsplit

import discord

from .search_models import SearchResult

ATTACHMENT_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
REFRESH_MARGIN_SECONDS = 60


def _attachment_url(url: str):
    parts = urlsplit(url)
    if parts.hostname in ATTACHMENT_HOSTS and parts.path.startswith("/attachments/"):
        return parts
    return None


def attachment_embed_url(url: str) -> str:
    # Discord refreshes the unsigned CDN URL when it renders an embed image.
    parts = _attachment_url(url)
    return urlunsplit(parts._replace(query="")) if parts else url


def _expires_by(url: str, deadline: float) -> bool:
    parts = _attachment_url(url)
    if parts:
        expiry = parse_qs(parts.query, keep_blank_values=True).get("ex")
        if expiry:
            try:
                return int(expiry[0], 16) <= deadline
            except ValueError:
                return True
    return False


async def refresh_page_links(files, channels) -> list[SearchResult]:
    """Return exportable results in page order, fetching each stale message once."""
    channels_by_id = {channel.id: channel for channel in channels}
    files = [file for file in (files or ()) if file.channel_id in channels_by_id]
    deadline = time() + REFRESH_MARGIN_SECONDS
    expired_messages = dict.fromkeys(
        (file.channel_id, file.message_id) for file in files if _expires_by(file.url, deadline)
    )
    for channel_id, message_id in expired_messages:
        try:
            message = await channels_by_id[channel_id].fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden):
            expired_messages[channel_id, message_id] = {}
        else:
            expired_messages[channel_id, message_id] = {
                attachment.id: SearchResult.from_discord_attachment(message, attachment)
                for attachment in message.attachments
            }

    refreshed = []
    now = time()
    for file in files:
        replacements = expired_messages.get((file.channel_id, file.message_id))
        result = file if replacements is None else replacements.get(file.objectId)
        if result is not None and not _expires_by(result.url, now):
            refreshed.append(result)
    return refreshed
