"""Quote check: what our pool math says an AMM returns, against what the venue's own quote engine says,
at the same minute. Every hour (canton-venues-quotecheck.timer): Cantex's fees move 25% within an hour.

- Tradecraft quotes without a key (``/quoteForFixedInput``).
- Cantex quotes through its SDK with our account's keys (CANTEX_OPERATOR_KEY, CANTEX_TRADING_KEY from
  the server's .env; quote calls only, nothing is traded). Its quote also names the network fee of each
  pair, the same at any size and both ways: those fees go to ``<state>/quote_check.json``, which the
  collector reads (``model.PAIR_FEE_CC``). Without the keys Cantex is reported unchecked.
- OneSwap quotes with our SDK key (ONESWAP_SDK_KEY; quote calls only). It carves its network fee from
  the input (the same at any size, different by direction), so its output is our formula on the input
  less that fee; the fee per pair and direction goes to the collector too.
- Pool Party publishes no quote: unchecked, and said so. Temple, Rocky and Kora are order books: the
  book we walk is the venue's own data.

Each CC pool holding $20K or more is asked at $100, $1K and $10K, both ways, and priced by our formula
(``model.FORMULAS``) on reserves read the same minute. A gap over ``GAP_BP`` reads the pool again: the
venue may have quoted the state after a trade that landed between our read and its quote, and our math on
that state agreeing is a match (the row says ``pool_moved``). Otherwise the trade is asked again once on
the new state, read once more after; a gap that holds is a failure. A venue that fails to answer is
asked again once, ``RETRY_AFTER_S`` later (Cantex's 429 outlasted its SDK's own 1 s and 2 s retries
twice on 15-16.10, Tradecraft answered 503 once). Written: ``api/v1/quotecheck.json`` (public: when,
what was checked, every gap) and the fees for the collector.

Telegram to the owner (the pair contact.py and crosscheck.py use), once per incident: the same trade
off ``REPEATS`` checks in a row (a price on the site may be off: open a session), or the venue's quote
engine not answering ``DOWN_REPEATS`` checks in a row, a day (nothing to do: the site prices its pools
from their reserves as before; founder 10.11: a minor trouble is told once, after a day); and once
more when it agrees again (``<state>/quotecheck_alerts.json`` keeps the count). On 1 Dec 2026 OneSwap's
quote engine refused every pool from 17:20 UTC ("network fee unavailable: measured swap traffic is
required") and the message after two checks said our math and its quotes disagree: they had not met. A single failed check is in the public record and the channel's gate, not in a
message: of 19 checks from 15.10 14:20 to 16.10 08:20 UTC, five failed, each told hourly: two Cantex
429s and a Tradecraft 503 (what the second ask is for) and two Cantex gaps of 1.2 and 1.7 bp on 2 of
72 trades. Size alone is no sign: on 16.10 08:49 cETH->CC $100 was 31.6 bp off and agreed to the
digit minutes later, the pool having traded; a wrong formula or fee holds on the next check.

    python quotecheck.py --api /var/www/canton-venues/api/v1 --state /var/www/canton-venues-state
    python quotecheck.py ... --dry-run      # print, write nothing, send nothing
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import re
import statistics
import time
from decimal import Decimal
from pathlib import Path

import model as m
from crosscheck import send

from cantonvenues import CantexPublicData, TradecraftAdapter

log = logging.getLogger("quotecheck")

SIZES_USD = (100, 1_000, 10_000)
MIN_POOL_USD = 20_000   # a pool this deep or more is checked (twice its CC side)
V7_SHARES = (Decimal("0.001"), Decimal("0.01"), Decimal("0.1"))  # of what a V7 pool holds (``_tradecraft_v7``)
GAP_BP = Decimal(1)     # ours and the venue's agree to the last digit when the math is the same
MAX_POOLS = 12          # per venue, the deepest first
REPEATS = 2             # the same trade off its venue's quote this many checks in a row is told
DOWN_REPEATS = 24       # a venue's quote engine not answering this many hourly checks in a row (a day)
RETRY_AFTER_S = 60      # a venue that did not answer is asked again this long after
ALERTS = "quotecheck_alerts.json"
NO_KEYS = "no Cantex keys on this machine"
NO_ONESWAP_KEY = "no OneSwap SDK key on this machine"
ONESWAP = "https://api.oneswap.cc/swapv2"
UNCHECKED = {"poolparty": "it publishes no quote",
             "supanova": "it quotes only to a signed-in wallet",
             "cardiv": "we read its volume alone, no price of it to check",
             "temple": "an order book: the book we walk is its own",
             "rocky": "an order book: the book we walk is its own",
             "kora": "an order book: the book we walk is its own",
             "edel": "an order book: the book we walk is its own"}


NAMES = {"tradecraft": "Tradecraft", "tradecraft_v7": "Tradecraft V7", "cantex": "Cantex", "oneswap": "OneSwap"}


def _no_page(said: str) -> str:
    """An error page's markup is not a reason: the text before it stands, or "a web page"."""
    text = re.split(r"<!doctype|<html", said, maxsplit=1, flags=re.IGNORECASE)
    return said if len(text) == 1 else text[0].strip().rstrip(":").rstrip() or "a web page"


def _why(exc: BaseException) -> str:
    """Why a venue was not checked, in the venue's own words where it gave any: an HTTP error names the
    status, the path and the error the venue's body carries, not httpx's boilerplate with its link."""
    resp = getattr(exc, "response", None)
    if resp is not None and isinstance(getattr(resp, "status_code", None), int):
        try:
            body = resp.json()
            said = body.get("error") or body.get("message") if isinstance(body, dict) else None
        except ValueError:
            said = None
        said = _no_page(str(said or resp.text.strip() or resp.reason_phrase))
        try:
            where = f" on {resp.request.url.path}"
        except RuntimeError:  # a response built without its request
            where = ""
        return f"HTTP {resp.status_code}{where}: {said}"[:200]
    return f"{type(exc).__name__}: {exc}"[:200]


def _gap_bp(ours: Decimal, theirs: Decimal) -> float | None:
    return float((ours / theirs - 1) * 10_000) if theirs > 0 else None


async def _tradecraft(cc_usd: Decimal) -> list[dict]:
    a = TradecraftAdapter()
    await a.connect()
    try:
        async def read():
            out = {}
            for st in await a.pool_states():
                if m.CC not in (st.token_a, st.token_b):
                    continue
                tok = st.token_b if st.token_a == m.CC else st.token_a
                cc_res, tok_res = st.reserves_for(m.CC, tok)
                if 2 * cc_res * cc_usd >= MIN_POOL_USD and tok_res > 0:
                    out[tok] = (cc_res, tok_res, st.total_fee)
            return out

        async def quote(tok, sell_cc, amount):
            q = await a.quote_symbols(amount, m.CC if sell_cc else tok, tok if sell_cc else m.CC)
            return q.returned_amount, None
        return await _check("tradecraft", read, quote, "tradecraft", cc_usd)
    finally:
        await a.close()


async def _tradecraft_v7() -> list[dict]:
    """Tradecraft's V7 pools against its V7 quotes, each asked both ways at 0.1%, 1% and 10% of what it
    holds of the token bought: these pools pair tokens other than CC, whose dollar price this check does
    not read. ``size_usd`` is None. A gap is asked again on the pool read again, as in ``_check``."""
    from cantonvenues.core.models import to_decimal
    from cantonvenues.venues.tradecraft_v7 import TradecraftV7
    a = TradecraftAdapter()
    await a.connect()
    try:
        v7 = TradecraftV7(a)
        pools, unread = await v7.pools()
        if unread:
            raise ValueError(f"{len(unread)} V7 pools would not read")
        rows = []
        for pool in pools:
            for a_in in (True, False):
                sell, buy = (pool.a.id, pool.b.id) if a_in else (pool.b.id, pool.a.id)
                for share in V7_SHARES:
                    # the pool's other side at its price: an amount it can take, whatever its ranges
                    held = pool.holdings[1] / pool.mid if a_in else pool.holdings[0] * pool.mid
                    amount = (held * share).quantize(Decimal("1e-10"))
                    if amount <= 0:
                        continue
                    theirs = to_decimal((await v7.quote(sell, buy, amount))["credit"])
                    ours, moved = pool.fill(a_in, amount)[1], False
                    gap = _gap_bp(ours, theirs)
                    if gap is None or abs(gap) > GAP_BP:
                        now = {p.pool_id: p for p in (await v7.pools())[0]}.get(pool.pool_id)
                        if now is not None:
                            theirs = to_decimal((await v7.quote(sell, buy, amount))["credit"])
                            ours, moved = now.fill(a_in, amount)[1], now != pool
                            gap, pool = _gap_bp(ours, theirs), now
                    name = [m.CC if x == "Amulet" else x for x in (sell, buy)]
                    rows.append({"venue": "tradecraft_v7", "trade": f"{name[0]}->{name[1]} V7", "size_usd": None,
                                 "share": float(share), "amount_in": float(amount), "ours": float(ours), "venue_quote": float(theirs),
                                 "gap_bp": None if gap is None else round(gap, 4),
                                 **({"pool_moved": True} if moved else {}),
                                 "ok": gap is not None and abs(gap) <= GAP_BP})
        return rows
    finally:
        await a.close()


async def _cantex(cc_usd: Decimal) -> tuple[list[dict], dict[str, Decimal]]:
    from cantonvenues.venues.cantex import CantexAdapter
    pub = CantexPublicData()
    await pub.connect()
    a = CantexAdapter()
    await a.connect()
    fees: dict[str, Decimal] = {}
    inst: dict[str, tuple] = {}
    try:
        async def read():
            states = await pub.pool_states()
            cc = next(s.token_a if s.symbol_a == m.CC else s.token_b for s in states if m.CC in (s.symbol_a, s.symbol_b))
            out = {}
            for s in states:  # the deepest pool per token, as the collector quotes it
                if cc not in (s.token_a, s.token_b):
                    continue
                cc_is_a = s.token_a == cc
                tok_inst, tok = (s.token_b, s.symbol_b) if cc_is_a else (s.token_a, s.symbol_a)
                cc_res, tok_res = (s.reserve_a, s.reserve_b) if cc_is_a else (s.reserve_b, s.reserve_a)
                if tok_res <= 0 or (tok in out and out[tok][0] >= cc_res):
                    continue
                inst[tok] = (cc, tok_inst)
                out[tok] = (cc_res, tok_res, s.fee)
            # the network fee of every CC pair, deep or not (a pair without one takes the venue's point)
            for tok, (cc_res, _, _) in out.items():
                if tok not in fees:
                    try:
                        q = await a.quote(Decimal(100) / cc_usd, *inst[tok])
                        if q.network_fee is not None and q.network_fee_instrument.id == "Amulet":
                            fees[tok] = q.network_fee
                    except Exception as exc:  # noqa: BLE001
                        log.warning("cantex fee %s: %r", tok, exc)
            return {t: v for t, v in out.items() if 2 * v[0] * cc_usd >= MIN_POOL_USD}

        async def quote(tok, sell_cc, amount):
            cc, ti = inst[tok]
            q = await a.quote(amount, cc if sell_cc else ti, ti if sell_cc else cc)
            return q.returned_amount, q.network_fee
        rows = await _check("cantex", read, quote, "cantex", cc_usd)
        return rows, fees
    finally:
        await a.close()
        await pub.close()


async def _oneswap(cc_usd: Decimal, key: str) -> list[dict]:
    import httpx

    from cantonvenues.core.models import to_decimal
    meta: dict[str, tuple[str, bool]] = {}
    async with httpx.AsyncClient(timeout=20.0, headers={"User-Agent": "canton-venues-quotecheck/1"}) as http:
        async def read():
            r = await http.get(f"{ONESWAP}/api/rt/pools")
            r.raise_for_status()
            out = {}
            for p in r.json():
                if not p.get("visible", True) or not p.get("swapsEnabled", True):
                    continue
                is_cc = [a.get("id") == "Amulet" and str(a.get("admin", "")).startswith("DSO::")
                         for a in (p["assetX"], p["assetY"])]
                if not any(is_cc):
                    continue
                acct = p.get("accounting") or {}
                try:
                    rx, ry = to_decimal(acct.get("reserveX", p["reserveX"])), to_decimal(acct.get("reserveY", p["reserveY"]))
                    fee = to_decimal(p["feeBps"]) / 10_000
                except ArithmeticError:
                    continue
                cc_x = is_cc[0]
                cc_res, tok_res = (rx, ry) if cc_x else (ry, rx)
                tok = (p["assetY"] if cc_x else p["assetX"])["symbol"]
                if tok_res <= 0 or cc_res <= 0 or (tok in out and out[tok][0] >= cc_res):
                    continue
                meta[tok] = (p["id"], cc_x)
                out[tok] = (cc_res, tok_res, fee)
            return {t: v for t, v in out.items() if 2 * v[0] * cc_usd >= MIN_POOL_USD}

        async def quote(tok, sell_cc, amount):
            pid, cc_x = meta[tok]
            r = await http.post(f"{ONESWAP}/api/rt/pool/{pid}/quote", headers={"x-sdk-key": key},
                                json={"amountIn": float(amount), "xToY": sell_cc == cc_x})
            r.raise_for_status()
            q = r.json()
            return to_decimal(q["amountOut"]), to_decimal(q.get("networkFeeIn") or 0)
        return await _check("oneswap", read, quote, "cp", cc_usd, fee_from_input=True)


async def _check(venue: str, read, quote, formula: str, cc_usd: Decimal,
                 fee_from_input: bool = False) -> list[dict]:
    """Every deep pool at every size both ways; a gap is asked again once on reserves read again.
    ``fee_from_input``: the venue takes its network fee out of the input (OneSwap), so our formula is
    priced on the input less the fee its quote names, and the fee is recorded in CC by direction."""
    pools = await read()
    rows = []
    for tok in sorted(pools, key=lambda t: -pools[t][0])[:MAX_POOLS]:
        for size in SIZES_USD:
            for sell_cc in (True, False):
                row = None
                for _attempt in range(2):
                    cc_res, tok_res, fee = pools[tok]
                    amount = Decimal(size) / cc_usd * (Decimal(1) if sell_cc else tok_res / cc_res)
                    theirs, net_fee = await quote(tok, sell_cc, amount)
                    priced = amount - net_fee if fee_from_input and net_fee is not None else amount
                    ours = m.FORMULAS[formula](cc_res, tok_res, fee)(sell_cc, priced)
                    if fee_from_input and net_fee is not None:  # the fee in CC, input units at the pool mid
                        net_fee = net_fee if sell_cc else net_fee * cc_res / tok_res
                    gap = _gap_bp(ours, theirs)
                    moved = False
                    if gap is None or abs(gap) > GAP_BP:
                        # The pool may have traded between our read and the quote: read it again. The venue
                        # quoted one state of it, the one before or the one after; our math on the state
                        # after agreeing with its quote is a match. On 16 Dec 2026 Cantex's HECTO and
                        # NEOPRIME pools traded every few seconds: 6 of 72 trades 2-2.5 bp off a check,
                        # a different six each time, and one held two checks running and was told.
                        pools = await read()
                        if tok in pools:
                            ours_after = m.FORMULAS[formula](*pools[tok])(sell_cc, priced)
                            after = _gap_bp(ours_after, theirs)
                            if after is not None and abs(after) <= GAP_BP:
                                ours, gap, moved = ours_after, after, True
                    row = {"venue": venue, "trade": f"CC->{tok}" if sell_cc else f"{tok}->CC", "size_usd": size,
                           "amount_in": float(amount), "ours": float(ours), "venue_quote": float(theirs),
                           "gap_bp": None if gap is None else round(gap, 4),
                           **({"network_fee_cc": float(net_fee)} if net_fee is not None else {}),
                           **({"pool_moved": True} if moved else {})}
                    if (gap is not None and abs(gap) <= GAP_BP) or tok not in pools:
                        break
                row["ok"] = row["gap_bp"] is not None and abs(row["gap_bp"]) <= float(GAP_BP)
                rows.append(row)
    return rows


def oneswap_fees(rows: list[dict]) -> dict[str, Decimal]:
    """OneSwap's network fee in CC per pair and direction ("CC>USDCX", "USDCX>CC"), the median of its
    quotes (the same at any size)."""
    by: dict[str, list[float]] = {}
    for r in rows:
        if r["venue"] == "oneswap" and r.get("network_fee_cc") is not None:
            a, _, b = r["trade"].partition("->")
            by.setdefault(f"{m.key(a)}>{m.key(b)}", []).append(r["network_fee_cc"])
    return {k: Decimal(str(round(statistics.median(v), 6))) for k, v in by.items()}


def summarise(rows: list[dict], failed: dict[str, str], fees: dict[str, Decimal], now: int,
              os_fees: dict[str, Decimal] | None = None) -> dict:
    venues = {}
    for v in ("tradecraft", "tradecraft_v7", "cantex", "oneswap"):
        vr = [r for r in rows if r["venue"] == v]
        if v in failed:
            venues[v] = {"status": "not checked", "why": failed[v]}
        elif vr:
            gaps = [abs(r["gap_bp"]) for r in vr if r["gap_bp"] is not None]
            venues[v] = {"status": "ok" if all(r["ok"] for r in vr) else "gap", "checked": len(vr),
                         "agree": sum(r["ok"] for r in vr), "max_gap_bp": round(max(gaps), 4) if gaps else None,
                         "median_gap_bp": round(statistics.median(gaps), 4) if gaps else None}
    if fees:
        venues.setdefault("cantex", {})["network_fee_cc"] = {f"CC/{t}": float(f) for t, f in sorted(fees.items())}
    if os_fees:
        venues.setdefault("oneswap", {})["network_fee_cc"] = {k: float(f) for k, f in sorted(os_fees.items())}
    for v, why in UNCHECKED.items():
        venues[v] = {"status": "not checked", "why": why}
    return {"t": now, "gap_bp_limit": float(GAP_BP), "sizes_usd": list(SIZES_USD), "min_pool_usd": MIN_POOL_USD,
            "venues": venues, "rows": rows}


def _said(r: dict) -> str:
    """A checked trade in words; a V7 pool's is a share of the pool, so its amount says the size."""
    return f"{r['trade']} ${r['size_usd']:,}" if r["size_usd"] is not None else f"{r['trade']} {r['amount_in']:.6g}"


def _failure(v: str, s: dict, rows: list[dict]) -> str | None:
    """What failed for venue ``v`` in one check; None when it passed or is unchecked by setup."""
    if s.get("status") == "gap":
        bad = [r for r in rows if r["venue"] == v and not r["ok"]]
        return (f"{v}: {len(bad)} of {s['checked']} trades off the venue's own quote, largest "
                f"{s['max_gap_bp']:.1f} bp (" + html.escape(", ".join(_said(r)
                                                                    for r in bad[:4])) + ")")
    if s.get("status") == "not checked" and s.get("why") not in (NO_KEYS, NO_ONESWAP_KEY):  # by setup
        return f"{v}: not checked ({html.escape(s.get('why', ''))})"
    return None


def _trade(r: dict) -> str:
    return f"{r['venue']}|{r['trade']}|{r['size_usd'] if r['size_usd'] is not None else r.get('share')}"


def alerts(record: dict, prev: dict) -> tuple[str | None, dict]:
    """The owner's message for this check (None: nothing to tell) and the count for the next one.
    ``prev`` is the last check's: {"streak": {venue: checks in a row it did not answer}, "trades":
    {"venue|trade|size": checks in a row that trade was off}, "told": [venue, ...]}.
    A venue is told once per incident: when it does not answer ``REPEATS`` checks in a row, or when the
    SAME trade is off its quote ``REPEATS`` checks in a row; and once more when it agrees again.
    Until 2026-11-10 any gap on two checks in a row was told: over 3-10 Nov Cantex had one or two of 72
    trades off on 14 of 168 checks, a different trade each time and gone by the next check, and the
    owner got "off" and "agrees again" pairs with nothing to do about them."""
    streak, told = dict(prev.get("streak") or {}), set(prev.get("told") or [])
    before = prev.get("trades") or {}
    trades = {_trade(r): before.get(_trade(r), 0) + 1 for r in record["rows"] if not r["ok"]}
    lines, gaps, downs = [], False, False
    for v, s in record["venues"].items():
        if v in UNCHECKED:
            continue
        down = _failure(v, s, record["rows"]) if s.get("status") == "not checked" else None
        streak[v] = streak.get(v, 0) + 1 if down else 0
        held = [r for r in record["rows"] if r["venue"] == v and not r["ok"] and trades[_trade(r)] >= REPEATS]
        if v not in told and down and streak[v] >= DOWN_REPEATS:
            code = re.search(r"\b[45]\d\d\b", s.get("why") or "")
            lines.append(f"{NAMES.get(v, v)} has not quoted us a price on {streak[v]} hourly checks in a row"
                         + (f" (its error: {code[0]})" if code else "") + ".")
            told.add(v)
            downs = True
        elif v not in told and held:
            worst = max(abs(r["gap_bp"]) for r in held if r["gap_bp"] is not None) if any(
                r["gap_bp"] is not None for r in held) else 0.0
            lines.append(f"{NAMES.get(v, v)}: {len(held)} of {s['checked']} trades off the venue's own quote {REPEATS} checks "
                         f"in a row, largest {worst:.1f} bp ("
                         + html.escape(", ".join(_said(r) for r in held[:4])) + ")")
            told.add(v)
            gaps = True
        elif v in told and s.get("status") == "ok":
            told.discard(v)
            lines.append(f"{NAMES.get(v, v)}: agrees again, {s['agree']} of {s['checked']} trades")
    text = "<b>cantonvenues.com quote check</b>\n" + "\n".join(lines) if lines else None
    if gaps:
        text += ("\nOur pool math and the venue's quote engine disagree: a price on the site may be off. "
                 "What to do: open a Canton session so it gets looked at.")
    if downs:
        text += ("\nWe use those quotes only to check our own prices, so for now they go unchecked there. The site "
                 "still prices its pools from their reserves, and a pool that stops trading drops out on its own. "
                 "Nothing for you to do: one message when it answers again.")
    return text, {"streak": streak, "trades": trades, "told": sorted(told)}


async def _twice(venue: str, ask):
    """``ask()``, and once more ``RETRY_AFTER_S`` later when it fails (a 429, a 503, a timeout)."""
    try:
        return await ask()
    except Exception as exc:  # noqa: BLE001
        log.warning("%s: %s; asking again in %d s", venue, _why(exc), RETRY_AFTER_S)
    await asyncio.sleep(RETRY_AFTER_S)
    return await ask()


async def run(api: Path, state: Path, dry: bool) -> dict:
    cc_usd = Decimal(str(json.loads((api / "summary.json").read_text())["cc_usd"]))
    rows, failed, fees = [], {}, {}
    try:
        rows += await _twice("tradecraft", lambda: _tradecraft(cc_usd))
    except Exception as exc:  # noqa: BLE001
        failed["tradecraft"] = _why(exc)
    try:  # its V7 pools, on their own: their quotes failing says nothing about the V4 pools
        rows += await _twice("tradecraft_v7", _tradecraft_v7)
    except Exception as exc:  # noqa: BLE001
        failed["tradecraft_v7"] = _why(exc)
    if os.getenv("CANTEX_OPERATOR_KEY"):
        try:
            got, fees = await _twice("cantex", lambda: _cantex(cc_usd))
            rows += got
        except Exception as exc:  # noqa: BLE001
            failed["cantex"] = _why(exc)
    else:
        failed["cantex"] = NO_KEYS
    os_fees: dict[str, Decimal] = {}
    if key := os.getenv("ONESWAP_SDK_KEY"):
        try:
            got = await _twice("oneswap", lambda: _oneswap(cc_usd, key))
            rows += got
            os_fees = oneswap_fees(got)
        except Exception as exc:  # noqa: BLE001
            failed["oneswap"] = _why(exc)
    else:
        failed["oneswap"] = NO_ONESWAP_KEY
    now = int(time.time())
    record = summarise(rows, failed, fees, now, os_fees)
    for v, s in record["venues"].items():
        log.info("%-10s %s", v, json.dumps({k: x for k, x in s.items() if k != "network_fee_cc"}))
    if fees:
        log.info("cantex network fee per pair (CC): %s", {t: float(f) for t, f in sorted(fees.items())})
    if dry:
        return record
    from collect import load_json, write_json
    write_json(api / "quotecheck.json", record)
    if fees or os_fees:
        write_json(state / "quote_check.json", {"t": now, "cantex_fee_cc": {t: str(f) for t, f in fees.items()},
                                                "oneswap_fee_cc": {k: str(f) for k, f in os_fees.items()}})
    text, count = alerts(record, load_json(state / ALERTS, {}))
    write_json(state / ALERTS, count)
    if text is not None:
        send(text)
    return record


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--api", type=Path, required=True, help="the site's api/v1 directory")
    ap.add_argument("--state", type=Path, required=True, help="records off the web root (the collector's)")
    ap.add_argument("--dry-run", action="store_true", help="print, write nothing, send nothing")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run(args.api, args.state, args.dry_run))


if __name__ == "__main__":
    main()
