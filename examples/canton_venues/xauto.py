"""The posts of @CantonVenues on X, made and sent by themselves: two a day from Monday to Thursday.

    python xauto.py --api /var/www/canton-venues/api/v1 --state /var/www/canton-venues-state --keys /opt/canton-venues/x
    python xauto.py --preview DIR            # every card from today's data, nothing sent

A timer starts it at 10:00 and 15:30 Barcelona time, with two more tries a quarter of an hour apart. It
looks up the slot's kind in ``WEEK``, asks xfigures.py for the story, draws it (xcards.py) and:

- ``XAUTO=dry``, the default: sends the post to the owner's chat (CONTACT_CHAT_ID) as a draft;
- ``XAUTO=live``: posts it (xclient.py) and sends the owner the link. Needs token.json in ``--keys``;
- ``XAUTO=off``, or a file named STOP in ``--keys``: does nothing.

The ledger (xauto.json in the state directory) holds every slot's outcome. A slot is written down as "sending"
before the request that makes the post, and one found in that state later is never sent again: the owner is told
to look. ``XAUTO_MONTH_CAP`` (45) is the most posts in a calendar month. A slot with no post costs one line in
the owner's chat with the reason, except a Friday without a milestone.

While this runs (``on``) the collector's older daily draft (xpost.py) stays quiet, and comes back by itself
if this is off or has not run for a day.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import tgapi
import xclient

log = logging.getLogger("xauto")

MADRID = ZoneInfo("Europe/Madrid")
WEEK_A = date(2026, 12, 14)            # the Monday of the first week A; A and B then take turns
MORNING, AFTERNOON = (10, 0), (15, 30)
# weekday and slot -> the kind of post, or (week A's, week B's)
WEEK: dict[tuple[int, tuple[int, int]], str | tuple[str, str]] = {
    (0, MORNING): "week", (0, AFTERNOON): "world_metal",
    (1, MORNING): ("question", "hours"), (1, AFTERNOON): "depth",
    (2, MORNING): ("answer", "mix"), (2, AFTERNOON): "world_crypto",
    (3, MORNING): "cost", (3, AFTERNOON): "book",
    (4, MORNING): "new",
}
NAME = {"week": "Week by asset", "world_metal": "Price against the world, metals", "question": "Question of the week",
        "hours": "Market hours", "depth": "Market depth", "answer": "Question of the week, the answer", "mix": "Month by month",
        "world_crypto": "Price against the world, crypto", "cost": "Cost of a trade", "book": "Order book", "new": "New on Canton"}
DRAFT_ONLY = {"new"}                   # names one team: the owner's yes first
OPEN_S = 50 * 60                       # how long after its time a slot can still go out
LAST_TRY_S = 30 * 60                   # from here on a failure is final, and the owner hears of it
ALIVE_S = 26 * 3600
POLL_MIN = 23 * 60                     # the poll closes before its answer goes out the next morning
MONTH_CAP = 45
KEEP = 400
DONE = {"posted", "draft", "skipped", "failed", "unknown", "missed"}
# what went out by hand before this ran: the turn passes to the other metal
BEFORE = [{"kind": "hours", "subject": "EXAU", "key": "break", "value": 3_369_000, "t": 1797206400}]


# === the schedule ============================================================

def kind_at(day: date, slot: tuple[int, int]) -> str | None:
    k = WEEK.get((day.weekday(), slot))
    if isinstance(k, tuple):
        monday = day - timedelta(days=day.weekday())
        k = k[(monday - WEEK_A).days // 7 % 2]
    return k


def slots(day: date) -> list[tuple[str, str, datetime]]:
    """(id, kind, start) of a day's slots; the id is the local date and time, so a clock change moves nothing."""
    out = []
    for s in (MORNING, AFTERNOON):
        if kind := kind_at(day, s):
            start = datetime(day.year, day.month, day.day, *s, tzinfo=MADRID)
            out.append((f"{day.isoformat()} {s[0]:02}:{s[1]:02}", kind, start))
    return out


def due(now: datetime) -> tuple[str, str, datetime] | None:
    for s in slots(now.astimezone(MADRID).date()):
        if 0 <= (now - s[2]).total_seconds() < OPEN_S:
            return s
    return None


# === the ledger ==============================================================

class Ledger:
    """xauto.json: {"seen", "mode", "began", "slots": {id: {...}}}. A file that is there but cannot be read
    stops everything: an empty one in its place would forget what has been posted."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.doc = json.loads(path.read_text())
        except FileNotFoundError:
            self.doc = {}
        self.slots: dict[str, dict] = self.doc.setdefault("slots", {})

    def save(self) -> None:
        for old in sorted(self.slots)[:-KEEP]:
            del self.slots[old]
        xclient.write_private(self.path, self.doc)

    def put(self, slot: str, **what) -> None:
        self.slots[slot] = {**self.slots.get(slot, {}), **what}
        self.save()

    def told(self, mode: str) -> list[dict]:
        """The posts readers have seen (live), or the drafts and posts the owner has (dry), oldest first."""
        seen = {"posted", "unknown"} | ({"draft"} if mode == "dry" else set())
        return BEFORE + [e for _, e in sorted(self.slots.items()) if e.get("state") in seen and e.get("kind")]

    def last(self, mode: str) -> Callable[[str, str, str], float | None]:
        rows = self.told(mode)
        return lambda kind, subject, key: next((e["value"] for e in reversed(rows) if (e["kind"], e.get("subject", ""), e.get("key"))
                                                == (kind, subject, key)), None)

    def used(self, mode: str, kind: str) -> Callable[[str], int]:
        rows = self.told(mode)
        return lambda subject: max((int(e["t"]) for e in rows if e["kind"] == kind and e.get("subject") == subject), default=0)

    def month(self, now: datetime) -> int:
        """Live posts of this calendar month, those whose fate is unknown included."""
        here = now.astimezone(MADRID).strftime("%Y-%m")
        return sum(1 for k, e in self.slots.items() if k.startswith(here) and e.get("mode") == "live"
                   and e.get("state") in ("posted", "unknown", "sending"))

    def asked(self, day: date, mode: str) -> dict | None:
        """What the week's question was, if it went out the same way its answer would."""
        monday = day - timedelta(days=day.weekday())
        e = self.slots.get(f"{(monday + timedelta(days=1)).isoformat()} 10:00") or {}
        ok = e.get("state") == "posted" or mode == "dry" and e.get("state") == "draft"
        return e.get("note") if e.get("kind") == "question" and ok else None


def on(state: Path, now: datetime) -> bool:
    """Whether this has run within the last day and was not off: the collector's older draft then rests."""
    try:
        d = json.loads((state / "xauto.json").read_text())
        return d["mode"] in ("dry", "live") and 0 <= now.timestamp() - float(d["seen"]) + 60 < ALIVE_S
    except (OSError, ValueError, KeyError, TypeError):
        return False


# === the owner's chat =========================================================

class Owner:
    """The owner's chat with the site's bot. A message that does not go through is logged by its first line."""

    def __init__(self, call=tgapi.call):
        self.call, self.token, self.chat = call, os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("CONTACT_CHAT_ID")

    def _send(self, method: str, fields: dict, files: dict | None = None) -> bool:
        if not (self.token and self.chat):
            log.warning("telegram: TELEGRAM_BOT_TOKEN or CONTACT_CHAT_ID not set")
            return False
        try:
            status = self.call(self.token, method, {"chat_id": self.chat, **fields}, timeout=60 if files else 15, files=files)
        except Exception as exc:  # noqa: BLE001 - its text can hold the path, and the path the token
            log.warning("telegram: %s", type(exc).__name__)
            return False
        if status != 200:
            log.warning("telegram: %s %s", method, status)
        return status == 200

    def say(self, text: str) -> bool:
        log.info("%s", text)
        return self._send("sendMessage", {"text": text[:4000]})

    def picture(self, png: bytes, text: str) -> bool:
        return self._send("sendPhoto", {"caption": text[:1024]}, {"photo": ("card.png", "image/png", png)})

    def video(self, mp4: bytes, text: str, seconds: float) -> bool:
        return self._send("sendVideo", {"caption": text[:1024], "width": 1200, "height": 1200, "duration": round(seconds),
                                        "supports_streaming": "true"}, {"video": ("card.mp4", "video/mp4", mp4)})


# === one run =================================================================

def mode_now(keys: Path) -> str:
    """off, dry or live. Anything but a plain "live" or "off" is dry; a STOP file beats them all."""
    want = (os.getenv("XAUTO") or "dry").strip().lower()
    if want == "off" or (keys / "STOP").exists():
        return "off"
    return "live" if want == "live" else "dry"


def month_cap() -> int:
    try:
        return max(0, int(os.getenv("XAUTO_MONTH_CAP") or MONTH_CAP))
    except ValueError:
        return MONTH_CAP


@contextlib.contextmanager
def alone(path: Path) -> Iterator[bool]:
    """One run at a time; False when another is at it."""
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("not https")
    req = urllib.request.Request(url, headers={"User-Agent": "canton-venues/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(2_000_000)


def media(story, icons: dict[str, bytes]) -> tuple[bytes | None, bytes | None]:
    """(the card as PNG, the moving one as MP4 when there is one and ffmpeg is there)."""
    import xcards
    if story.poll is not None:
        return None, None
    png = xcards.png(xcards.draw(story, icons))
    if story.kind != "hours":
        return png, None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            return png, xcards.hours_video(story, Path(tmp) / "card.mp4").read_bytes()
        except xcards.Unfit as exc:
            log.warning("no video, the still goes out: %s", exc)
            return png, None


class Run:
    """One start of the timer. Everything it touches outside is handed in, so the tests can stand in for it."""

    def __init__(self, state: Path, keys: Path, api: Path | None = None, now: datetime | None = None, owner: Owner | None = None,
                 client: Callable[[Path], xclient.XClient] = xclient.XClient, build=None, sleep=time.sleep, draw=media, icons=None):
        self.state, self.keys, self.api = state, keys, api
        self.fixed, self.owner, self.client = now, owner or Owner(), client
        self.sleep, self.draw, self.build, self.icons = sleep, draw, build or self._build, icons or self._icons

    def now(self) -> datetime:
        return self.fixed or datetime.now(UTC)

    def go(self, again: str | None = None) -> str:
        """What happened, in a word, for the log and the tests. ``again``: one slot of today, on the owner's word."""
        self.state.mkdir(parents=True, exist_ok=True)
        with alone(self.state / "xauto.lock") as free:
            if not free:
                return "busy"
            try:
                self.ledger = Ledger(self.state / "xauto.json")
            except (OSError, ValueError, AttributeError):
                self.owner.say("X posts: the ledger cannot be read, so nothing is posted until it is looked at.")
                return "no ledger"
            return self._go() if again is None else self._again(again)

    def _again(self, sid: str) -> str:
        """A slot of today that gave no post, once more after its time: the same checks, the same single send.
        Never one that went out, may have gone out, or was not tried yet."""
        now, mode = self.now(), mode_now(self.keys)
        self._close_open()
        self.ledger.save()
        kind = next((k for s, k, start in slots(now.astimezone(MADRID).date()) if s == sid and start <= now), None)
        if mode == "off" or kind is None:
            return "off" if mode == "off" else "not a slot of today"
        if self.ledger.slots.get(sid, {}).get("state") not in ("skipped", "missed"):
            return "not a skipped slot"
        self.ledger.slots[sid].pop("why", None)
        return self._slot(sid, kind, mode, now, True)

    def _go(self) -> str:
        now, mode = self.now(), mode_now(self.keys)
        doc = self.ledger.doc
        if doc.get("mode", "off") == "off":  # switched on just now: what passed before is nobody's miss
            doc["began"] = int(now.timestamp())
        doc.update(seen=int(now.timestamp()), mode=mode)
        self._close_open()
        if mode != "off":
            self._missed(now)
        self.ledger.save()
        slot = due(now)
        if mode == "off" or slot is None:
            return "off" if mode == "off" else "nothing due"
        sid, kind, start = slot
        if self.ledger.slots.get(sid, {}).get("state") in DONE:
            return "done already"
        return self._slot(sid, kind, mode, now, (now - start).total_seconds() >= LAST_TRY_S)

    def _slot(self, sid: str, kind: str, mode: str, now: datetime, final: bool) -> str:
        note = ""
        if mode == "live" and not (self.keys / "token.json").exists():
            mode, note = "dry", "X is not connected, so this is a draft."
        if mode == "live" and self.ledger.month(now) >= month_cap():
            return self._no(sid, kind, "skipped", f"the month's {month_cap()} posts are used up")
        return self._make(sid, kind, "dry" if kind in DRAFT_ONLY else mode, final, note)

    def _close_open(self) -> None:
        """Slots a run died on in the middle of sending. Nobody knows whether they went out: never sent again."""
        for sid, e in self.ledger.slots.items():
            if e.get("state") != "sending":
                continue
            e["state"] = "unknown"
            if e.get("mode") == "live":
                self.owner.say(f"X, {sid} ({NAME[e['kind']]}): the run stopped while posting, so the post may be up or not. "
                               "It will not be sent again. Please look at the account.")

    def _missed(self, now: datetime) -> None:
        """Slots of the last day that passed with no run at all."""
        today = now.astimezone(MADRID).date()
        for sid, kind, start in [*slots(today - timedelta(days=1)), *slots(today)]:
            e = self.ledger.slots.get(sid, {})
            if e.get("state") in DONE or start.timestamp() <= self.ledger.doc["began"] or (now - start).total_seconds() < OPEN_S:
                continue
            self._no(sid, kind, "missed", f"X said {e['why']}, and there was no later try" if e else "there was no run at that time")

    def _no(self, sid: str, kind: str, state: str, why: str, quiet: bool = False) -> str:
        self.ledger.put(sid, kind=kind, state=state, why=why, t=int(self.now().timestamp()))
        line = f"X, {sid} ({NAME[kind]}): no post. {why[:1].upper()}{why[1:]}".rstrip(".") + "."
        if quiet:
            log.info("%s", line)
        else:
            self.owner.say(line)
        return state

    def _make(self, sid: str, kind: str, mode: str, final: bool, note: str) -> str:
        import xfigures
        for turn in range(3):
            try:
                story = self.build(kind, mode, sid)
                break
            except (xfigures.Repeat, xfigures.Nothing) as exc:
                return self._no(sid, kind, "skipped", str(exc), quiet=kind in DRAFT_ONLY)
            except xfigures.NotReady as exc:
                if turn < 2:  # the collector may be between two ticks
                    self.sleep(60)
                    continue
                return self._later(sid, kind, str(exc), final)
            except xfigures.Odd as exc:
                return self._later(sid, kind, str(exc), final)
            except Exception as exc:
                log.exception("x post %s", kind)
                return self._later(sid, kind, f"an error in our own code ({type(exc).__name__})", final)
        try:
            png, mp4 = self.draw(story, self.icons())
        except Exception as exc:
            log.exception("x card %s", kind)
            return self._later(sid, kind, f"the card could not be drawn ({type(exc).__name__}: {exc})", final)
        what = {"kind": kind, "subject": story.subject, "key": story.key, "value": story.value, "note": story.note,
                "title": story.title or story.text, "t": int(self.now().timestamp()), "mode": mode}
        return (self._live if mode == "live" else self._draft)(sid, story, what, png, mp4, final, note)

    def _later(self, sid: str, kind: str, why: str, final: bool) -> str:
        if final:
            return self._no(sid, kind, "skipped", why)
        log.warning("%s %s: not yet, %s", sid, kind, why)
        return "later"

    def _draft(self, sid: str, story, what: dict, png, mp4, final: bool, note: str) -> str:
        self.ledger.put(sid, **what, state="sending")
        head = f"X draft, {sid}, {NAME[story.kind]}." + (f" {note}" if note else "")
        if story.kind in DRAFT_ONLY:
            head += " It names a team, so it is never posted by itself: post it by hand if it is right."
        body = f"{head}\n\n{story.text}" + ("\n\nPoll: " + " / ".join(story.poll) if story.poll else "")
        if story.poll is not None:
            sent = self.owner.say(body)
        else:
            sent = (self.owner.video(mp4, body, _seconds()) if mp4 else False) or self.owner.picture(png, body)
        self.ledger.put(sid, state="draft" if sent else "failed")
        return "draft" if sent else "failed"

    def _live(self, sid: str, story, what: dict, png, mp4, final: bool, note: str) -> str:
        x = self.client(self.keys / "token.json")
        try:
            x.token()
            mid = None if story.poll is not None else x.upload(mp4, "video/mp4") if mp4 else x.upload(png, "image/png")
        except xclient.Refused as exc:
            return self._later(sid, story.kind, str(exc), final or isinstance(exc, xclient.SignIn))
        if mode_now(self.keys) != "live":  # stopped while the card was being made
            return self._no(sid, story.kind, "skipped", "it was stopped while the card was being made")
        self.ledger.put(sid, **what, state="sending")  # on the disk before the request: from here on, at most once
        try:
            pid = x.post(story.text, mid, story.poll, POLL_MIN)
        except xclient.Refused as exc:
            if final:
                return self._no(sid, story.kind, "failed", f"X said {exc}")
            self.ledger.put(sid, state="refused", why=str(exc))  # surely not up: the next try may post it
            return "later"
        except xclient.Unsure as exc:
            self.ledger.put(sid, state="unknown", why=str(exc))
            self.owner.say(f"X, {sid} ({NAME[story.kind]}): {exc}, so the post may be up or not. It will not be sent again. "
                           "Please look at the account.")
            return "unknown"
        self.ledger.put(sid, state="posted", id=pid)
        self.owner.say(f"Posted on X, {NAME[story.kind]}: https://x.com/{x.account or 'i'}/status/{pid}")
        return "posted"

    # --- the real ones ---
    def _build(self, kind: str, mode: str, sid: str):
        import xfigures
        self.data = xfigures.Data(self.now(), self.api, self.state)
        return xfigures.BUILD[kind](self.data, self.ledger.last(mode), used=self.ledger.used(mode, kind),
                                    asked=self.ledger.asked(date.fromisoformat(sid[:10]), mode))

    def _icons(self) -> dict[str, bytes]:
        import xfigures
        return xfigures.icons(self.data, self.state / "x-icons", fetch)


def _seconds() -> float:
    import xcards
    return xcards.VIDEO_S


def preview(out: Path, api: Path | None, state: Path | None, now: datetime, kinds: list[str]) -> None:
    """Every card and text from the data as it is, to files; nothing is sent and no ledger is read."""
    import xfigures
    out.mkdir(parents=True, exist_ok=True)
    data, asked = xfigures.Data(now, api, state), None
    icons = xfigures.icons(data, out / "icons", fetch)
    for kind in kinds:
        try:
            s = xfigures.BUILD[kind](data, lambda *_: None, asked=asked)
        except xfigures.Hold as exc:
            print(f"{kind}: no post. {exc}")
            continue
        asked = s.note or asked
        png, mp4 = media(s, icons)
        for ext, blob in (("png", png), ("mp4", mp4)):
            if blob:
                (out / f"{kind}.{ext}").write_bytes(blob)
        print(f"{kind}: {s.title}\n{s.text}\n" + (f"Poll: {' / '.join(s.poll)}\n" if s.poll else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--api", type=Path, help="the collector's api/v1 directory; without it, the site's own API")
    ap.add_argument("--state", type=Path, help="the state directory: the ledger, the archive, the icons")
    ap.add_argument("--keys", type=Path, help="where token.json and STOP are")
    ap.add_argument("--preview", type=Path, help="draw into this directory and send nothing")
    ap.add_argument("--kind", choices=list(NAME), action="append", help="with --preview: only these")
    ap.add_argument("--again", metavar="SLOT", help="one slot of today that was skipped or missed, as 'YYYY-MM-DD HH:MM': make and send it now")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpcore"):  # their lines carry whole addresses
        logging.getLogger(name).setLevel(logging.WARNING)
    if a.preview:
        preview(a.preview, a.api, a.state, datetime.now(UTC), a.kind or list(NAME))
        return
    if not (a.state and a.keys):
        ap.error("--state and --keys are needed")
    log.info("%s", Run(a.state, a.keys, a.api).go(a.again))


if __name__ == "__main__":
    main()
