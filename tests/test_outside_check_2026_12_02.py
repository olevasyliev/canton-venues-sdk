"""The outside check: the box's watchdog stamps alive.json every run; when the stamp goes old (or cannot be read)
the owner is told once, reminded every six hours, and told when it is fresh again. The watchdog writes the stamp."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import outside_check as oc
import watchdog as wd

NOW = datetime(2026, 12, 2, 20, 7, tzinfo=UTC)
T = NOW.timestamp()


def test_a_fresh_stamp_sends_nothing_and_keeps_no_state():
    assert oc.check(T - 12 * 60, None, {}, T) == (None, {})


def test_an_old_stamp_is_told_once_with_when_the_watchdog_last_ran():
    text, state = oc.check(T - 45 * 60, None, {}, T)
    assert "box is silent" in text and "45 min ago" in text and "open a Canton session" in text
    assert state == {"alerted": T, "since": T, "last_t": T - 45 * 60}
    # the next run, half an hour later: already told, nothing new
    assert oc.check(T - 45 * 60, None, state, T + 1800) == (None, state)


def test_a_site_that_does_not_answer_says_why_and_keeps_the_last_stamp_it_saw():
    _, state = oc.check(T - 45 * 60, None, {}, T)
    later = T + 7 * 3600
    text, state2 = oc.check(None, "timed out", state, later)
    assert "still silent" in text and "could not be read: timed out" in text
    assert state2["last_t"] == T - 45 * 60 and state2["since"] == T and state2["alerted"] == later


def test_silent_for_six_hours_reminds_once():
    _, state = oc.check(None, "refused", {}, T)
    assert oc.check(None, "refused", state, T + 5.9 * 3600)[0] is None
    text, _ = oc.check(None, "refused", state, T + 6 * 3600)
    assert "still silent" in text


def test_fresh_again_after_a_message_says_how_long_and_clears():
    _, state = oc.check(T - 40 * 60, None, {}, T)
    back = T + 2 * 3600
    text, state2 = oc.check(back - 60, None, state, back)
    assert "speaks again" in text and "2.6 h of silence" in text and state2 == {}


def test_fresh_again_when_the_site_never_answered_counts_from_the_first_silent_run():
    _, state = oc.check(None, "refused", {}, T)
    text, _ = oc.check(T + 3000, None, state, T + 3060)
    assert "50 min of silence" in text


def test_run_keeps_state_and_retries_an_undelivered_message(tmp_path):
    path, sent = tmp_path / "s" / "state.json", []
    old = lambda: (T - 3600, None)  # noqa: E731

    assert oc.run(path, NOW, get=old, deliver=lambda t: False) is False
    assert json.loads(path.read_text()) == {}  # nothing kept: the next run tries again

    def deliver(text):
        sent.append(text)
        return True

    assert oc.run(path, NOW, get=old, deliver=deliver) is True
    assert oc.run(path, NOW + timedelta(minutes=30), get=old, deliver=deliver) is True
    assert len(sent) == 1 and json.loads(path.read_text())["alerted"] == T

    back = NOW + timedelta(minutes=60)
    oc.run(path, back, get=lambda: (back.timestamp() - 300, None), deliver=deliver)
    assert len(sent) == 2 and "speaks again" in sent[1] and json.loads(path.read_text()) == {}


def test_fetch_asks_again_before_a_silence_counts(monkeypatch):
    calls, pauses = [], []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"t": 1764705600}).encode()

    def urlopen(req, timeout):
        calls.append(req.full_url)
        if len(calls) < 3:
            raise OSError("connection refused")
        return Resp()

    monkeypatch.setattr(oc.urllib.request, "urlopen", urlopen)
    assert oc.fetch("https://x/alive.json", sleep=pauses.append) == (1764705600.0, None)
    assert len(calls) == 3 and pauses == [oc.PAUSE_S, oc.PAUSE_S]

    calls.clear()
    monkeypatch.setattr(oc.urllib.request, "urlopen",
                        lambda req, timeout: (_ for _ in ()).throw(OSError("connection refused")))
    t, error = oc.fetch("https://x/alive.json", sleep=lambda s: None)
    assert t is None and "connection refused" in error


def test_the_watchdog_stamps_alive_json_at_the_end_of_every_run(tmp_path):
    alive = tmp_path / "alive.json"
    fresh = lambda: ({"t": T - 60, "status": "ok"}, None)  # noqa: E731
    wd.run(tmp_path / "watchdog.json", NOW, get=fresh, deliver=lambda t: True, alive=alive)
    assert json.loads(alive.read_text()) == {"t": int(T)}
    # a stale site still stamps: the stamp says the watchdog runs, not that the site is fresh
    later = NOW + timedelta(minutes=10)
    wd.run(tmp_path / "watchdog.json", later, get=lambda: ({"t": T - 3600}, None), deliver=lambda t: True,
           alive=alive)
    assert json.loads(alive.read_text()) == {"t": int(later.timestamp())}


def test_a_stamp_that_cannot_be_written_does_not_stop_the_watchdog(tmp_path):
    wd.stamp(tmp_path / "missing-dir" / "alive.json", NOW)  # logs, does not raise
