"""Thin async client for the Stashd HTTP API (/api/v1). The bot never downloads anything itself."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx

TERMINAL = frozenset({"done", "failed", "cancelled", "expired"})


class StashdError(Exception):
    """An error returned by Stashd (or a connection problem), with text safe to show the user."""

    def __init__(self, title: str, message: str = "", code: str = "", retryable: bool = False):
        super().__init__(title)
        self.title, self.message, self.code, self.retryable = title, message, code, retryable

    def __str__(self) -> str:
        return f"{self.title}. {self.message}" if self.message else self.title


def _label(item: Any) -> str | None:
    """Probe quality entries may be plain strings or objects; accept both."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("quality", "label", "id", "name", "height"):
            if item.get(key) not in (None, ""):
                v = item[key]
                return f"{v}p" if key == "height" and isinstance(v, int) else str(v)
    return None


def qualities(probe: dict, kind: str) -> list[str]:
    raw = probe.get("video_qualities" if kind == "video" else "audio_qualities") or []
    seen: list[str] = []
    for item in raw:
        lab = _label(item)
        if lab and lab not in seen:
            seen.append(lab)
    return seen


class Stashd:
    def __init__(self, base_url: str, password: str = "", *, transport: httpx.AsyncBaseTransport | None = None):
        self.base = base_url.rstrip("/")
        auth = httpx.BasicAuth("bot", password) if password else None
        self._http = httpx.AsyncClient(
            base_url=f"{self.base}/api/v1", auth=auth, timeout=30, transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise StashdError("Cannot reach Stashd", str(e) or e.__class__.__name__) from e
        if r.status_code == 401:
            raise StashdError("Stashd rejected the password", "check STASHD_PASSWORD", "unauthorized")
        if r.status_code >= 400:
            try:
                err = r.json()["error"]
                raise StashdError(err.get("title", "Error"), err.get("message", ""),
                                  err.get("code", ""), bool(err.get("retryable")))
            except (ValueError, KeyError, TypeError):
                raise StashdError(f"Stashd returned HTTP {r.status_code}") from None
        return r

    async def probe(self, url: str) -> dict:
        return (await self._req("POST", "/probe", json={"url": url})).json()

    async def create_job(self, url: str, kind: str, quality: str) -> dict:
        return (await self._req("POST", "/jobs", json={"url": url, "kind": kind, "quality": quality})).json()

    async def job(self, jid: str) -> dict:
        return (await self._req("GET", f"/jobs/{jid}")).json()

    async def jobs(self) -> list[dict]:
        return (await self._req("GET", "/jobs")).json()

    async def cancel(self, jid: str) -> bool:
        return bool((await self._req("POST", f"/jobs/{jid}/cancel")).json().get("cancelled"))

    async def retry(self, jid: str) -> dict:
        return (await self._req("POST", f"/jobs/{jid}/retry")).json()

    async def system(self) -> dict:
        return (await self._req("GET", "/system")).json()

    async def thumb(self, jid: str) -> bytes | None:
        try:
            r = await self._http.get(f"/jobs/{jid}/thumb")
        except httpx.HTTPError:
            return None
        return r.content if r.status_code == 200 and r.content else None

    async def fetch_file(self, jid: str, dest_dir: str | None = None) -> Path:
        """Stream the file to disk, not memory. The caller deletes the directory."""
        d = Path(tempfile.mkdtemp(prefix="stashd-tg-", dir=dest_dir))
        out = d / "file"
        try:
            async with self._http.stream("GET", f"/jobs/{jid}/file") as r:
                if r.status_code >= 400:
                    raise StashdError("Could not fetch file", f"HTTP {r.status_code}")
                with out.open("wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
        except httpx.HTTPError as e:
            shutil.rmtree(d, ignore_errors=True)
            raise StashdError("Cannot reach Stashd", str(e)) from e
        except BaseException:  # a refused file, a full disk or a cancelled task must not leave the folder behind
            shutil.rmtree(d, ignore_errors=True)
            raise
        return out
