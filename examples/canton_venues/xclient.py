"""X's API v2 for one account: the sign-in kept alive, a picture or a video uploaded, one post made.

Used by xauto.py. X's rules as its docs have them (docs.x.com, read 14 Dec 2026): an OAuth 2.0 access token
lasts two hours and is renewed with a refresh token; media goes up in three steps (initialize, append,
finalize), a video is then processed before it can be posted.

The token file holds client_id, client_secret, access_token, refresh_token, expires_at, scope and account,
mode 600. The docs do not say whether a refresh token survives its use, so each is taken as good for one:
the new pair is on disk before the new access token is used, and only one process renews at a time.

Nothing here logs, and no message of an exception holds a token (``_clean``).
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import re
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path

import tgapi

API = "https://api.x.com"
EARLY_S = 300              # renew this long before the access token runs out
CHUNK = 4 * 1024 * 1024    # an append takes up to 8 MB
PROCESS_S = 180            # the longest wait for X to process a video
SECRET = ("client_id", "client_secret", "access_token", "refresh_token")


class Refused(Exception):
    """X said no, or was never reached: nothing was posted."""


class SignIn(Refused):
    """The sign-in is gone: the account has to be connected again."""


class Unsure(Exception):
    """The request went out and no clear answer came back: the post may be up."""


class NoAnswer(Exception):
    """From ``http``: no answer. ``sent`` says whether the request may have reached X."""

    def __init__(self, what: str, sent: bool):
        super().__init__(what)
        self.sent = sent


Http = Callable[[str, str, dict, bytes | None, float], tuple[int, bytes]]


def http(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    import httpx
    try:
        r = httpx.request(method, url, headers={"User-Agent": "canton-venues/1.0", **headers}, content=body, timeout=timeout)
        return r.status_code, r.content
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise NoAnswer(type(exc).__name__, sent=False) from None
    except httpx.HTTPError as exc:
        raise NoAnswer(type(exc).__name__, sent=True) from None


def write_private(path: Path, doc: dict, fd: int | None = None, tmp: Path | None = None) -> None:
    """``doc`` to ``path`` by a temp file that is on the disk before it takes the name; mode 600."""
    if fd is None:
        fd, tmp = open_private(path)
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    d = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(d)
    finally:
        os.close(d)


def open_private(path: Path) -> tuple[int, Path]:
    tmp = path.with_name(path.name + ".new")
    return os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), tmp


class XClient:
    def __init__(self, keys: Path, http: Http = http, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, api: str = API):
        self.path, self.http, self.now, self.sleep, self.api = keys, http, now, sleep, api

    @property
    def account(self) -> str:
        return str(self._read().get("account") or "").lstrip("@")

    # --- the sign-in ---
    def _read(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            if all(isinstance(d.get(k), str) and d[k] for k in SECRET):
                return d
        except (OSError, ValueError):
            pass
        raise SignIn("the X sign-in cannot be read: connect the account again")

    @contextlib.contextmanager
    def _alone(self) -> Iterator[None]:
        with open(self.path.with_name("token.lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def token(self, dead: str | None = None) -> str:
        """A live access token. ``dead``: one X has just turned down, renewed whatever its date says,
        unless another process has done it meanwhile."""
        with self._alone():
            d = self._read()
            if d["access_token"] != dead and float(d.get("expires_at") or 0) - self.now() > EARLY_S:
                return d["access_token"]
            return self._renew(d)

    def _renew(self, d: dict) -> str:
        fd, tmp = open_private(self.path)  # a full or read-only disk is found out before the token is spent
        try:
            basic = base64.b64encode(f"{urllib.parse.quote(d['client_id'], safe='')}:"
                                     f"{urllib.parse.quote(d['client_secret'], safe='')}".encode()).decode()
            body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": d["refresh_token"]}).encode()
            try:
                status, raw = self.http("POST", f"{self.api}/2/oauth2/token",
                                        {"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"}, body, 30)
            except NoAnswer as exc:
                raise Refused(f"X did not renew the sign-in ({exc})") from None
            got = _json(raw)
            if status in (400, 401):
                raise SignIn(f"X no longer takes the sign-in ({_clean(_said(status, got), d)}): connect the account again")
            if status != 200 or not isinstance(got.get("access_token"), str) or not got["access_token"]:
                raise Refused(f"X did not renew the sign-in ({_clean(_said(status, got), d)})")
            new = {**d, "access_token": got["access_token"], "refresh_token": got.get("refresh_token") or d["refresh_token"],
                   "expires_at": int(self.now()) + int(got.get("expires_in") or 7200), "scope": got.get("scope") or d.get("scope")}
            write_private(self.path, new, fd, tmp)
            fd = None
            return new["access_token"]
        finally:
            if fd is not None:
                os.close(fd)
                tmp.unlink(missing_ok=True)

    # --- calls ---
    def _call(self, method: str, path: str, body: bytes | None = None, kind: str | None = None,
              timeout: float = 60) -> tuple[int, dict]:
        """One call as the account; a token X turns down is renewed once and the call made again."""
        token = self.token()
        for again in (False, True):
            headers = {"Authorization": f"Bearer {token}", **({"Content-Type": kind} if kind else {})}
            status, raw = self.http(method, self.api + path, headers, body, timeout)
            if status != 401 or again:
                break
            token = self.token(dead=token)
        return status, _json(raw)

    def _ok(self, what: str, *args, **kw) -> dict:
        """A call with no effect anybody can see: any failure is a plain no."""
        try:
            status, got = self._call(*args, **kw)
        except NoAnswer as exc:
            raise Refused(f"{what}: no answer ({exc})") from None
        if not 200 <= status < 300:
            raise Refused(f"{what}: {self._clean(_said(status, got))}")
        return got.get("data") or {}

    def _clean(self, text: str) -> str:
        return _clean(text, self._read())

    def upload(self, data: bytes, kind: str) -> str:
        """The media id of a picture ("image/png") or a video ("video/mp4"), ready to be posted."""
        video = kind.startswith("video/")
        ask = {"media_type": kind, "total_bytes": len(data), "media_category": "tweet_video" if video else "tweet_image"}
        got = self._ok("upload", "POST", "/2/media/upload/initialize", json.dumps(ask).encode(), "application/json")
        mid = str(got.get("id") or "")
        if not mid.isdigit():
            raise Refused("upload: X gave no media id")
        for n in range(0, len(data), CHUNK):
            body, form = tgapi.multipart({"segment_index": n // CHUNK}, {"media": ("media", kind, data[n:n + CHUNK])})
            self._ok("upload", "POST", f"/2/media/upload/{mid}/append", body, form, timeout=120)
        info = self._ok("upload", "POST", f"/2/media/upload/{mid}/finalize").get("processing_info")
        end = self.now() + PROCESS_S
        while info and info.get("state") != "succeeded":
            if info.get("state") == "failed":
                raise Refused("upload: X could not process the video")
            if self.now() >= end:
                raise Refused("upload: X is still processing the video")
            self.sleep(max(1, min(30, int(info.get("check_after_secs") or 5))))
            info = self._ok("upload", "GET", f"/2/media/upload?command=STATUS&media_id={mid}").get("processing_info")
        return mid

    def post(self, text: str, media: str | None = None, poll: list[str] | None = None, minutes: int = 1440,
             reply_to: str | None = None) -> str:
        """The new post's id. ``Refused``: it is not up. ``Unsure``: it may be. ``reply_to``: the post it answers."""
        doc: dict = {"text": text}
        if reply_to:
            doc["reply"] = {"in_reply_to_tweet_id": reply_to}
        if media:
            doc["media"] = {"media_ids": [media]}
        if poll:
            doc["poll"] = {"options": poll, "duration_minutes": minutes}
        try:
            status, got = self._call("POST", "/2/tweets", json.dumps(doc).encode(), "application/json")
        except NoAnswer as exc:
            if exc.sent:
                raise Unsure(f"no answer from X ({exc})") from None
            raise Refused(f"X could not be reached ({exc})") from None
        if 400 <= status < 500:
            raise Refused(self._clean(_said(status, got)))
        pid = str((got.get("data") or {}).get("id") or "")
        if not (200 <= status < 300 and pid.isdigit()):
            raise Unsure(f"X answered {status}" + ("" if pid else " with no post id"))
        return pid


def _json(raw: bytes) -> dict:
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def _said(status: int, got: dict) -> str:
    """X's own words about a refusal, a few fixed fields only."""
    first = got["errors"][0] if isinstance(got.get("errors"), list) and got["errors"] and isinstance(got["errors"][0], dict) else {}
    words = next((str(v) for v in (got.get("detail"), got.get("error_description"), first.get("message"), got.get("title"),
                                   got.get("error")) if v), "")
    return f"{status} {words}".strip()[:200]


def _clean(text: str, d: dict) -> str:
    for k in SECRET:
        text = text.replace(d[k], "…")
    return re.sub(r"[\w-]{30,}", "…", text)  # and anything else that looks like a key
