import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402
from config import Config  # noqa: E402
from tg_client import Stashd, StashdError, qualities  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def cfg(**kw):
    base = dict(bot_token="t", allowed_users=frozenset({1}), poll_seconds=0.01, edit_seconds=0.0,
                cooldown_seconds=0.0, upload_limit_mb=1, public_url="https://s.example")
    base.update(kw)
    return Config(**base)


# ---------------------------------------------------------------- pure helpers

def test_extract_url():
    assert bot.extract_url("look https://youtu.be/abc?t=1, nice") == "https://youtu.be/abc?t=1"
    assert bot.extract_url("(https://x.com/a/b)") == "https://x.com/a/b"
    assert bot.extract_url("no link here") is None


def test_formatters():
    assert bot.fmt_duration(3725) == "1:02:05" and bot.fmt_duration(65) == "1:05" and bot.fmt_duration(None) == "?"
    assert bot.fmt_size(1536) == "1.5 KB"
    assert "42%" in bot.fmt_job({"state": "downloading", "percent": 42, "title": "T"})
    assert "Login required. Sign in first" in bot.fmt_job(
        {"state": "failed", "title": "T", "error": {"code": "login", "title": "Login required", "message": "Sign in first"}})


def test_qualities_accepts_strings_and_objects():
    probe = {"video_qualities": ["1080p", {"quality": "720p"}, {"height": 480}, "1080p", {"x": 1}],
             "audio_qualities": []}
    assert qualities(probe, "video") == ["1080p", "720p", "480p"]
    assert qualities(probe, "audio") == []


def test_keyboard_callback_data_within_telegram_limit():
    probe = {"video_qualities": ["1080p", "x" * 80], "audio_qualities": ["mp3"]}
    kb = bot.choice_keyboard("deadbeef", probe)
    datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert datas and all(len(d.encode()) <= 64 for d in datas)
    assert "q:deadbeef:audio:mp3" in datas


def test_config_refuses_open_bot(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.delenv("ALLOWED_USERS", raising=False)
    with pytest.raises(SystemExit):
        Config.from_env(dotenv=None)
    monkeypatch.setenv("ALLOWED_USERS", "1, 2")
    assert Config.from_env(dotenv=None).allowed_users == frozenset({1, 2})


# --------------------------------------------------------------------- client

def client(handler):
    return Stashd("http://stashd:8000", "pw", transport=httpx.MockTransport(handler))


def test_client_sends_basic_auth_and_maps_errors():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("authorization")
        if req.url.path.endswith("/probe"):
            return httpx.Response(422, json={"error": {"code": "bad_url", "title": "Bad link",
                                                       "message": "not allowed", "retryable": False}})
        return httpx.Response(200, json={"id": "j1", "state": "queued"})

    async def go():
        c = client(handler)
        with pytest.raises(StashdError) as ei:
            await c.probe("http://x")
        assert str(ei.value) == "Bad link. not allowed" and ei.value.code == "bad_url"
        assert (await c.job("j1"))["id"] == "j1"
        await c.aclose()

    run(go())
    assert seen["auth"].startswith("Basic ")


def test_client_401_and_connection_error():
    async def go():
        c = client(lambda r: httpx.Response(401))
        with pytest.raises(StashdError) as ei:
            await c.jobs()
        assert ei.value.code == "unauthorized"

        def boom(req):
            raise httpx.ConnectError("refused")
        c2 = client(boom)
        with pytest.raises(StashdError) as ei2:
            await c2.system()
        assert "Cannot reach Stashd" in str(ei2.value)

    run(go())


# ------------------------------------------------------------ watcher/delivery

class FakeMessage:
    def __init__(self):
        self.edits, self.replies, self.docs, self.audios = [], [], [], []

    async def edit_text(self, text, reply_markup=None):
        self.edits.append(text)

    async def reply_text(self, text, **kw):
        self.replies.append(text)

    async def reply_document(self, f, filename=None, **kw):
        self.kw = kw
        self.docs.append((filename, f.read()))

    async def reply_video(self, f, filename=None, **kw):
        self.kw = kw
        self.docs.append((filename, f.read()))

    async def reply_audio(self, f, filename=None, **kw):
        self.kw = kw
        self.audios.append((filename, f.read()))

    async def delete(self):
        self.deleted = True


def make_app(handler, **cfgkw):
    return SimpleNamespace(bot_data={"cfg": cfg(**cfgkw), "stashd": client(handler)})


def job_handler(states, payload=b"x" * 100, size=None):
    seq = iter(states)

    def handler(req):
        if req.url.path.endswith("/file"):
            return httpx.Response(200, content=payload)
        st = next(seq, states[-1])
        j = {"id": "j1", "state": st, "title": "T", "percent": 50, "filename": "t.mp4", "kind": "video",
             "size_bytes": size if size is not None else len(payload)}
        return httpx.Response(200, json=j)
    return handler


def test_watch_job_uploads_small_file_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    app = make_app(job_handler(["downloading", "done"]))
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert msg.docs == [("t.mp4", b"x" * 100)]
    assert any(e.startswith("🎬 VIDEO") for e in msg.edits)
    assert not list(tmp_path.glob("stashd-tg-*")), "temp download must be removed"


def test_watch_job_big_file_sends_link_not_upload():
    app = make_app(job_handler(["done"], size=5 * 1024 * 1024))
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert not msg.docs
    assert "https://s.example/api/v1/jobs/j1/file" in msg.replies[0]


def test_watch_job_failure_reported_without_delivery():
    app = make_app(job_handler(["failed"]))
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert not msg.docs and any("Failed" in e for e in msg.edits)


def test_audio_job_sent_as_audio():
    h = job_handler(["done"])

    def handler(req):
        r = h(req)
        if req.url.path.endswith("/file"):
            return r
        j = r.json()
        j["kind"] = "audio"
        return httpx.Response(200, json=j)

    app = make_app(handler)
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert msg.audios and not msg.docs


# ------------------------------------------------------------------ allowlist

def test_unauthorised_user_is_ignored():
    async def go():
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg(), "stashd": None}))
        sent = []

        async def reply(text, **kw):
            sent.append(text)
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=999),
                              message=SimpleNamespace(text="https://youtu.be/x", reply_text=reply))
        await bot.on_link(upd, ctx)
        await bot.cmd_start(upd, ctx)
        return sent

    assert run(go()) == []


# ------------------------------------------------------------- quick commands

def test_pick_quality():
    probe = {"video_qualities": ["720p", "480p"], "audio_qualities": ["m4a"]}
    assert bot.pick_quality(probe, "video", "720p") == "720p"
    assert bot.pick_quality(probe, "video", "1080p") == "720p"   # closest below
    assert bot.pick_quality(probe, "video", "360p") == "720p"    # nothing below: first offered
    assert bot.pick_quality(probe, "audio", "mp3") == "m4a"
    assert bot.pick_quality({}, "video", "1080p") == "1080p"     # no info: trust the request


def test_parse_quick_args():
    assert bot.parse_quick_args(["720p", "https://youtu.be/x"]) == ("https://youtu.be/x", "720p")
    assert bot.parse_quick_args(["https://youtu.be/x", "M4A"]) == ("https://youtu.be/x", "m4a")
    assert bot.parse_quick_args(["https://youtu.be/x"]) == ("https://youtu.be/x", None)
    assert bot.parse_quick_args(["hello"]) == (None, None)


def _quick(text, args, created, user=1, probe=None):
    async def go():
        def handler(req):
            if req.url.path.endswith("/probe"):
                return httpx.Response(200, json=probe or {"canonical_url": "https://c/x", "video_qualities": ["1080p", "720p"],
                                                          "audio_qualities": ["mp3", "m4a"]})
            body = __import__("json").loads(req.content)
            created.append(body)
            return httpx.Response(201, json={"id": "j9", "state": "queued", "title": "T"})

        app = SimpleNamespace(bot_data={"cfg": cfg(default_video_quality="1080p"), "stashd": client(handler)})
        ctx = SimpleNamespace(application=app, args=args)
        msg = FakeMessage()
        sent = SimpleNamespace(edit_text=msg.edit_text)

        async def reply(t, **kw):
            msg.replies.append(t)
            return sent
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=user),
                              message=SimpleNamespace(text=text, reply_text=reply))
        started = []
        orig = bot.start_watch
        bot.start_watch = lambda a, m, j: started.append(j["id"])
        try:
            await bot.cmd_quick(upd, ctx)
        finally:
            bot.start_watch = orig
        return msg, started
    return run(go())


def test_video_shortcut_uses_default_and_skips_buttons():
    created = []
    msg, started = _quick("/video", ["https://youtu.be/x"], created)
    assert created == [{"url": "https://c/x", "kind": "video", "quality": "1080p"}]
    assert started == ["j9"]


def test_video_shortcut_with_quality_and_audio_shortcut():
    created = []
    _quick("/video@MyBot", ["720p", "https://youtu.be/x"], created)
    _quick("/audio", ["https://youtu.be/x"], created)
    _quick("/audio", ["https://youtu.be/x", "m4a"], created)
    assert [(c["kind"], c["quality"]) for c in created] == [("video", "720p"), ("audio", "mp3"), ("audio", "m4a")]


def test_shortcut_without_link_shows_usage_and_unauthorised_ignored():
    created = []
    msg, started = _quick("/audio", [], created)
    assert msg.replies[0].startswith("Usage: /audio") and not created
    msg2, _ = _quick("/video", ["https://youtu.be/x"], created, user=999)
    assert msg2.replies == [] and not created


# ------------------------------------------------- plain links and /formats

def _send(fn, text, args=None, created=None, user=1, **cfgkw):
    created = created if created is not None else []

    async def go():
        def handler(req):
            if req.url.path.endswith("/probe"):
                return httpx.Response(200, json={"canonical_url": "https://c/x", "title": "T", "duration": 65,
                                                 "video_qualities": ["1080p", "720p"], "audio_qualities": ["mp3"]})
            created.append(__import__("json").loads(req.content))
            return httpx.Response(201, json={"id": "j9", "state": "queued", "title": "T"})

        app = SimpleNamespace(bot_data={"cfg": cfg(**cfgkw), "stashd": client(handler)})
        ctx = SimpleNamespace(application=app, args=args or [])
        out = SimpleNamespace(edits=[], markups=[], replies=[])

        async def edit(t, reply_markup=None):
            out.edits.append(t)
            out.markups.append(reply_markup)
        sent = SimpleNamespace(edit_text=edit)

        async def reply(t, **kw):
            out.replies.append(t)
            return sent
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=user),
                              message=SimpleNamespace(text=text, reply_text=reply))
        started = []
        orig = bot.start_watch
        bot.start_watch = lambda a, m, j: started.append(j["id"])
        try:
            await fn(upd, ctx)
        finally:
            bot.start_watch = orig
        out.started = started
        return out
    return run(go()), created


def test_plain_link_downloads_immediately_as_video():
    out, created = _send(bot.on_link, "get this https://youtu.be/x please", auto_download=True)
    assert created == [{"url": "https://c/x", "kind": "video", "quality": "1080p"}]
    assert out.started == ["j9"]


def test_plain_link_shows_menu_when_auto_download_off():
    out, created = _send(bot.on_link, "https://youtu.be/x", auto_download=False)
    assert not created and out.started == []
    assert out.edits[-1].endswith("Choose a format:") and out.markups[-1] is not None


def test_formats_command_always_shows_menu_and_commands_still_work():
    out, created = _send(bot.cmd_formats, "/formats", ["https://youtu.be/x"])
    assert not created and out.markups[-1] is not None
    out2, created2 = _send(bot.cmd_quick, "/audio", ["https://youtu.be/x"])
    assert created2 == [{"url": "https://c/x", "kind": "audio", "quality": "mp3"}]
    out3, _ = _send(bot.cmd_formats, "/formats", [])
    assert out3.replies == ["Usage: /formats <link>"]


def test_message_without_link_gets_hint():
    out, created = _send(bot.on_link, "hello")
    assert out.replies == ["Send me a link (http/https)."] and not created


def test_dotenv_fills_unset_values_only(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('\ufeff# comment\nBOT_TOKEN="abc:def"\nALLOWED_USERS=5, 6\nSTASHD_PASSWORD=\nUPLOAD_LIMIT_MB=7\n', encoding="utf-8")
    for k in ("BOT_TOKEN", "ALLOWED_USERS", "STASHD_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("UPLOAD_LIMIT_MB", "9")
    c = Config.from_env(dotenv=f)
    assert (c.bot_token, c.allowed_users, c.stashd_password) == ("abc:def", frozenset({5, 6}), "")
    assert c.upload_limit_mb == 9


def test_star_allows_everyone_and_bad_values_fail_cleanly(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("ALLOWED_USERS", "*")
    c = Config.from_env(dotenv=None)
    assert c.open_access and not c.allowed_users

    async def go(config, uid):
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": config}))
        return bot._allowed(SimpleNamespace(effective_user=SimpleNamespace(id=uid)), ctx)

    assert run(go(c, 424242)) is True
    assert run(go(cfg(), 424242)) is False
    monkeypatch.setenv("ALLOWED_USERS", "12, abc")
    with pytest.raises(SystemExit) as ei:
        Config.from_env(dotenv=None)
    assert "numeric" in str(ei.value)


def test_main_sets_an_event_loop_before_polling(monkeypatch):
    import threading

    seen = {}

    class FakeApp:
        def run_polling(self, **kw):
            try:
                seen["loop"] = asyncio.get_event_loop()
            except RuntimeError as e:
                seen["error"] = str(e)

    monkeypatch.setattr(bot.Config, "from_env", classmethod(lambda cls, dotenv=None: cfg()))
    monkeypatch.setattr(bot, "build_app", lambda c: FakeApp())
    t = threading.Thread(target=bot.main)
    t.start()
    t.join()
    assert "error" not in seen and "loop" in seen


def test_every_update_is_logged_with_user_and_command(caplog):
    caplog.set_level("INFO", logger="stashd-tg")

    def update(text=None, data=None, uid=7, username="sam"):
        user = SimpleNamespace(id=uid, full_name="Sam Lee", username=username)
        return SimpleNamespace(effective_user=user,
                               callback_query=SimpleNamespace(data=data) if data else None,
                               message=SimpleNamespace(text=text) if text else None)

    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg()}))
    run(bot.log_update(update("/start"), ctx))
    run(bot.log_update(update("https://youtu.be/x", uid=1, username=None), ctx))
    run(bot.log_update(update(data="c:abc"), ctx))
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0] == "user 7 Sam Lee @sam | command: /start | allowed=NO"
    assert lines[1] == "user 1 Sam Lee | text: https://youtu.be/x | allowed=yes"
    assert lines[2] == "user 7 Sam Lee @sam | button: c:abc | allowed=NO"


def test_start_command_is_routed_to_the_start_handler():
    import datetime
    from telegram import Bot, Chat, Message, MessageEntity, Update, User
    from telegram.ext import CommandHandler

    b = Bot("123:fake")
    b._bot_user = User(99, "StashdBot", True, username="stashd_bot")
    msg = Message(1, datetime.datetime.now(), Chat(1, "private"), from_user=User(1, "x", False), text="/start",
                  entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, 6)])
    msg.set_bot(b)
    assert CommandHandler(["start", "help"], bot.cmd_start).check_update(Update(1, message=msg))


def test_upload_uses_long_timeouts_and_timeout_falls_back_to_a_link():
    from telegram.error import TimedOut
    app = make_app(job_handler(["done"]), upload_timeout=321)
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert msg.kw["write_timeout"] == 321 and msg.kw["read_timeout"] == 321

    class Slow(FakeMessage):
        async def reply_video(self, f, filename=None, **kw):
            raise TimedOut("Timed out")

    slow = Slow()
    run(bot.watch_job(make_app(job_handler(["done"])), slow, {"id": "j1", "state": "queued", "title": "T"}))
    assert "timed out" in slow.replies[0].lower() and "https://s.example/api/v1/jobs/j1/file" in slow.replies[0]


def test_start_shows_intro_with_commands_and_menu_buttons():
    async def go(uid):
        out = {}

        async def reply(text, **kw):
            out["text"], out["kw"] = text, kw
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg()}))
        await bot.cmd_start(SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                                            message=SimpleNamespace(reply_text=reply)), ctx)
        return out

    out = run(go(1))
    for cmd in ("/video", "/audio", "/formats", "/queue", "/status", "/help"):
        assert cmd in out["text"]
    assert out["kw"]["parse_mode"] == "HTML" and "&lt;link&gt;" in out["text"]
    buttons = [b.callback_data for row in out["kw"]["reply_markup"].inline_keyboard for b in row]
    assert buttons == ["m:queue", "m:status"]
    assert run(go(999)) == {}


def test_menu_buttons_reply_with_queue_and_status():
    def handler(req):
        if req.url.path.endswith("/jobs"):
            return httpx.Response(200, json=[{"id": "a", "state": "downloading", "title": "Vid", "percent": 10}])
        return httpx.Response(200, json={"workers": {"busy": 1, "total": 3}, "engine": {"name": "yt-dlp", "version": "1"},
                                         "storage": {"used_bytes": 1024, "total_bytes": 2048}})

    async def go(data):
        replies = []

        async def reply(t, **kw):
            replies.append(t)

        async def answer(*a, **k):
            pass
        q = SimpleNamespace(data=data, answer=answer, message=SimpleNamespace(reply_text=reply))
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg(), "stashd": client(handler)}))
        await bot.on_menu(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)), ctx)
        return replies

    assert "Vid" in run(go("m:queue"))[0]
    status = run(go("m:status"))[0]
    assert "Workers busy: 1/3" in status and "1.0 KB used of 2.0 KB" in status


def test_post_init_switches_menu_button_to_command_list():
    from telegram import MenuButtonCommands

    calls = []

    class FakeBot:
        async def get_me(self):
            return SimpleNamespace(username="b")

        def __getattr__(self, name):
            async def rec(*a, **k):
                calls.append((name, k))
            return rec

    run(bot.post_init(SimpleNamespace(bot=FakeBot())))
    menu = [k for n, k in calls if n == "set_chat_menu_button"]
    assert menu and isinstance(menu[0]["menu_button"], MenuButtonCommands)
    assert any(n == "set_my_commands" for n, _ in calls)


def test_plain_link_shows_info_and_menu_by_default():
    out, created = _send(bot.on_link, "https://youtu.be/x")
    assert not created and out.started == []
    assert out.edits[-1].endswith("Choose a format:")
    datas = [b.callback_data for row in out.markups[-1].inline_keyboard for b in row]
    assert "q:%s:video:highest" % datas[0].split(":")[1] in datas


def test_parse_quality_flags():
    u = "https://youtu.be/x"
    p = bot.parse_quick_args
    assert p([u]) == (u, None)
    assert p([u, "mp4"]) == (u, None)
    assert p([u, "mp4", "--quality", "720p"]) == (u, "720p")
    assert p([u, "--quality", "720"]) == (u, "720p")
    assert p([u, "--quality=480p"]) == (u, "480p")
    assert p(["-q", "highest", u]) == (u, "highest")
    assert p([u, "--quality"]) == (u, "highest")
    assert p([u, "-q", "BEST"]) == (u, "highest")
    assert p([u, "m4a"]) == (u, "m4a")
    assert p([u, "2024"]) == (u, None)


def test_default_is_the_highest_quality_offered():
    probe = {"video_qualities": ["480p", "1080p", "720p"], "audio_qualities": ["mp3", "m4a"]}
    assert bot.pick_quality(probe, "video", "highest") == "1080p"
    assert bot.pick_quality({}, "video", "highest") == "1080p"
    assert bot.pick_quality(probe, "audio", "highest") == "mp3"
    out, created = _send(bot.cmd_quick, "/video", ["https://youtu.be/x", "mp4"])
    assert created == [{"url": "https://c/x", "kind": "video", "quality": "1080p"}]
    out, created = _send(bot.cmd_quick, "/video", ["https://youtu.be/x", "--quality", "720p"])
    assert created[0]["quality"] == "720p"


def test_highest_button_resolves_to_the_best_quality():
    async def go():
        created = []

        def handler(req):
            created.append(__import__("json").loads(req.content))
            return httpx.Response(201, json={"id": "j9", "state": "queued", "title": "T"})

        pending = {"tok": {"url": "https://c/x", "user": 1, "ts": 1e18,
                           "probe": {"video_qualities": ["720p", "1080p"]}}}
        app = SimpleNamespace(bot_data={"cfg": cfg(), "stashd": client(handler), "pending": pending})
        edits = []

        async def edit(t, reply_markup=None):
            edits.append(t)

        async def answer(*a, **k):
            pass
        q = SimpleNamespace(data="q:tok:video:highest", answer=answer,
                            message=SimpleNamespace(edit_text=edit))
        orig, bot.start_watch = bot.start_watch, lambda *a: None
        try:
            await bot.on_choice(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)),
                                SimpleNamespace(application=app))
        finally:
            bot.start_watch = orig
        return created
    assert run(go()) == [{"url": "https://c/x", "kind": "video", "quality": "1080p"}]


def test_outcomes_are_logged_with_the_user(caplog):
    caplog.set_level("INFO", logger="stashd-tg")
    app = make_app(job_handler(["downloading", "done"]))
    msg = FakeMessage()
    msg.chat_id = 42
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    lines = [r.getMessage() for r in caplog.records]
    assert any(l.startswith("user 42 | job j1 done: t.mp4") for l in lines)
    assert any(l.startswith("user 42 | job j1 uploaded to Telegram: t.mp4") for l in lines)


def test_failures_are_logged_as_warnings(caplog):
    caplog.set_level("INFO", logger="stashd-tg")
    app = make_app(job_handler(["failed"]))
    msg = FakeMessage()
    msg.chat_id = 42
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert any(r.levelname == "WARNING" and "job j1 failed" in r.getMessage() and r.getMessage().startswith("user 42")
               for r in caplog.records)

    caplog.clear()

    def handler(req):
        return httpx.Response(422, json={"error": {"code": "bad_url", "title": "Bad link", "message": "nope"}})
    app2 = SimpleNamespace(bot_data={"cfg": cfg(), "stashd": client(handler)})
    ctx = SimpleNamespace(application=app2)
    out = FakeMessage()
    out.chat_id = 42
    run(bot._start_job(ctx, out, "https://x/y", "video", "720p"))
    assert any(r.levelname == "WARNING" and r.getMessage().startswith("user 42 | job rejected: Bad link. nope | video 720p")
               for r in caplog.records)


def _menu(probe, photo_error=None):
    async def go():
        def handler(req):
            return httpx.Response(200, json=probe)

        calls = []

        async def edit(t, reply_markup=None):
            calls.append(("edit_text", t))

        async def delete():
            calls.append(("delete",))
        wait = SimpleNamespace(edit_text=edit, delete=delete)

        async def reply(t, **kw):
            return wait

        async def reply_photo(photo=None, caption=None, reply_markup=None):
            if photo_error:
                raise photo_error
            calls.append(("photo", photo, caption, reply_markup is not None))
        app = SimpleNamespace(bot_data={"cfg": cfg(), "stashd": client(handler)})
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                              message=SimpleNamespace(reply_text=reply, reply_photo=reply_photo))
        await bot._show_menu(upd, SimpleNamespace(application=app), "https://youtu.be/x")
        return calls
    return run(go())


def test_menu_is_a_photo_card_when_the_link_has_a_thumbnail():
    calls = _menu({"title": "T", "thumbnail": "https://i.ytimg.com/a.jpg", "video_qualities": ["720p"]})
    assert calls[0][:2] == ("photo", "https://i.ytimg.com/a.jpg") and calls[0][3] is True
    assert calls[0][2].endswith("Choose a format:") and calls[1] == ("delete",)


def test_menu_falls_back_to_text_without_or_when_thumbnail_fails():
    from telegram.error import BadRequest
    assert _menu({"title": "T"})[0][0] == "edit_text"
    assert _menu({"title": "T", "thumbnail": "http://insecure/a.jpg"})[0][0] == "edit_text"
    assert _menu({"title": "T", "thumbnail": "https://x/a.jpg"}, photo_error=BadRequest("wrong file"))[0][0] == "edit_text"


def test_status_edits_go_to_the_caption_of_a_photo_card():
    async def go():
        got = []

        async def cap(caption=None, reply_markup=None):
            got.append(caption)
        await bot._edit(SimpleNamespace(photo=[1], edit_caption=cap), "x" * 2000)
        return got
    assert len(run(go())[0]) == 1000


def test_upload_shows_progress_status_then_sent():
    app = make_app(job_handler(["done"]))
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert any(e.startswith("📤 Uploading VIDEO to Telegram") for e in msg.edits)
    assert msg.kw["caption"] == "🎬 VIDEO\nT"
    assert msg.deleted


def test_link_that_is_too_big_leaves_the_done_status():
    app = make_app(job_handler(["done"], size=5 * 1024 * 1024))
    msg = FakeMessage()
    run(bot.watch_job(app, msg, {"id": "j1", "state": "queued", "title": "T"}))
    assert msg.edits[-1].startswith("🔗 VIDEO ready")


def test_smart_dashes_from_phone_keyboards_still_work():
    u = "https://youtu.be/x"
    assert bot.parse_quick_args([u, "–quality", "720p"]) == (u, "720p")
    assert bot.parse_quick_args([u, "—quality", "480"]) == (u, "480p")
    assert bot.parse_quick_args([u, "–q", "highest"]) == (u, "highest")


def test_finished_job_shows_the_kind_and_title_not_done():
    assert bot.fmt_job({"state": "done", "kind": "video", "title": "T"}) == "🎬 VIDEO\nT"
    assert bot.fmt_job({"state": "done", "kind": "audio", "title": "T"}) == "🎵 AUDIO\nT"
    assert "Done" not in bot.fmt_job({"state": "done", "kind": "video", "title": "T"})


def test_failed_upload_does_not_claim_a_video_was_sent():
    from telegram.error import TimedOut

    class Slow(FakeMessage):
        async def reply_video(self, f, filename=None, **kw):
            raise TimedOut("Timed out")

    slow = Slow()
    run(bot.watch_job(make_app(job_handler(["done"])), slow, {"id": "j1", "state": "queued", "title": "T"}))
    assert slow.edits[-1].startswith("⚠️ VIDEO downloaded but not sent")


def test_queue_shows_thumbnails_and_lists_jobs_without_one_as_text():
    def handler(req):
        if req.url.path.endswith("/jobs"):
            return httpx.Response(200, json=[
                {"id": "a", "state": "downloading", "title": "A", "thumb": True},
                {"id": "b", "state": "queued", "title": "B", "thumb": True},
                {"id": "c", "state": "queued", "title": "C", "thumb": False}])
        return httpx.Response(200, content=b"img")

    class M(FakeMessage):
        async def reply_media_group(self, media, **kw):
            self.group = media

    m = M()
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg(), "stashd": client(handler)}))
    run(bot._reply_queue(m, ctx))
    assert len(m.group) == 2 and "A" in m.group[0].caption
    assert len(m.replies) == 1 and "C" in m.replies[0]


def test_thumbnail_card_is_replaced_by_the_video():
    class Card(FakeMessage):
        photo = [1]

        async def edit_caption(self, caption=None, reply_markup=None):
            self.edits.append(caption)

        async def edit_media(self, media, **kw):
            self.media, self.kw = media, kw

    card = Card()
    run(bot.watch_job(make_app(job_handler(["done"])), card, {"id": "j1", "state": "queued", "title": "T"}))
    assert card.media.caption == "🎬 VIDEO\nT"
    assert not card.docs and not getattr(card, "deleted", False)


# ------------------------------------------------------------ ownership, groups, temp files

def _open_ctx(handler=None, **kw):
    return SimpleNamespace(application=SimpleNamespace(bot_data={
        "cfg": cfg(allowed_users=frozenset(), open_access=True, **kw), "stashd": client(handler or (lambda r: httpx.Response(200, json=[])))}))


def test_open_access_jobs_belong_to_whoever_started_them():
    ctx = _open_ctx(admin_users=frozenset({99}))
    bot._remember_owner(ctx, 1, "job1")
    assert bot._may_touch(ctx, 1, "job1")
    assert not bot._may_touch(ctx, 2, "job1"), "a stranger cancelled someone else's download"
    assert not bot._may_touch(ctx, 2, "unknown-job"), "jobs with no known owner (after a restart) are off limits"
    assert bot._may_touch(ctx, 99, "job1"), "admins may touch everything"
    # with an allowlist the listed users share the queue, as before
    shared = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg()}))
    assert bot._may_touch(shared, 1, "anything")


def test_cancel_and_retry_refuse_other_users_in_open_mode():
    ctx = _open_ctx()
    bot._remember_owner(ctx, 1, "job1")
    answers = []

    class Q:
        data = "c:job1"
        message = FakeMessage()

        async def answer(self, text=None, show_alert=False):
            answers.append(text)

    upd = SimpleNamespace(callback_query=Q(), effective_user=SimpleNamespace(id=2), effective_chat=SimpleNamespace(type="private"))
    run(bot.on_cancel(upd, ctx))
    Q.data = "r:job1"
    run(bot.on_retry(upd, ctx))
    assert answers == ["That download isn't yours.", "That download isn't yours."]


def test_queue_shows_only_your_own_jobs_in_open_mode():
    def handler(req):
        return httpx.Response(200, json=[{"id": "a", "state": "queued", "title": "Mine"}, {"id": "b", "state": "queued", "title": "Theirs"}])

    ctx = _open_ctx(handler)
    bot._remember_owner(ctx, 1, "a")
    bot._remember_owner(ctx, 2, "b")
    jobs = run(bot._queue_jobs(ctx, 1))
    assert [j["id"] for j in jobs] == ["a"]


def test_per_user_limit_in_open_mode():
    def handler(req):
        if req.url.path.endswith("/jobs") and req.method == "GET":
            return httpx.Response(200, json=[{"id": f"j{i}", "state": "queued", "title": "x"} for i in range(3)])
        raise AssertionError("a job was created past the limit")

    ctx = _open_ctx(handler, max_active_per_user=3)
    for i in range(3):
        bot._remember_owner(ctx, 7, f"j{i}")
    m = FakeMessage()
    m.chat_id = 7
    assert run(bot._start_job(ctx, m, "https://youtu.be/x", "video", "720p")) is False
    assert "already have 3" in m.edits[-1]


def test_groups_are_ignored():
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg()}))
    private = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(type="private"))
    group = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(type="supergroup"))
    assert bot._allowed(private, ctx) is True
    assert bot._allowed(group, ctx) is False


def test_fetch_file_removes_its_temp_folder_on_error(tmp_path):
    def handler(req):
        return httpx.Response(404)

    with pytest.raises(StashdError):
        run(client(handler).fetch_file("j1", str(tmp_path)))
    assert list(tmp_path.iterdir()) == [], "a failed download left its temp folder behind"


# ------------------------------------------------------------ restart recovery

def test_watched_jobs_are_saved_and_resumed_after_a_restart(tmp_path):
    state = tmp_path / "state.json"
    edits = []

    class StubBot:
        async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
            edits.append((chat_id, message_id, text))

    def handler(req):
        return httpx.Response(200, json={"id": "j1", "state": "failed", "title": "T", "error": {"title": "Gone", "message": "x"}})

    async def go():
        app = SimpleNamespace(bot=StubBot(), bot_data={"cfg": cfg(state_file=str(state), poll_seconds=0.01), "stashd": client(handler)})
        m = FakeMessage()
        m.chat_id, m.message_id = 5, 77
        app.bot_data["owners"] = {"j1": {5}}
        started = []
        orig = bot.watch_job

        async def never(app_, message, job):  # first run: the bot "stops" before the job finishes
            started.append(job["id"])
            await asyncio.sleep(3600)
        bot.watch_job = never
        try:
            bot.start_watch(app, m, {"id": "j1", "state": "downloading"})
            await asyncio.sleep(0.05)
            for t in list(app.bot_data["tasks"]):
                t.cancel()  # what shutdown does
            await asyncio.sleep(0.05)
        finally:
            bot.watch_job = orig
        saved = json.loads(state.read_text())
        assert saved["j1"] == {"chat_id": 5, "message_id": 77, "photo": False, "owners": [5]}, saved

        # second run: a new app object resumes it, edits the very same Telegram message, and forgets it when finished
        app2 = SimpleNamespace(bot=StubBot(), bot_data={"cfg": cfg(state_file=str(state), poll_seconds=0.01), "stashd": client(handler)})
        await bot.resume_watches(app2)
        for t in list(app2.bot_data["tasks"]):
            await t
        await asyncio.sleep(0.05)
        assert edits and edits[-1][0] == 5 and edits[-1][1] == 77, edits
        assert json.loads(state.read_text()) == {}, "a finished download stayed in the saved state"
        assert app2.bot_data["owners"]["j1"] == {5}

    import json
    run(go())


def test_resume_skips_jobs_stashd_no_longer_knows(tmp_path):
    state = tmp_path / "state.json"
    state.write_text('{"gone": {"chat_id": 1, "message_id": 2, "photo": false, "owners": []}, "bad": {"x": 1}}')

    def handler(req):
        return httpx.Response(404, json={"error": {"title": "Not found", "message": "", "code": "not_found"}})

    async def go():
        app = SimpleNamespace(bot=None, bot_data={"cfg": cfg(state_file=str(state)), "stashd": client(handler)})
        await bot.resume_watches(app)
        assert not app.bot_data.get("tasks")

    run(go())
