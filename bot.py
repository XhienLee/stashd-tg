"""Stashd Telegram bot (long polling): sends links to Stashd and returns the finished file.

It only makes outbound connections, so it works from localhost with no open ports.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from telegram import (Chat, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAudio, InputMediaPhoto, InputMediaVideo,
                      MenuButtonCommands, Message, PhotoSize, Update)
from telegram.error import BadRequest, TelegramError, TimedOut
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from config import Config
from tg_client import TERMINAL, Stashd, StashdError, qualities

log = logging.getLogger("stashd-tg")

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
DEFAULT_VIDEO = ["1080p", "720p", "480p"]
DEFAULT_AUDIO = ["mp3", "m4a"]
PENDING_TTL = 3600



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


def kind_header(job: dict) -> str:
    return "🎵 AUDIO" if job.get("kind") == "audio" else "🎬 VIDEO"


def job_error(job: dict) -> str:
    """Stashd reports a failure as job['error'] = {code, title, message, retryable}."""
    err = job.get("error") or {}
    return ". ".join(x for x in (err.get("title"), err.get("message")) if x) or err.get("code") or ""


def fmt_job(job: dict) -> str:
    title = job.get("title") or job.get("url", "")
    state = job.get("state", "?")
    if state == "done":
        return f"{kind_header(job)}\n{title}"
    if state == "downloading":
        speed = job.get("speed_bps")
        extra = f" · {fmt_size(speed)}/s" if speed else ""
        eta = job.get("eta_s")
        extra += f" · ETA {fmt_duration(eta)}" if eta else ""
        return f"⬇️ {title}\n{job.get('percent') or 0:.0f}%{extra}"
    icons = {"queued": "🕒 Queued", "extracting": "🔎 Extracting", "processing": "⚙️ Processing",
             "cancelled": "🚫 Cancelled", "expired": "⌛ Expired", "failed": "❌ Failed"}
    line = icons.get(state, state)
    if state == "failed":
        detail = job_error(job)
        line += f": {detail}" if detail else ""
    return f"{line}\n{title}"


BEST_WORDS = {"best", "highest", "default", "max", "high"}
KNOWN_HEIGHTS = {144, 240, 360, 480, 720, 1080, 1440, 2160, 4320}


def normalize_quality(token: str) -> str | None:
    low = token.strip().lower()
    if low in BEST_WORDS:
        return "highest"
    if low in ("mp3", "m4a"):
        return low
    m = re.fullmatch(r"(\d{3,4})(p?)", low)
    if m and (m.group(2) or int(m.group(1)) in KNOWN_HEIGHTS):
        return f"{m.group(1)}p"
    return None


def _height(q: str) -> int:
    m = re.match(r"\d+", q)
    return int(m.group()) if m else 0


def pick_quality(probe: dict, kind: str, wanted: str) -> str:
    """Resolve `wanted` ('highest' or a quality) against what Stashd offers for this link."""
    quals = qualities(probe, kind)
    if wanted == "highest":
        if kind == "video":
            return max(quals, key=_height) if quals else "1080p"
        return quals[0] if quals else "mp3"
    if not quals or wanted in quals:
        return wanted
    if kind == "video":
        below = sorted((q for q in quals if 0 < _height(q) <= _height(wanted)), key=_height, reverse=True)
        return below[0] if below else quals[0]
    return quals[0]


def parse_quick_args(args: list[str]) -> tuple[str | None, str | None]:
    """'<url> [mp4] [--quality 720p|highest]' (a bare '720p' or 'm4a' also works) -> (url, quality or None)."""
    url = extract_url(" ".join(args))
    quality = None
    it = iter(a if not a[:1] in "–—" else re.sub(r"^[–—]+(?=\w)", "--", a) for a in args if a)
    for tok in it:
        low = tok.lower()
        if "://" in tok or low == "mp4":
            continue
        if low in ("--quality", "-q"):
            nxt = next(it, None)
            if nxt is None or nxt.startswith(("-", "–", "—")) or "://" in nxt:
                quality = "highest"
            else:
                quality = normalize_quality(nxt) or quality
        elif low.startswith("--quality="):
            quality = normalize_quality(low.split("=", 1)[1]) or quality
        else:
            quality = normalize_quality(low) or quality
    return url, quality


def choice_keyboard(token: str, probe: dict) -> InlineKeyboardMarkup:
    rows = []
    for kind, fallback in (("video", DEFAULT_VIDEO), ("audio", DEFAULT_AUDIO)):
        quals = qualities(probe, kind) or fallback
        row = []
        if kind == "video":
            rows.append([InlineKeyboardButton("⭐ Highest", callback_data=f"q:{token}:video:highest")])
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



def _cfg(ctx: ContextTypes.DEFAULT_TYPE) -> Config:
    return ctx.application.bot_data["cfg"]


def _stashd(ctx: ContextTypes.DEFAULT_TYPE) -> Stashd:
    return ctx.application.bot_data["stashd"]


def _allowed(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    cfg = _cfg(ctx)
    ok = bool(user and (cfg.open_access or user.id in cfg.allowed_users))
    if not ok:
        log.warning("ignored update from unauthorised user %s", user.id if user else None)
        return False
    chat = getattr(update, "effective_chat", None)
    if chat is not None and getattr(chat, "type", "private") != "private":
        return False  # in a group the file and the queue would be shown to everyone in it
    return True


def _may_touch(ctx: ContextTypes.DEFAULT_TYPE, uid: Any, jid: str) -> bool:
    """With an allowlist the listed users share one queue. With ALLOWED_USERS=* a download belongs to whoever
    started it, so strangers cannot cancel or retry each other's jobs (admins can)."""
    cfg = _cfg(ctx)
    if not cfg.open_access or uid in cfg.admin_users:
        return True
    return uid in ctx.application.bot_data.get("owners", {}).get(jid, ())


def _remember_owner(ctx: ContextTypes.DEFAULT_TYPE, uid: Any, jid: str) -> None:
    owners: dict = ctx.application.bot_data.setdefault("owners", {})
    if len(owners) > 2000:  # bounded: forget the oldest
        for k in list(owners)[:500]:
            del owners[k]
    owners.setdefault(jid, set()).add(uid)


def _who(message: Any) -> Any:
    """A private chat id is the user's id, so outcomes can be tied to the user without passing it around."""
    return getattr(message, "chat_id", "?")


def _put_pending(ctx: ContextTypes.DEFAULT_TYPE, **data: Any) -> str:
    pending: dict = ctx.application.bot_data.setdefault("pending", {})
    now = time.time()
    for k in [k for k, v in pending.items() if now - v["ts"] > PENDING_TTL]:
        del pending[k]
    token = secrets.token_hex(4)
    pending[token] = {**data, "ts": now}
    return token



async def log_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Log who did what for every incoming update, including people the allowlist rejects."""
    user = update.effective_user
    if not user:
        return
    who = f"{user.id} {user.full_name}" + (f" @{user.username}" if user.username else "")
    if update.callback_query:
        kind, what = "button", update.callback_query.data or ""
    elif update.message and update.message.text:
        text = update.message.text
        kind, what = ("command" if text.startswith("/") else "text"), text[:200]
    else:
        return
    cfg = _cfg(ctx)
    allowed = "yes" if cfg.open_access or user.id in cfg.allowed_users else "NO"
    log.info("user %s | %s: %s | allowed=%s", who, kind, what, allowed)


def upload_timeouts(cfg: Config) -> dict:
    """python-telegram-bot's default 5 s is far too short for uploading a video."""
    t = cfg.upload_timeout
    return {"read_timeout": t, "write_timeout": t, "connect_timeout": 30}


def intro_text(cfg: Config) -> str:
    lead = ("📥 <b>Paste a link</b> and I download it at the highest quality." if cfg.auto_download
            else "📥 <b>Paste a link</b> and I show its info, then you choose the format.")
    return (
        "<b>🎬 Stashd</b>\n<i>Your private video downloader</i>\n\n" + lead + "\n\n"
        "<b>Commands</b> (these download at once, no questions)\n"
        "/video <code>&lt;link&gt; [mp4] [--quality 720p|highest]</code>\nvideo, highest quality if you give none\n"
        "/audio <code>&lt;link&gt; [mp3|m4a]</code> – audio only\n"
        "/formats <code>&lt;link&gt;</code> – show info and choose the format\n"
        "/queue – active downloads\n"
        "/status – server status\n"
        "/help – show this message\n\n"
        "<i>The Menu button next to the message box lists these too.</i>")


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx):
        return
    buttons = InlineKeyboardMarkup([[InlineKeyboardButton("📋 Queue", callback_data="m:queue"),
                                     InlineKeyboardButton("📊 Status", callback_data="m:status")]])
    await update.message.reply_text(intro_text(_cfg(ctx)), parse_mode="HTML", reply_markup=buttons)


async def _cooldown_ok(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    cfg = _cfg(ctx)
    last: dict = ctx.application.bot_data.setdefault("last", {})
    uid, now = update.effective_user.id, time.monotonic()
    if now - last.get(uid, -1e9) < cfg.cooldown_seconds:
        await update.message.reply_text("Slow down a little 🙂")
        return False
    last[uid] = now
    return True


async def _show_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    wait = await update.message.reply_text("🔎 Checking link…")
    try:
        probe = await _stashd(ctx).probe(url)
    except StashdError as e:
        log.warning("user %s | link check failed: %s | %s", update.effective_user.id, e, url)
        await wait.edit_text(f"❌ {e}")
        return
    token = _put_pending(ctx, url=probe.get("canonical_url") or url, title=probe.get("title") or url,
                         user=update.effective_user.id, probe=probe)
    title = (probe.get("title") or url)[:300]
    text = (f"{title}\n"
            f"{probe.get('uploader') or probe.get('site') or ''} · {fmt_duration(probe.get('duration'))}\n\n"
            "Choose a format:")
    keyboard = choice_keyboard(token, probe)
    thumb = probe.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith("https://"):
        try:
            await update.message.reply_photo(photo=thumb, caption=text, reply_markup=keyboard)
        except TelegramError as e:
            log.info("thumbnail not sent (%s); using a text menu", e)
        else:
            try:
                await wait.delete()
            except TelegramError:
                pass
            return
    await wait.edit_text(text, reply_markup=keyboard)


async def _download_now(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str, kind: str,
                        wanted: str | None) -> None:
    cfg = _cfg(ctx)
    wait = await update.message.reply_text("🔎 Checking link…")
    try:
        probe = await _stashd(ctx).probe(url)
    except StashdError as e:
        log.warning("user %s | link check failed: %s | %s", update.effective_user.id, e, url)
        await wait.edit_text(f"❌ {e}")
        return
    default = cfg.default_video_quality if kind == "video" else cfg.default_audio_quality
    quality = pick_quality(probe, kind, wanted or default)
    await _start_job(ctx, wait, probe.get("canonical_url") or url, kind, quality)


async def on_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx) or not update.message:
        return
    url = extract_url(update.message.text or "")
    if not url:
        await update.message.reply_text("Send me a link (http/https).")
        return
    if not await _cooldown_ok(update, ctx):
        return
    if _cfg(ctx).auto_download:
        await _download_now(update, ctx, url, "video", None)
    else:
        await _show_menu(update, ctx, url)


async def cmd_formats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx) or not update.message:
        return
    url, _ = parse_quick_args(list(ctx.args or []))
    if not url:
        await update.message.reply_text("Usage: /formats <link>")
        return
    if await _cooldown_ok(update, ctx):
        await _show_menu(update, ctx, url)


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
    quality = pick_quality(item["probe"], kind, quality)
    if await _start_job(ctx, q.message, item["url"], kind, quality):
        ctx.application.bot_data["pending"].pop(token, None)


async def _start_job(ctx: ContextTypes.DEFAULT_TYPE, message: Any, url: str, kind: str, quality: str) -> bool:
    uid, cap = _who(message), _cfg(ctx).max_active_per_user
    if cap and uid not in _cfg(ctx).admin_users:
        mine = await _queue_jobs(ctx, uid, limit=cap + 1, own_only=True)
        if not isinstance(mine, str) and len(mine) >= cap:
            await _edit(message, f"⏳ You already have {cap} downloads in progress. Wait for one to finish.")
            return False
    try:
        job = await _stashd(ctx).create_job(url, kind, quality)
    except StashdError as e:
        log.warning("user %s | job rejected: %s | %s %s | %s", _who(message), e, kind, quality, url)
        await _edit(message, f"❌ {e}")
        return False
    _remember_owner(ctx, uid, job["id"])
    log.info("user %s | job queued %s: %s %s | %s", _who(message), job["id"][:8], kind, quality, url)
    await _edit(message, fmt_job(job), job_keyboard(job["id"], job["state"]))
    start_watch(ctx.application, message, job)
    return True


async def cmd_quick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update, ctx) or not update.message:
        return
    kind = "audio" if update.message.text.lstrip("/").lower().startswith("audio") else "video"
    url, wanted = parse_quick_args(list(ctx.args or []))
    if not url:
        hint = "[mp4] [--quality 720p|highest]" if kind == "video" else "[mp3|m4a]"
        await update.message.reply_text(f"Usage: /{kind} <link> {hint}")
        return
    if await _cooldown_ok(update, ctx):
        await _download_now(update, ctx, url, kind, wanted)


async def on_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _allowed(update, ctx):
        await q.answer()
        return
    jid = q.data.split(":", 1)[1]
    if not _may_touch(ctx, update.effective_user.id, jid):
        await q.answer("That download isn't yours.", show_alert=True)
        return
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
    if not _may_touch(ctx, update.effective_user.id, jid):
        await q.answer("That download isn't yours.", show_alert=True)
        return
    try:
        job = await _stashd(ctx).retry(jid)
    except StashdError as e:
        await q.answer(str(e), show_alert=True)
        return
    await q.answer("Retrying")
    await _edit(q.message, fmt_job(job), job_keyboard(job["id"], job["state"]))
    start_watch(ctx.application, q.message, job)


async def _queue_jobs(ctx: ContextTypes.DEFAULT_TYPE, uid: Any = None, limit: int = 10, own_only: bool = False) -> list[dict] | str:
    """Unfinished jobs. With uid given, only those that user may see (with ALLOWED_USERS=* that means their own,
    admins see all); own_only counts strictly the jobs this user started. uid=None means everyone's."""
    try:
        jobs = [j for j in await _stashd(ctx).jobs() if j.get("state") not in TERMINAL]
    except StashdError as e:
        return f"❌ {e}"
    if uid is not None:
        owners = ctx.application.bot_data.get("owners", {})
        jobs = [j for j in jobs if (uid in owners.get(j["id"], ()) if own_only else _may_touch(ctx, uid, j["id"]))]
    return jobs[:limit]


async def _queue_text(ctx: ContextTypes.DEFAULT_TYPE, uid: Any = None) -> str:
    jobs = await _queue_jobs(ctx, uid)
    if isinstance(jobs, str):
        return jobs
    return "\n\n".join(fmt_job(j) for j in jobs) or "Nothing is downloading."


async def _reply_queue(message: Any, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The queue with each video's thumbnail; jobs without one are listed as text."""
    jobs = await _queue_jobs(ctx, _who(message))
    if isinstance(jobs, str) or not jobs:
        await message.reply_text(jobs or "Nothing is downloading.")
        return
    st = _stashd(ctx)
    photos, plain = [], []
    for j in jobs:
        img = await st.thumb(j["id"]) if j.get("thumb") else None
        (photos if img else plain).append((j, img))
    try:
        if len(photos) == 1:
            await message.reply_photo(photo=photos[0][1], caption=fmt_job(photos[0][0])[:1000])
        elif photos:
            await message.reply_media_group([InputMediaPhoto(img, caption=fmt_job(j)[:1000]) for j, img in photos])
    except TelegramError as e:
        log.info("queue thumbnails not sent (%s); using text", e)
        plain = photos + plain
    if plain:
        await message.reply_text("\n\n".join(fmt_job(j) for j, _ in plain))


async def _status_text(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    try:
        s = await _stashd(ctx).system()
    except StashdError as e:
        return f"❌ {e}"
    w, eng, sto = s.get("workers") or {}, s.get("engine") or {}, s.get("storage") or {}
    return (f"Stashd is up\nWorkers busy: {w.get('busy', '?')}/{w.get('total', '?')}\n"
            f"Engine: {eng.get('name', '?')} {eng.get('version', '')}\n"
            f"Storage: {fmt_size(sto.get('used_bytes'))} used of {fmt_size(sto.get('total_bytes'))}")


async def cmd_queue(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update, ctx):
        await _reply_queue(update.message, ctx)


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update, ctx):
        await update.message.reply_text(await _status_text(ctx))


async def on_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not _allowed(update, ctx):
        return
    if q.data == "m:queue":
        await _reply_queue(q.message, ctx)
    else:
        await q.message.reply_text(await _status_text(ctx))


# ---- watched downloads survive a restart: which Telegram message shows which job, saved to a small JSON file ----

def _state_path(app: Application) -> Path | None:
    f = app.bot_data["cfg"].state_file
    return Path(f) if f else None


def _load_state(app: Application) -> dict:
    p = _state_path(app)
    if not p:
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(app: Application) -> None:
    p = _state_path(app)
    if not p:
        return
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(json.dumps(app.bot_data.get("watched", {})), encoding="utf-8")
        os.replace(tmp, p)  # atomic: a crash mid-write cannot leave a half-written file
    except OSError as e:
        log.warning("could not save state: %s", e)


def _rebuild_message(app: Application, entry: dict) -> Message:
    """A Message object that can edit, reply to and delete the same Telegram message after a restart."""
    msg = Message(message_id=entry["message_id"], date=datetime.now(timezone.utc), chat=Chat(id=entry["chat_id"], type="private"),
                  photo=(PhotoSize("restored", "restored", 1, 1),) if entry.get("photo") else None)
    msg.set_bot(app.bot)
    return msg


def start_watch(app: Application, message: Any, job: dict) -> None:
    jid = job["id"]
    chat_id, mid = getattr(message, "chat_id", None), getattr(message, "message_id", None)
    if isinstance(chat_id, int) and isinstance(mid, int):
        app.bot_data.setdefault("watched", {})[jid] = {
            "chat_id": chat_id, "message_id": mid, "photo": bool(getattr(message, "photo", None)),
            "owners": sorted(app.bot_data.get("owners", {}).get(jid, ()))}
        _save_state(app)
    task = asyncio.create_task(watch_job(app, message, job))
    tasks: set = app.bot_data.setdefault("tasks", set())
    tasks.add(task)

    def finished(t: asyncio.Task) -> None:
        tasks.discard(t)
        if not t.cancelled() and app.bot_data.get("watched", {}).pop(jid, None) is not None:  # shutdown cancels: keep it for the next start
            _save_state(app)

    task.add_done_callback(finished)


async def resume_watches(app: Application) -> None:
    """On start, pick up every download that was still being watched when the bot stopped."""
    if "stashd" not in getattr(app, "bot_data", {}):
        return
    st: Stashd = app.bot_data["stashd"]
    for jid, entry in _load_state(app).items():
        try:
            job = await st.job(jid)
        except StashdError as e:
            if e.code != "unauthorized" and "Cannot reach" not in e.title:  # gone from Stashd: nothing to deliver
                log.info("job %s is no longer in Stashd; not resuming it", jid[:8])
                continue
            job = {"id": jid, "state": "queued"}  # Stashd unreachable right now: the watcher keeps trying
        try:
            if entry.get("owners"):
                app.bot_data.setdefault("owners", {}).setdefault(jid, set()).update(entry["owners"])
            start_watch(app, _rebuild_message(app, entry), job)
            log.info("resumed watching job %s for chat %s", jid[:8], entry["chat_id"])
        except (KeyError, TypeError, ValueError):
            log.warning("ignored a bad saved entry for job %s", jid[:8])


async def _edit(message: Any, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """A photo message (thumbnail card) keeps its text in the caption."""
    if getattr(message, "photo", None):
        await message.edit_caption(caption=text[:1000], reply_markup=markup)
    else:
        await message.edit_text(text, reply_markup=markup)


async def _safe_edit(message: Any, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await _edit(message, text, markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit failed: %s", e)
    except TelegramError as e:
        log.warning("edit failed: %s", e)


async def watch_job(app: Application, message: Any, job: dict) -> None:
    cfg: Config = app.bot_data["cfg"]
    st: Stashd = app.bot_data["stashd"]
    jid, shown, last_edit = job["id"], fmt_job(job), 0.0
    deadline = time.monotonic() + cfg.max_wait_seconds
    try:
        while job.get("state") not in TERMINAL:
            if time.monotonic() > deadline:
                log.warning("user %s | job %s still running after %ss, no longer watching", _who(message), jid[:8], cfg.max_wait_seconds)
                await _safe_edit(message, "⏱ Still running - check Stashd directly.", None)
                return
            await asyncio.sleep(cfg.poll_seconds)
            try:
                job = await st.job(jid)
            except StashdError as e:
                if e.code == "unauthorized":
                    await _safe_edit(message, f"❌ {e}", None)
                    return
                continue
            text = fmt_job(job)
            if text != shown and time.monotonic() - last_edit >= cfg.edit_seconds:
                await _safe_edit(message, text, job_keyboard(jid, job.get("state", "")))
                shown, last_edit = text, time.monotonic()
        await _safe_edit(message, fmt_job(job), job_keyboard(jid, job["state"]))
        if job["state"] == "done":
            log.info("user %s | job %s done: %s (%s)", _who(message), jid[:8], job.get("filename"), fmt_size(job.get("size_bytes")))
            await deliver(app, message, job)
        else:
            log.warning("user %s | job %s %s %s", _who(message), jid[:8], job["state"], job_error(job))
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("user %s | watcher for job %s crashed", _who(message), jid[:8])
        await _safe_edit(message, "❌ Internal bot error - see the bot log.", None)


async def _keep_action(message: Any, action: str) -> None:
    """Telegram shows 'sending a video…' for 5 s per call, so repeat it while the upload runs."""
    chat = getattr(message, "chat", None)
    while chat is not None:
        try:
            await chat.send_action(action)
        except TelegramError:
            pass
        await asyncio.sleep(4)


async def deliver(app: Application, message: Any, job: dict) -> None:
    title = job.get("title") or job.get("filename") or ""
    header = kind_header(job)
    label = header.split()[1]
    final = f"⚠️ {label} downloaded but not sent\n{title}"
    result = "failed"
    await _safe_edit(message, f"📤 Uploading {label} to Telegram…\n{title}", None)
    action = asyncio.create_task(_keep_action(message, "upload_voice" if job.get("kind") == "audio" else "upload_video"))
    try:
        result = await _deliver(app, message, job)
        final = {"sent": f"{header}\n{title}", "link": f"🔗 {label} ready, link below\n{title}"}.get(result, final)
    finally:
        action.cancel()
    if result == "replaced":
        return
    if result == "sent" and await _try_delete(message):
        return
    await _safe_edit(message, final, None)


async def _try_delete(message: Any) -> bool:
    """The file arrives with its own VIDEO/AUDIO caption, so the status message is removed."""
    try:
        await message.delete()
        return True
    except (TelegramError, AttributeError):
        return False


async def _deliver(app: Application, message: Any, job: dict) -> str:
    cfg: Config = app.bot_data["cfg"]
    st: Stashd = app.bot_data["stashd"]
    limit = cfg.upload_limit_mb * 1024 * 1024
    size = job.get("size_bytes") or 0
    name = job.get("filename") or "download"
    who, jid = _who(message), job["id"][:8]
    if size and size > limit:
        log.info("user %s | job %s too big for Telegram (%s), sent a link", who, jid, fmt_size(size))
        await _send_link(message, cfg, job, size)
        return "link"
    try:
        t0 = time.monotonic()
        path = await st.fetch_file(job["id"])
        fetch_s = time.monotonic() - t0
    except StashdError as e:
        log.warning("user %s | job %s could not fetch file: %s", who, jid, e)
        await message.reply_text(f"❌ Could not fetch the file: {e}")
        return "failed"
    try:
        if path.stat().st_size > limit:
            log.info("user %s | job %s too big for Telegram (%s), sent a link", who, jid, fmt_size(path.stat().st_size))
            await _send_link(message, cfg, job, path.stat().st_size)
            return "link"
        file_size = path.stat().st_size
        t1 = time.monotonic()
        caption = f"{kind_header(job)}\n{job.get('title') or name}"[:1000]
        opts = {**upload_timeouts(cfg), "caption": caption}
        origin = getattr(getattr(message, "reply_to_message", None), "message_id", None)
        if origin:
            opts["reply_to_message_id"] = origin
        replaced = False
        with path.open("rb") as f:
            try:
                if getattr(message, "photo", None):
                    # the thumbnail card turns into the video itself
                    media = (InputMediaAudio(f, caption=caption, title=job.get("title"), filename=name)
                             if job.get("kind") == "audio"
                             else InputMediaVideo(f, caption=caption, supports_streaming=True, filename=name))
                    await message.edit_media(media, reply_markup=None, **upload_timeouts(cfg))
                    replaced = True
                elif job.get("kind") == "audio":
                    await message.reply_audio(f, filename=name, title=job.get("title"), **opts)
                else:
                    await message.reply_video(f, filename=name, supports_streaming=True, **opts)
            except BadRequest:
                f.seek(0)
                await message.reply_document(f, filename=name, **opts)
        up_s = time.monotonic() - t1
        log.info("user %s | job %s uploaded to Telegram: %s (%s) | fetched from Stashd in %.1fs, uploaded in %.1fs (%.1f Mbit/s)",
                 who, jid, name, fmt_size(file_size), fetch_s, up_s, file_size * 8 / 1e6 / max(up_s, 0.001))
        return "replaced" if replaced else "sent"
    except TimedOut:
        log.warning("user %s | job %s upload to Telegram timed out", who, jid)
        await message.reply_text("❌ Uploading to Telegram timed out (slow upload or file too big). "
                                 "Open Stashd to download it" + (f":\n{cfg.public_url}/api/v1/jobs/{job['id']}/file" if cfg.public_url else "."))
    except TelegramError as e:
        log.warning("user %s | job %s Telegram refused the upload: %s", who, jid, e)
        await message.reply_text(f"❌ Telegram refused the upload: {e}")
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)
    return "failed"


async def _send_link(message: Any, cfg: Config, job: dict, size: int) -> None:
    mb = cfg.upload_limit_mb
    if cfg.public_url:
        link = f"{cfg.public_url}/api/v1/jobs/{job['id']}/file"
        await message.reply_text(f"✅ {fmt_size(size)} is over Telegram's {mb} MB limit.\nDownload it here:\n{link}")
    else:
        await message.reply_text(f"✅ {fmt_size(size)} is over Telegram's {mb} MB limit.\n"
                                 "Open Stashd to download it (set STASHD_PUBLIC_URL to get a link here).")



async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("unhandled error", exc_info=ctx.error)


async def post_init(app: Application) -> None:
    me = await app.bot.get_me()
    log.info("Bot is running as @%s - message it on Telegram now", me.username)
    try:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        await app.bot.set_my_short_description("Private downloader for my Stashd server")
        await app.bot.set_my_description(
            "Send a link and I'll download it with Stashd.\n\n"
            "Video: just paste the link\nAudio: /audio <link>\nPick a format: /formats <link>")
    except TelegramError as e:
        log.warning("could not set bot profile/menu: %s", e)
    await resume_watches(app)
    await app.bot.set_my_commands([("video", "Download video: /video <link> [--quality 720p]"),
                                   ("audio", "Download audio: /audio <link> [mp3|m4a]"),
                                   ("formats", "Pick a format: /formats <link>"),
                                   ("queue", "Active downloads"), ("status", "Server status"), ("help", "Help")])


async def post_shutdown(app: Application) -> None:
    for t in list(app.bot_data.get("tasks", ())):
        t.cancel()
    await app.bot_data["stashd"].aclose()


def build_app(cfg: Config, stashd: Stashd | None = None) -> Application:
    app = (ApplicationBuilder().token(cfg.bot_token).concurrent_updates(True)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    app.bot_data["cfg"] = cfg
    app.bot_data["stashd"] = stashd or Stashd(cfg.stashd_url, cfg.stashd_password)
    app.add_handler(TypeHandler(Update, log_update), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler(["video", "audio"], cmd_quick))
    app.add_handler(CommandHandler("formats", cmd_formats))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^q:"))
    app.add_handler(CallbackQueryHandler(on_cancel, pattern=r"^c:"))
    app.add_handler(CallbackQueryHandler(on_retry, pattern=r"^r:"))
    app.add_handler(CallbackQueryHandler(on_menu, pattern=r"^m:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_link))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # the token is in Telegram request URLs
    cfg = Config.from_env()
    if cfg.open_access:
        log.warning("ALLOWED_USERS=* : ANYONE who finds this bot can queue downloads on your Stashd server")
    # python-telegram-bot 21 calls asyncio.get_event_loop(); Python 3.14 no longer creates a loop for it.
    asyncio.set_event_loop(asyncio.new_event_loop())
    build_app(cfg).run_polling(allowed_updates=["message", "callback_query"], drop_pending_updates=False)


if __name__ == "__main__":
    main()
