"""Market archive and trade check after the 30 Nov 2026 audit: a torn gzip member loses that reading
alone (it raised zlib.error, which broke every check around that day for good), a check reads one or
two day files and keeps past days in memory as compressed members, bad sizes and times are a
CheckError instead of an HTTP 500, and venue_choice_bps compares the venues within one reading."""

from __future__ import annotations

import gzip
import json
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import market_archive  # noqa: E402
import trade_check  # noqa: E402
from test_trade_check_exit_volume import FEES, T0, TOKENS, _archive, _cp, _raw  # noqa: E402

DAY = 86400
MIDNIGHT = T0 - T0 % DAY  # 2026-10-27 00:00 UTC


def _snap(t: int) -> dict:
    return market_archive.reading(_raw(t), TOKENS, FEES)


def _old_member(snap: dict) -> bytes:
    """A member as record() wrote it until 30 Nov 2026 (gzip.open in append mode: its header names the
    file), so files already on the server are read the same way."""
    import io
    buf = io.BytesIO()
    with gzip.GzipFile(filename="2026-10-27.jsonl", mode="wb", fileobj=buf) as f:
        f.write((json.dumps(snap, separators=(",", ":")) + "\n").encode())
    return buf.getvalue()


def _times(lines: list[bytes]) -> list[int]:
    return [json.loads(x)["t"] for x in lines]


# --- 5. a torn member --------------------------------------------------------------------------------------

def test_a_torn_member_loses_that_reading_alone_at_every_cut_point(tmp_path):
    d = tmp_path / "market"
    d.mkdir()
    path = d / "2026-10-27.jsonl.gz"
    ts = [T0 + 300 * i for i in range(6)]
    members = [_old_member(_snap(t)) for t in ts]
    torn = members[2]
    kept = [t for i, t in enumerate(ts) if i != 2]
    for cut in range(1, len(torn)):  # every byte the crash could have stopped at
        path.write_bytes(b"".join(members[:2]) + torn[:cut] + b"".join(members[3:]))
        assert _times(market_archive._lines(path)) == kept, cut
        before, after = market_archive.around(d, T0 + 1000, 600)
        assert (before["t"], after["t"]) == (T0 + 900, T0 + 1200), cut


def test_a_torn_first_member_does_not_hide_the_start_of_the_record(tmp_path):
    d = tmp_path / "market"
    d.mkdir()
    first, second = _old_member(_snap(T0)), _old_member(_snap(T0 + 300))
    (d / "2026-10-27.jsonl.gz").write_bytes(first[: len(first) // 2] + second)
    assert market_archive.first(d) == T0 + 300
    assert market_archive.around(d, T0 + 300, 600)[0]["t"] == T0 + 300


def test_a_reading_appended_after_a_torn_one_is_found(tmp_path):
    d = _archive(tmp_path, [_raw(T0)])
    path = next(d.glob("*.jsonl.gz"))
    path.write_bytes(path.read_bytes() + gzip.compress(b'{"t":1793100300,"cc_usd"')[:-6])  # a crash mid-write
    market_archive.record(d, _snap(T0 + 600))  # the next tick appends after it
    assert _times(market_archive._lines(path)) == [T0, T0 + 600]
    assert market_archive.around(d, T0 + 590, 600)[1]["t"] == T0 + 600


def test_record_writes_one_whole_member_a_tick(tmp_path):
    d = _archive(tmp_path, [_raw(T0), _raw(T0 + 300)])
    data = next(d.glob("*.jsonl.gz")).read_bytes()
    assert [(s, e) for s, e, _ in market_archive._members(data)][-1][1] == len(data)
    assert _times(gzip.decompress(data).splitlines()) == [T0, T0 + 300]  # any gzip reader reads it


# --- 6. one or two day files a check, past days kept compressed ----------------------------------------------

def test_a_check_reads_only_the_day_files_that_can_hold_its_readings(tmp_path, monkeypatch):
    d = _archive(tmp_path, [_raw(t) for t in (T0 - DAY, MIDNIGHT - 300, MIDNIGHT + 300, T0, T0 + DAY)])
    decoded: list[int] = []
    real = market_archive._members

    def counting(data):
        decoded.append(len(data))
        return real(data)

    monkeypatch.setattr(market_archive, "_members", counting)
    market_archive._days.clear()
    assert market_archive.around(d, T0 + 100, 600)[0]["t"] == T0
    assert len(decoded) == 1  # the trade's own day only (three whole days were read before 30 Nov 2026)
    assert market_archive.around(d, T0 + 200, 600)[0]["t"] == T0
    assert len(decoded) == 1  # the day is kept between calls
    before, after = market_archive.around(d, MIDNIGHT + 60, 600)
    assert (before["t"], after["t"]) == (MIDNIGHT - 300, MIDNIGHT + 300) and len(decoded) == 2  # + yesterday
    market_archive.record(d, _snap(T0 + 300))  # the collector's next tick
    assert market_archive.around(d, T0 + 290, 600)[1]["t"] == T0 + 300 and len(decoded) == 3  # re-read once


def test_the_day_cache_is_bounded(tmp_path):
    d = _archive(tmp_path, [_raw(T0 + i * DAY) for i in range(-8, 1)])
    for i in range(-8, 1):
        assert market_archive.around(d, T0 + i * DAY, 600)[0]["t"] == T0 + i * DAY
    assert len(market_archive._days) <= market_archive.CACHE_DAYS
    # what is kept is each reading's compressed member, not the decompressed line
    rows = next(iter(market_archive._days.values()))[1]
    assert all(member[:2] == b"\x1f\x8b" for _, member in rows)


# --- 3. bad sizes and times in the trade check -------------------------------------------------------------

@pytest.mark.parametrize("amount_in, amount_out", [("NaN", 900), (float("nan"), 900), (float("inf"), 900),
                                                   ("1e999", 900), (10_000, "-1"), (10_000, 0)])
def test_a_size_that_is_not_a_finite_positive_number_is_refused(tmp_path, amount_in, amount_out):
    d = _archive(tmp_path, [_raw(T0)])
    with pytest.raises(trade_check.CheckError, match="finite positive"):
        trade_check.check(d, "CC", "USDCx", amount_in, amount_out, T0)


@pytest.mark.parametrize("when, says", [
    (10**15, "in the future"),
    ("1000000000000000", "in the future"),
    (float("inf"), "ISO"),
    (float("nan"), "ISO"),
    ("-99999999999999999", "the record starts 2026-10-27"),
    ("0001-01-01T00:00:00+14:00", "the record starts"),  # in UTC a year-0 date no calendar shows
    ("2²", "ISO"),
])
def test_a_time_outside_the_record_or_unreadable_is_a_check_error(tmp_path, when, says):
    d = _archive(tmp_path, [_raw(T0)])
    with pytest.raises(trade_check.CheckError, match=says):
        trade_check.check(d, "CC", "USDCx", 10_000, 900, when)


def test_an_empty_record_says_so_for_any_time(tmp_path):
    with pytest.raises(trade_check.CheckError, match="the record is empty"):
        trade_check.check(tmp_path / "market", "CC", "USDCx", 10_000, 900, -10**18)


# --- 7. venue choice within one reading ----------------------------------------------------------------------

def test_venue_choice_compares_the_best_venue_and_yours_within_each_reading(tmp_path):
    # oneswap (yours) is poorer at the second reading, tradecraft (the best) richer: before 30 Nov 2026
    # the first reading's best was set against the second reading's oneswap, a gap neither reading showed
    d = _archive(tmp_path, [_raw(T0), _raw(T0 + 300, usd_a="101000", usd_b="18000")])
    r = trade_check.check(d, "CC", "USDCx", 10_000, 900, T0 + 120, venue="oneswap")
    tc1 = _cp("1000000", "100000", D(10_000)) - D("0.10")
    os1 = _cp("200000", "20000", D(10_000)) - D("1.30")
    tc2 = _cp("1000000", "101000", D(10_000)) - D("0.10")
    os2 = _cp("200000", "18000", D(10_000)) - D("1.30")
    per_reading = [float((tc1 / os1 - 1) * 10_000), float((tc2 / os2 - 1) * 10_000)]
    assert r["your_venue"]["venue_choice_bps"] == pytest.approx(min(per_reading), abs=0.1)
    assert r["your_venue"]["venue_choice_bps"] < float((tc1 / os2 - 1) * 10_000) - 1000  # the old figure
    # the other fields keep their meaning: your venue's lower output, and the fill against it
    assert r["your_venue"]["after_network_fee"] == pytest.approx(float(os2), rel=1e-9)
    assert r["your_venue"]["fill_vs_your_venue_bps"] == pytest.approx(float((os2 / D(900) - 1) * 10_000), abs=0.1)
