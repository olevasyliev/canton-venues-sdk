"""The market as it stood at every tick, kept so a trade can be priced again afterwards.

One gzip member per tick in ``<dir>/YYYY-MM-DD.jsonl.gz`` (UTC day), each a JSON line starting
``{"t":``: the pricing state a quote reads (pools.json's CC price, CC pools, order books, other
pools and the pools marked not trading), every token's symbol and dollar price, and the network fee
table the tick netted with. ``around`` finds the readings either side of a moment, and ``model.venue_quotes``
under ``model.fees_from`` prices any trade on them exactly as a live quote is priced. About 6 KB a
tick compressed, under 2 MB a day. Kept off the web root, like the hourly best-execution record.

A member torn by a crash or a full disk mid-append loses that tick alone: each member is read on its
own and checked (zlib verifies its CRC and length), and the members after a torn one still count.
"""

from __future__ import annotations

import gzip
import json
import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path

import repairs

KEEP_DAYS = 400
DAY = 86400
# every gzip member starts with these bytes (ID1, ID2, deflate): where the next one may start after a
# torn one. They can also occur inside compressed data by chance, so a match is only a candidate
MAGIC = b"\x1f\x8b\x08"
# day files whose readings are kept in memory between calls, each reading as its own compressed member
# (30 Nov 2026): a check then decompresses the one or two readings it needs, not three whole days. The
# MCP service has MemoryMax=200M. A synthetic day of 2.8 MB compressed came to 9.8 MB decompressed
# (measured 30 Nov 2026; the live day's sizes are not measured here), so 4 days kept decompressed would
# hold ~40 MB or more, and 4 days of compressed members ~11 MB
CACHE_DAYS = 4

_days: OrderedDict[Path, tuple[tuple, list[tuple[int, bytes]]]] = OrderedDict()
_firsts: dict[Path, tuple[tuple, int | None]] = {}
_lock = threading.Lock()


def _name(t: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t)) + ".jsonl.gz"


def reading(pools: dict, tokens: list[dict], fees: dict) -> dict:
    """One tick's reading: ``pools`` is pools.json as written, ``tokens`` tokens.json's list (each
    token's symbol, dollar price, 24h volume and supply are kept), ``fees`` ``model.fee_table_json()`` at that tick."""
    return {"t": int(pools["t"]), "cc_usd": pools["cc_usd"], "pools": pools["pools"],
            "books": pools.get("books") or {}, "other_pools": pools.get("other_pools") or [],
            "cl_pools": pools.get("cl_pools") or [],  # Tradecraft's V7 pools, from 26 Dec 2026
            "not_trading": pools.get("not_trading") or [],
            # the venues and books this reading holds nothing of because they could not be read, from 29 Dec 2026
            "not_read": [{k: x.get(k) for k in ("venue", "name", "missing", "markets", "short", "text")} for x in pools.get("not_read") or []],
            # each token: symbol, dollar price, then (from 4 Dec 2026) its 24h volume and registry supply,
            # so turnover can be read back over 7 and 30 days; readers take [0] and [1] only
            "tokens": {x["key"]: [x["symbol"], x.get("price_usd"), x.get("volume_24h_usd"), x.get("supply")]
                       for x in tokens}, "fees": fees}


def record(directory: Path, snap: dict) -> None:
    """Append one reading to its day's file as a new gzip member. The member is compressed first and
    written in one call (30 Nov 2026), so a crash mid-write tears this one at most; the readers below
    skip a torn member and keep the ones after it."""
    directory.mkdir(parents=True, exist_ok=True)
    line = json.dumps(snap, separators=(",", ":")) + "\n"
    member = gzip.compress(line.encode())
    with (directory / _name(snap["t"])).open("ab") as f:
        f.write(member)


def prune(directory: Path, now: int, keep_days: int = KEEP_DAYS) -> None:
    """Drop day files older than ``keep_days`` (by name only: a torn file goes the same way)."""
    cut = _name(now - keep_days * DAY)
    for p in directory.glob("*.jsonl.gz"):
        if p.name < cut:
            p.unlink()


def _member(data: bytes, view: memoryview, pos: int) -> tuple[bytes, int] | None:
    """The gzip member that starts at ``pos``: (what it holds, where it ends), or None when it is torn
    or no member at all. Fed up to each candidate start of a next member: one that falls inside this
    member's compressed bytes by chance is fed on, and a torn member runs out or fails its checksum."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)  # a gzip member: header, deflate, CRC and length checked
    parts = []
    start = pos
    while True:
        nxt = data.find(MAGIC, start + 1)
        stop = len(data) if nxt < 0 else nxt
        try:
            parts.append(d.decompress(view[start:stop]))
        except zlib.error:
            return None
        if d.eof:
            return b"".join(parts), stop - len(d.unused_data)
        if nxt < 0:
            return None
        start = nxt


def _members(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """Every whole member in a day file as (start, end, what it holds), in order. 30 Nov 2026: the
    gzip module raised zlib.error at a torn member (34 of 40 cut points in the audit's test), which no
    reader caught, so one torn append broke every check around that day for good; and the module
    could hand back a garbage line from a torn member. A torn member is skipped here, and reading
    goes on from the next member start."""
    view = memoryview(data)
    pos = 0
    while 0 <= pos < len(data):
        got = _member(data, view, pos)
        if got is None:
            pos = data.find(MAGIC, pos + 1)
            continue
        raw, end = got
        yield pos, end, raw
        pos = end


def _good(raw: bytes) -> Iterator[bytes]:
    """The whole reading lines in one member's contents."""
    for line in raw.split(b"\n"):
        if line.endswith(b"}") and _t(line) is not None:
            yield line


def _lines(path: Path) -> list[bytes]:
    """A day's readings in order; a torn member loses that reading alone."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    return [line for _, _, raw in _members(data) for line in _good(raw)]


def _t(line: bytes) -> int | None:
    # every line starts {"t":<unix seconds>, so the time is read without parsing the whole reading
    head = line[:24]
    if not head.startswith(b'{"t":'):
        return None
    try:
        return int(head[5:head.index(b",")])
    except ValueError:
        return None


def _stamp(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _day(path: Path) -> list[tuple[int, bytes]]:
    """One day file's readings as (time, the gzip member holding it). Kept for the last CACHE_DAYS
    files read: a finished day never changes, and today's file is read again whenever its size or
    time has changed (the collector appends to it every five minutes)."""
    stamp = _stamp(path)
    if stamp is None:
        return []
    with _lock:
        hit = _days.get(path)
        if hit is not None and hit[0] == stamp:
            _days.move_to_end(path)
            return hit[1]
    try:
        with path.open("rb") as f:
            data = f.read(stamp[1])  # what the stamp saw: a member appended meanwhile changes the stamp
    except FileNotFoundError:  # pruned since the stat
        return []
    rows = []
    for start, end, raw in _members(data):
        member = data[start:end]
        rows += [(x, member) for line in _good(raw) if (x := _t(line)) is not None]
    with _lock:
        _days[path] = (stamp, rows)
        _days.move_to_end(path)
        while len(_days) > CACHE_DAYS:
            _days.popitem(last=False)
    return rows


def _load(hit: tuple[int, bytes] | None) -> dict | None:
    if hit is None:
        return None
    x, member = hit
    return next((json.loads(line) for line in _good(gzip.decompress(member)) if _t(line) == x), None)


def around(directory: Path, t: int, max_gap_s: int) -> tuple[dict | None, dict | None]:
    """(the last reading at or before ``t``, the first after it), each only when within ``max_gap_s``
    of ``t``. Only the day files that can hold such a reading are read: one, or two when ``t`` is
    within ``max_gap_s`` of midnight UTC (30 Nov 2026: three whole days were decompressed per call)."""
    before = after = None
    for name in sorted({_name(t - max_gap_s), _name(t + max_gap_s)}):
        for x, member in _day(directory / name):
            if abs(x - t) > max_gap_s:
                continue
            if x <= t and (before is None or x > before[0]):
                before = (x, member)
            elif x > t and (after is None or x < after[0]):
                after = (x, member)
    return repairs.reading(_load(before)), repairs.reading(_load(after))


def first(directory: Path) -> int | None:
    """The time of the earliest reading kept, or None when there is none. Reads members of the oldest
    file only until the first whole one (a torn first member does not hide the rest), and remembers
    the answer until that file changes or is pruned."""
    for p in sorted(directory.glob("*.jsonl.gz")):
        stamp = _stamp(p)
        if stamp is None:
            continue
        with _lock:
            hit = _firsts.get(p)
        if hit is not None and hit[0] == stamp:
            x = hit[1]
        else:
            try:
                with p.open("rb") as f:
                    data = f.read(stamp[1])
            except FileNotFoundError:  # pruned since the listing
                continue
            x = next((_t(line) for _, _, raw in _members(data) for line in _good(raw)), None)
            with _lock:
                if len(_firsts) >= 8:  # an oldest file per archive directory: one in production
                    _firsts.clear()
                _firsts[p] = (stamp, x)
        if x is not None:
            return x
    return None
