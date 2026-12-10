# stashd-tg

Private Telegram bot for a self-hosted [Stashd](https://github.com/XhienLee/video-downloader-server).
Send a link, pick a format, get the file. Long polling: no public URL, no open ports.

## Setup
1. `@BotFather` -> `/newbot` -> copy the token. `@userinfobot` -> your numeric id.
2. Set `STASHD_PASSWORD` in Stashd's `.env` and restart Stashd.
3. `cp .env.example .env` (Windows: `copy .env.example .env`) and fill in `BOT_TOKEN`, `ALLOWED_USERS`, `STASHD_PASSWORD`. The bot reads `.env` from its own folder; real environment variables take priority.
4. Run:
   ```bash
   pip install -r requirements.txt
   python bot.py
   ```
   or with Docker, add `docker-compose.snippet.yml` to Stashd's compose file and run `docker compose up -d`.

## Commands
**Send a link and the bot downloads it at once** (video at `DEFAULT_VIDEO_QUALITY`). Set `AUTO_DOWNLOAD=0` to get format buttons instead. Commands always work too:

| Command | What it does |
|---|---|
| `/video <link>` | Downloads video at once at `DEFAULT_VIDEO_QUALITY` (default `1080p`) |
| `/video <link> 720p` | Same, at a quality you name (`1080p`, `720p`, `480p`). If Stashd doesn't offer it, the closest lower one is used |
| `/audio <link>` | Downloads audio at once as `DEFAULT_AUDIO_QUALITY` (default `mp3`) |
| `/audio <link> m4a` | Same, as `m4a` |
| `/formats <link>` | Shows format buttons instead of downloading at once |
| `/queue` | Active downloads |
| `/status` | Workers, engine, disk |

## Behaviour and limits
- Only ids in `ALLOWED_USERS` are served; everyone else is ignored. The bot refuses to start with an empty list.
- `ALLOWED_USERS=*` lets anyone use the bot. Then strangers can queue downloads on your Stashd server (your IP, disk and bandwidth), and `/queue` and `/status` show the shared queue and server state to everyone. A warning is logged at startup.
- Files up to `UPLOAD_LIMIT_MB` (50) are uploaded to the chat. Bigger files get a link built from `STASHD_PUBLIC_URL`
  (needs Stashd reachable from your phone, e.g. via Tailscale; Stashd will ask for its password).
- Every file passes through Telegram's servers when uploaded.
- Use only for content you own or have permission to save.

## Tests
```bash
pip install pytest && python -m pytest -q
```
Tests use a mocked Stashd (httpx.MockTransport); no network and no real Telegram token.
