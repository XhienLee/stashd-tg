# stashd-tg

Private Telegram bot for a self-hosted [Stashd](https://github.com/XhienLee/video-downloader-server).
Send a link, pick a format, get the file. Long polling: no public URL, no open ports.

## Setup
1. `@BotFather` -> `/newbot` -> copy the token. `@userinfobot` -> your numeric id.
2. Set `STASHD_PASSWORD` in Stashd's `.env` and restart Stashd.
3. `cp .env.example .env` and fill in `BOT_TOKEN`, `ALLOWED_USERS`, `STASHD_PASSWORD`.
4. Run:
   ```bash
   pip install -r requirements.txt
   python bot.py
   ```
   or with Docker, add `docker-compose.snippet.yml` to Stashd's compose file and run `docker compose up -d`.

## Commands
Send any link, or `/queue` (active downloads), `/status` (workers, engine, disk), `/help`.

## Behaviour and limits
- Only ids in `ALLOWED_USERS` are served; everyone else is ignored. The bot refuses to start with an empty list.
- Files up to `UPLOAD_LIMIT_MB` (50) are uploaded to the chat. Bigger files get a link built from `STASHD_PUBLIC_URL`
  (needs Stashd reachable from your phone, e.g. via Tailscale; Stashd will ask for its password).
- Every file passes through Telegram's servers when uploaded.
- Use only for content you own or have permission to save.

## Tests
```bash
pip install pytest && python -m pytest -q
```
Tests use a mocked Stashd (httpx.MockTransport); no network and no real Telegram token.
