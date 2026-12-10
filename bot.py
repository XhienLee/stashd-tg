"""Stashd Telegram bot (long polling).

Flow: you send a link -> bot asks Stashd to /probe it -> you pick a quality ->
bot creates a Stashd job and edits ONE status message while it runs -> when it
finishes the bot uploads the file (if it fits Telegram's limit) or sends a link.

The bot only makes OUTBOUND connections (to Telegram and to Stashd), so it works
from localhost with no open ports.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import shutil
import time
from typing import Any

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, Update)
from telegram.error import BadRequest, TelegramError
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from config import Config
from stashd_client import TERMINAL, Stashd, StashdError, qualities

log = logging.getLogger("stashd-tg")

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
DEFAULT_VIDEO = ["720p", "1080p"]
DEFAULT_AUDIO = ["mp3"]
PENDING_TTL = 3600


# ----------------------------------------------------------------- pure helpers

def extract_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(".,;:!?)]}") if m else None


def fmt_duration(sec: Any) -> str:
    try:
        s = int(sec)
    except (TypeError, ValueError):
        return "?"
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_size(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "?"


def fmt_job(job: dict) -> str:
    title = job.get("title") or job.get("url", "")
    state = job.get("state", "?")
    if state == "downloading":
        speed = job.get("speed_bps")
        extra = f" · {fmt_size(speed)}/s" if speed else ""
        eta = job.get("eta_s")
        extra += f" · ETA {fmt_duration(eta)}" if eta else ""
        return f"⬇️ {title}\n{job.get('percent') or 0:.0f}%{extra}"
    icons = {"queued": "🕒 Queued", "extracting": "🔎 Reading page", "processing": "⚙️ Processing",
             "done": "✅ Done", "cancelled": "🚫 Cancelled", "expired": "⌛ Expired", "failed": "❌ Failed"}
    line = icons.get(state, state)
    if state == "failed":
        detail = job.get("error_detail") or job.get("error_code") or ""
        line += f": {detail}" if detail else ""
    return f"{line}\n{title}"


def choice_keyboard(token: str, probe: dict) -> InlineKeyboardMarkup:
    rows = []
    for kind, fallback in (("video", DEFAULT_VIDEO), ("audio", DEFAULT_AUDIO)):
        quals = qualities(probe, kind) or fallback
        row = []
        for q in quals[:6]:
            data = f"q:{token}:{kind}:{q}"
            if len(data.encode()) > 64:  # Telegram callback_data limit
                continue
            row.append(InlineKeyboardButton(("🎬 " if kind == "video" else "🎵 ") + q, callback_data=data))
        for i in range(0, len(row), 3):
            rows.append(row[i:i + 3])
    return InlineKeyboardMarkup(rows)


def job_keyboard(jid: str, state: str) -> InlineKeyboardMarkup | None:
    if state in ("queued", "extracting", "downloading", "processing"):
        return InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data=f"c:{jid}")]])
    if state in ("failed", "cancelled", "expired"):
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Retry", callback_data=f"r:{jid}")]])
    return None


# ------------------------------------------------------------------- app state

def _cfg(ctx: ContextTypes.DEFAULT_TYPE) -> Config:
    return ctx.application.bot_data["cfg"]


def _stashd(ctx: ContextTypes.DEFAULT_TYPE) -> Stashd:
    return ctx.application.bot_data["stashd"]


def _allowed(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    ok = bool(user and user.id in _cfg(ctx).allowed_users)
    if not ok:
        log.warning("ignored update from unauthorised user %s", user.id if user else None)
    return ok


def _put_pending(ctx: ContextTypes.DEFAULT_TYPE, **data: Any) -> str:
    pending: dict = ctx.application.bot_data.setdefault("pending", {})
    now = time.time()
    for k in [k for k, v in pending.items() if now - v["ts"] > PENDING_TTL]:
        del pending[k]
    token = secrets.token_hex(4)
    pending[token] = {**data, "ts": now}
    return token


# -------------------------------------------------------------------- handlers

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx):
        return
    await update.message.reply_text(
        "Send me a video link and I'll fetch it with Stashd.\n\n"
        "/queue – active downloads\n/status – server status\n/help – this message")


async def on_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx) or not update.message:
        return
    cfg, st = _cfg(ctx), _stashd(ctx)
    url = extract_url(update.message.text or "")
    if not url:
        await update.message.reply_text("Send me a link (http/https).")
        return
    last: dict = ctx.application.bot_data.setdefault("last", {})
    uid, now = update.effective_user.id, time.monotonic()
    if now - last.get(uid, -1e9) < cfg.cooldown_seconds:
        await update.message.reply_text("Slow down a little 🙂")
        return
    last[uid] = now
    wait = await update.message.reply_text("🔎 Checking link…")
    try:
        probe = await st.probe(url)
    except StashdError as e:
        await wait.edit_text(f"❌ {e}")
        return
    token = _put_pending(ctx, url=probe.get("canonical_url") or url, title=probe.get("title") or url, user=uid)
    text = (f"{probe.get('title') or url}\n"
            f"{probe.get('uploader') or probe.get('site') or ''} · {fmt_duration(probe.get('duration'))}\n\n"
            "Choose a format:")
    await wait.edit_text(text, reply_markup=choice_keyboard(token, probe))


async def on_choice(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _allowed(update, ctx):
        await q.answer()
        return
    _, token, kind, quality = q.data.split(":", 3)
    item = ctx.application.bot_data.get("pending", {}).get(token)
    if not item or item["user"] != update.effective_user.id:
        await q.answer("This menu expired - send the link again.", show_alert=True)
        return
    await q.answer("Queued")
    try:
        job = await _stashd(ctx).create_job(item["url"], kind, quality)
    except StashdError as e:
        await q.edit_message_text(f"❌ {e}")
        return
    ctx.application.bot_data["pending"].pop(token, None)
    await q.edit_message_text(fmt_job(job), reply_markup=job_keyboard(job["id"], job["state"]))
    start_watch(ctx.application, q.message, job)


async def on_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _allowed(update, ctx):
        await q.answer()
        return
    jid = q.data.split(":", 1)[1]
    try:
        ok = await _stashd(ctx).cancel(jid)
    except StashdError as e:
        await q.answer(str(e), show_alert=True)
        return
    await q.answer("Cancelled" if ok else "Too late to cancel")


async def on_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _allowed(update, ctx):
        await q.answer()
        return
    jid = q.data.split(":", 1)[1]
    try:
        job = await _stashd(ctx).retry(jid)
    except StashdError as e:
        await q.answer(str(e), show_alert=True)
        return
    await q.answer("Retrying")
    await q.edit_message_text(fmt_job(job), reply_markup=job_keyboard(job["id"], job["state"]))
    start_watch(ctx.application, q.message, job)


async def cmd_queue(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx):
        return
    try:
        jobs = [j for j in await _stashd(ctx).jobs() if j.get("state") not in TERMINAL]
    except StashdError as e:
        await update.message.reply_text(f"❌ {e}")
        return
    if not jobs:
        await update.message.reply_text("Nothing is downloading.")
        return
    await update.message.reply_text("\n\n".join(fmt_job(j) for j in jobs[:10]))


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx):
        return
    try:
        s = await _stashd(ctx).system()
    except StashdError as e:
        await update.message.reply_text(f"❌ {e}")
        return
    w, eng, sto = s.get("workers") or {}, s.get("engine") or {}, s.get("storage") or {}
    await update.message.reply_text(
        f"Stashd is up\nWorkers busy: {w.get('busy', '?')}/{w.get('total', '?')}\n"
        f"Engine: {eng.get('name', '?')} {eng.get('version', '')}\n"
        f"Storage: {fmt_size(sto.get('used'))} used of {fmt_size(sto.get('total'))}")


# ------------------------------------------------------- progress + delivery

def start_watch(app: Application, message: Any, job: dict) -> None:
    """Run the watcher as its own task so other updates keep flowing."""
    task = asyncio.create_task(watch_job(app, message, job))
    tasks: set = app.bot_data.setdefault("tasks", set())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _safe_edit(message: Any, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await message.edit_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit failed: %s", e)
    except TelegramError as e:  # rate limits, network blips: next tick retries
        log.warning("edit failed: %s", e)


async def watch_job(app: Application, message: Any, job: dict) -> None:
    cfg: Config = app.bot_data["cfg"]
    st: Stashd = app.bot_data["stashd"]
    jid, shown, last_edit = job["id"], fmt_job(job), 0.0
    deadline = time.monotonic() + cfg.max_wait_seconds
    try:
        while job.get("state") not in TERMINAL:
            if time.monotonic() > deadline:
                await _safe_edit(message, "⏱ Still running - check Stashd directly.", None)
                return
            await asyncio.sleep(cfg.poll_seconds)
            try:
                job = await st.job(jid)
            except StashdError as e:
                if e.code == "unauthorized":
                    await _safe_edit(message, f"❌ {e}", None)
                    return
                continue  # transient: try again next tick
            text = fmt_job(job)
            if text != shown and time.monotonic() - last_edit >= cfg.edit_seconds:
                await _safe_edit(message, text, job_keyboard(jid, job.get("state", "")))
                shown, last_edit = text, time.monotonic()
        await _safe_edit(message, fmt_job(job), job_keyboard(jid, job["state"]))
        if job["state"] == "done":
            await deliver(app, message, job)
    except asyncio.CancelledError:
        raise
    except Exception:  # never let a watcher die silently
        log.exception("watcher for %s crashed", jid)
        await _safe_edit(message, "❌ Internal bot error - see the bot log.", None)


async def deliver(app: Application, message: Any, job: dict) -> None:
    cfg: Config = app.bot_data["cfg"]
    st: Stashd = app.bot_data["stashd"]
    limit = cfg.upload_limit_mb * 1024 * 1024
    size = job.get("size_bytes") or 0
    name = job.get("filename") or "download"
    if size and size > limit:
        await _send_link(message, cfg, job, size)
        return
    try:
        path = await st.fetch_file(job["id"])
    except StashdError as e:
        await message.reply_text(f"❌ Could not fetch the file: {e}")
        return
    try:
        if path.stat().st_size > limit:
            await _send_link(message, cfg, job, path.stat().st_size)
            return
        with path.open("rb") as f:
            try:
                if job.get("kind") == "audio":
                    await message.reply_audio(f, filename=name, title=job.get("title"))
                else:
                    await message.reply_document(f, filename=name)
            except BadRequest:
                f.seek(0)
                await message.reply_document(f, filename=name)
    except TelegramError as e:
        await message.reply_text(f"❌ Telegram refused the upload: {e}")
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


async def _send_link(message: Any, cfg: Config, job: dict, size: int) -> None:
    mb = cfg.upload_limit_mb
    if cfg.public_url:
        link = f"{cfg.public_url}/api/v1/jobs/{job['id']}/file"
        await message.reply_text(f"✅ {fmt_size(size)} is over Telegram's {mb} MB limit.\nDownload it here:\n{link}")
    else:
        await message.reply_text(f"✅ {fmt_size(size)} is over Telegram's {mb} MB limit.\n"
                                 "Open Stashd to download it (set STASHD_PUBLIC_URL to get a link here).")


# ------------------------------------------------------------------- wiring

async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("unhandled error", exc_info=ctx.error)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([("queue", "Active downloads"), ("status", "Server status"), ("help", "Help")])


async def post_shutdown(app: Application) -> None:
    for t in list(app.bot_data.get("tasks", ())):
        t.cancel()
    await app.bot_data["stashd"].aclose()


def build_app(cfg: Config, stashd: Stashd | None = None) -> Application:
    app = (ApplicationBuilder().token(cfg.bot_token).concurrent_updates(True)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    app.bot_data["cfg"] = cfg
    app.bot_data["stashd"] = stashd or Stashd(cfg.stashd_url, cfg.stashd_password)
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^q:"))
    app.add_handler(CallbackQueryHandler(on_cancel, pattern=r"^c:"))
    app.add_handler(CallbackQueryHandler(on_retry, pattern=r"^r:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_link))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # the token is in Telegram request URLs
    cfg = Config.from_env()
    build_app(cfg).run_polling(allowed_updates=["message", "callback_query"], drop_pending_updates=True)


if __name__ == "__main__":
    main()
