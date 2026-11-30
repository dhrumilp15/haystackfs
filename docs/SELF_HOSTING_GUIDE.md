# Self-host Haystackfs

Haystackfs runs as a single Python 3.11 service. It searches Discord message history directly and stores pagination state in SQLite.

## Create and install your Discord bot

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications). In its **Bot** settings, get the bot token and enable **Message Content Intent**. The intent lets the bot read message text and attachments. Keep the token private.
2. Configure **Guild Install** with the `bot` and `applications.commands` scopes. Grant **View Channels**, **Read Message History**, **Send Messages**, **Embed Links**, and **Attach Files**. Grant **Manage Messages** only where you want the bot to support `/delete`. Users running `/delete` also need that permission in channels where messages will be deleted.
3. Use the install link to add the application to your server. If you use channel overrides, make sure the bot can both read the channels it searches and respond in the channel where you test it.

## Run from source

From the repository root, create a virtual environment and configuration file.

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.template .env
```

Set `DISCORD_TOKEN` in `.env`, then start the bot.

```sh
python -m python.bot
```

Startup logs show command registration and the Discord connection. Try `/help`, then upload a small file in a readable channel and run `/search` with its filename. If startup fails, check stdout and the Message Content Intent setting. If the process connects but the commands are missing, check the install scopes and the server’s application command permissions. The bot owner can run `fs!sync` to retry global registration.

## Run with Docker

Save your token as `DISCORD_TOKEN` in `.env`. Create a named volume to preserve search pages across container restarts.

```sh
docker volume create haystackfs-data
docker run -d --name haystackfs --restart unless-stopped \
  --env-file .env --mount source=haystackfs-data,target=/data \
  ghcr.io/dhrumilp15/haystackfs:latest
docker logs -f haystackfs
```

To build from the checkout, run `docker build -t haystackfs:local .` and use `haystackfs:local` as the image in the command above. The image runs as UID and GID 10001. If using a bind mount instead of a named volume, make that directory writable by this UID. Keep one running instance per bot token.

The GitHub workflow publishes Linux amd64 and arm64 images. Builds from `main` update `latest`, and pushed `v*` tags publish matching image tags. On first publication, the package owner needs to make the GHCR package public to enable anonymous pulls.

## Configuration

| Variable | Default or behavior |
| --- | --- |
| `DISCORD_TOKEN` | Required for the default production mode. |
| `DB_NAME` | Defaults to `production`. Set to `testing` to use `TEST_DISCORD_TOKEN`. In testing mode, `GUILD_ID` scopes startup registration to a single server when set. |
| `HAYSTACK_DB_PATH` | Source runs use `~/.local/share/haystackfs/pagination.sqlite3` or reuse an existing `/var/lib/haystackfs/pagination.sqlite3`. Docker uses `/data/pagination.sqlite3`. |
| `HAYSTACK_SYNC_COMMANDS` | Defaults to `1`. Set to `0` to leave the existing command registrations in place. |
| `HAYSTACK_SEARCH_MESSAGE_LIMIT` | Defaults to 1,000 messages per page across the search. |
| `HAYSTACK_SEARCH_TIMEOUT_SECONDS` | Defaults to 20 seconds per page. Use **Next** to continue a partial search. |

Discord metrics channels are optional. Existing installs can keep their `SEARCH_METRICS_CHANNEL_ID`, `EXPORT_METRICS_CHANNEL_ID`, `DELETE_METRICS_CHANNEL_ID`, and `SERVER_COUNT_CHANNEL_ID` settings. Use the `TEST_`-prefixed settings in testing mode. `ERROR_CHANNEL_ID` optionally receives a short error notification. The traceback goes to stdout.
