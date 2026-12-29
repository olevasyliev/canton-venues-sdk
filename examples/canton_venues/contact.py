"""Canton Venues contact form: one POST endpoint, no address on the page.

Each message is appended to a JSON-lines file and, when ``CONTACT_CHAT_ID`` is set,
forwarded by the site's Telegram bot to that chat (past Telegram's length limit, in
numbered parts). The file is the record; Telegram is the notification, so a failed
send loses nothing.

Two forms post here: the dashboard's contact form (a message) and the build page's
"Register your app" (``kind: "register"``: the app, what it uses, what it wants next,
whether it wants a listing and its own line for it). A listing goes up by hand (build_page.APPS), never
straight from the form. The pricing page's request (``kind: "pricing"``) names a plan (pricing_page.PLANS),
who asks and how to reach them.

    python contact.py --port 8098 --log /opt/canton-venues/contact.jsonl

nginx proxies ``POST /api/contact`` here and rate-limits it per IP. Every message is kept, and the first
PINGS_A_DAY of a UTC day are forwarded (29 Dec 2026).
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tgapi

log = logging.getLogger("contact")

MAX_BODY = 16_000
LIMITS = {"name": 120, "contact": 200, "message": 4000, "app": 120, "url": 300, "uses": 200, "line": 280,
          "wants": 200, "plan": 20}
PLAN_NAMES = {"pro": "Pro, $199 a month", "partner": "Data partner, price by agreement"}
# Telegram's sendMessage takes 1-4096 characters (Bot API docs, counted after entities are parsed; read
# here as UTF-16 units, the stricter count). Until 30 Nov 2026 a longer message got a 400 and only a log
# line: a filled register form comes to ~5,300 characters, a pricing request to ~4,400 (audit C-9). It
# now goes out in parts of at most CHUNK, numbered "(1/3) ". Bound: the fields are cut to LIMITS (5,300
# characters at most, the register form), and escaping makes a character at most 6 ("&quot;"), so a
# message is at most ~32K, 9 parts (nginx also caps the body at 16k, as MAX_BODY does here).
CHUNK = 4000
PINGS_A_DAY = 20
LAST_PING = (f"\n\nThis is form message {PINGS_A_DAY} today. More of them until midnight UTC are saved on the server "
             "and not sent here. If it looks like a flood, open a Canton session.")
_pings = {"day": None, "n": 0}
_pings_lock = threading.Lock()
# a tag (the header's <b>...</b>, whole in the first part) or an entity is never cut
_ATOM = re.compile(r"<[^>]*>|&#?\w+;|.", re.S)


def clean(form: dict, key: str) -> str:
    return str(form.get(key) or "").strip()[: LIMITS[key]]


def read_form(form: dict) -> tuple[dict | None, str]:
    """The entry to keep, or None and why not. A form without ``kind`` is the contact form."""
    if form.get("kind") == "pricing":
        entry = {"kind": "pricing", "plan": clean(form, "plan"), "app": clean(form, "app"),
                 "contact": clean(form, "contact"), "message": clean(form, "message")}
        if entry["plan"] not in PLAN_NAMES:
            return None, "unknown plan"
        if not entry["contact"] or len(entry["app"]) < 2:
            return None, "name and contact are required"
        return entry, ""
    if form.get("kind") == "register":
        entry = {"kind": "register", "app": clean(form, "app"), "url": clean(form, "url"),
                 "uses": clean(form, "uses"), "wants": clean(form, "wants"), "contact": clean(form, "contact"),
                 "message": clean(form, "message"), "listed": form.get("listed") in (True, "on", "yes"),
                 "line": clean(form, "line")}
        if not entry["contact"] or len(entry["app"]) < 2:
            return None, "app and contact are required"
        return entry, ""
    entry = {"name": clean(form, "name"), "contact": clean(form, "contact"), "message": clean(form, "message")}
    if not entry["contact"] or len(entry["message"]) < 2:
        return None, "contact and message are required"
    return entry, ""


def notify_text(entry: dict) -> str:
    """The Telegram message for one entry, every field escaped for Telegram's HTML."""
    q = html.escape
    if entry.get("kind") == "pricing":
        return (f"<b>cantonvenues.com: pricing request</b>\n"
                f"Plan: {q(PLAN_NAMES[entry['plan']])}\n"
                f"From: {q(entry['app'])}\n"
                f"Reply to: {q(entry['contact'])}\n\n"
                f"{q(entry['message'] or '(nothing on what they need)')}")
    if entry.get("kind") == "register":
        listing = (f"yes, line: {q(entry['line'])}" if entry["line"] else "yes, no line") if entry["listed"] else "no"
        return (f"<b>cantonvenues.com: app registered</b>\n"
                f"App: {q(entry['app'])}\n"
                f"URL: {q(entry['url'] or '-')}\n"
                f"Uses: {q(entry['uses'] or '-')}\n"
                f"Wants next: {q(entry.get('wants') or '-')}\n"
                f"Reply to: {q(entry['contact'])}\n"
                f"Listing: {listing}\n\n"
                f"{q(entry['message'] or '(nothing on what they build)')}")
    return (f"<b>cantonvenues.com: new message</b>\n"
            f"From: {q(entry['name'] or '-')}\n"
            f"Reply to: {q(entry['contact'])}\n\n"
            f"{q(entry['message'])}")


def _units(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def split_text(text: str, limit: int = CHUNK) -> list[str]:
    """``text`` (Telegram HTML, already escaped) in parts of at most ``limit`` UTF-16 units with their
    "(i/n) " number, cut after a line break or a space where one falls in the second half of a part,
    never inside a tag or an entity. One part when it fits, unnumbered."""
    if _units(text) <= limit:
        return [text]
    room = limit - len("(99/99) ")
    atoms = _ATOM.findall(text)
    parts, start = [], 0
    while start < len(atoms):
        size, end = 0, start
        while end < len(atoms) and size + _units(atoms[end]) <= room:
            size += _units(atoms[end])
            end += 1
        end = max(end, start + 1)  # an atom past the limit alone goes out alone (none is, here)
        if end < len(atoms):
            half = start + (end - start) // 2
            for sep in ("\n", " "):
                cut = next((i for i in range(end - 1, half, -1) if atoms[i] == sep), None)
                if cut is not None:
                    end = cut + 1
                    break
        parts.append("".join(atoms[start:end]))
        start = end
    return [f"({i}/{len(parts)}) {p}" for i, p in enumerate(parts, 1)]


def ping_number() -> int:
    """Which of the day's (UTC) forwarded messages this one is; counted since the service started."""
    day = int(time.time() // 86400)
    with _pings_lock:
        if _pings["day"] != day:
            _pings.update(day=day, n=0)
        _pings["n"] += 1
        return _pings["n"]


def notify(entry: dict, note: str = "") -> bool:
    """Forward one entry to the owner's chat, ``note`` under it; True when every part went out."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("CONTACT_CHAT_ID")
    if not (token and chat):
        return False
    parts = split_text(notify_text(entry) + note)
    for i, text in enumerate(parts, 1):
        try:  # over IPv4: the server's IPv6 route to Telegram stalls, which held the visitor ~10 s (tgapi)
            status = tgapi.call(token, "sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                                       "disable_web_page_preview": "true"}, timeout=10)
            why = None if status == 200 else f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001 - the message is already on disk
            why = type(exc).__name__
        if why:
            # the rest would most likely fail the same way, each holding the visitor up to 10 s
            log.warning("telegram: part %d/%d not sent (%s)%s; the whole message is in the log file", i,
                        len(parts), why, ", the rest skipped" if i < len(parts) else "")
            return False
    return True


class Handler(BaseHTTPRequestHandler):
    log_path: Path

    def _reply(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_BODY:
            return self._reply(413 if size else 400, {"ok": False, "error": "empty or too large"})
        try:
            form = json.loads(self.rfile.read(size))
            assert isinstance(form, dict)
        except Exception:  # noqa: BLE001
            return self._reply(400, {"ok": False, "error": "bad request"})
        if form.get("website"):  # honeypot: people never see this field
            return self._reply(200, {"ok": True})
        entry, why = read_form(form)
        if entry is None:
            return self._reply(422, {"ok": False, "error": why})
        entry = {"t": int(time.time()), **entry, "ip": self.headers.get("X-Real-IP", "")}
        stored = True
        try:
            with self.log_path.open("a") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            # 30 Nov 2026: the unit makes only this file writable; a lead that cannot be kept is still
            # forwarded, and the visitor is told it failed only when neither worked
            stored = False
            log.error("%s not written (%s): forwarding only", self.log_path, type(exc).__name__)
        n = ping_number()
        told = n <= PINGS_A_DAY and notify(entry, LAST_PING if n == PINGS_A_DAY else "")
        if n > PINGS_A_DAY:
            log.warning("message %d today: kept in the file, not forwarded", n)
        if not told and not stored:
            return self._reply(500, {"ok": False, "error": "not saved, please try again later"})
        self._reply(200, {"ok": True})

    def log_message(self, fmt, *args) -> None:  # nginx already logs every request
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Canton Venues contact form")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8098)
    ap.add_argument("--log", default="contact.jsonl")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    Handler.log_path = Path(args.log)
    os.umask(0o077)  # messages carry people's contacts: owner-only file
    if Handler.log_path.exists():
        Handler.log_path.chmod(0o600)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
