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
from stashd_client import Stashd, StashdError, qualities  # noqa: E402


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
        Config.from_env()
    monkeypatch.setenv("ALLOWED_USERS", "1, 2")
    assert Config.from_env().allowed_users == frozenset({1, 2})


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
        assert str(ei.value) == "Bad link: not allowed" and ei.value.code == "bad_url"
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
