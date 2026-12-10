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
    assert "boom" in bot.fmt_job({"state": "failed", "error_detail": "boom", "title": "T"})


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
        self.docs.append((filename, f.read()))

    async def reply_audio(self, f, filename=None, **kw):
        self.audios.append((filename, f.read()))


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
    assert any("Done" in e for e in msg.edits)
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
    out, created = _send(bot.on_link, "get this https://youtu.be/x please")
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
