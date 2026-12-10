<p align="center"><img src="assets/logo.svg" alt="Stashd" width="320"></p>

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
**Send a link:** the bot shows the video's info (title, uploader, length) and format buttons, so you choose what to download. Set `AUTO_DOWNLOAD=1` to download plain links at once instead.

**Commands download at once, without asking:**

| Command | What it does |
|---|---|
| `/video <link>` | Video at the highest quality available (`DEFAULT_VIDEO_QUALITY=highest`) |
| `/video <link> mp4 --quality 720p` | Video at a quality you name (`1080p`, `720p`, `480p`). `mp4` is optional (output is always MP4). If Stashd doesn't offer that quality, the closest lower one is used |
| `/video <link> --quality highest` | Same as leaving the quality out. `best` and `default` also mean highest |
| `/audio <link> [mp3\|m4a]` | Audio only (`mp3` unless you say `m4a`) |
| `/formats <link>` | Info and format buttons (same as sending the link when `AUTO_DOWNLOAD=0`) |
| `/start`, `/help` | Intro with the command list and Queue / Status buttons |
| `/queue` | Active downloads |
| `/status` | Workers, engine, disk |

The bot also switches Telegram's menu button (left of the message box) to the command list.

## Behaviour and limits
- Only ids in `ALLOWED_USERS` are served; everyone else is ignored. The bot refuses to start with an empty list.
- With `ALLOWED_USERS=*` each download belongs to the person who started it: others cannot cancel or retry it and `/queue` shows only their own. `ADMIN_USERS` (numeric ids) may see and manage everything, and `MAX_ACTIVE_PER_USER` (default 3 in this mode) limits how many downloads one person can have running.
- Downloads in progress survive a bot restart: the bot saves which message shows which download in `state.json` (change the place with `STATE_FILE`) and picks them up again on start. Messages sent while it was down are handled when it comes back.
- The bot answers only in private chats, never in groups, so files and queues are not shown to a whole group.
- `ALLOWED_USERS=*` lets anyone use the bot. Then strangers can queue downloads on your Stashd server (your IP, disk and bandwidth), and `/status` shows the server state to everyone (`/queue` shows each person only their own downloads, see below). A warning is logged at startup.
- Files up to `UPLOAD_LIMIT_MB` (50) are uploaded to the chat. Bigger files get a link built from `STASHD_PUBLIC_URL`
  (needs Stashd reachable from your phone, e.g. via Tailscale; Stashd will ask for its password).
- Every file passes through Telegram's servers when uploaded.
- Use only for content you own or have permission to save.

## Tests
```bash
pip install pytest && python -m pytest -q
```
Tests use a mocked Stashd (httpx.MockTransport); no network and no real Telegram token.

## License

[GNU AGPL-3.0](LICENSE), Copyright (c) 2026 XhienLee. You may use and modify it, but if you share a modified version, or run one as a network service for other people, you must offer its source under the same license. Third-party components (yt-dlp, FastAPI, python-telegram-bot and others) keep their own licenses.
