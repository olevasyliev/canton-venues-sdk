"""Outside check: tell the owner when the box behind cantonvenues.com can no longer tell him anything itself.

The watchdog (watchdog.py) runs on the box every ten minutes and tells the owner when the site stops
refreshing or the box is in trouble. If the box itself dies, the watchdog dies with it and nobody is told.
This runs somewhere else, on GitHub's machines every 30 minutes (.github/workflows/outside-check.yml), and
reads one file: ``api/v1/alive.json``, which the watchdog stamps with its time at the end of every run.

- stamped under 30 min ago (``SILENT_S``, three missed runs): the box and its watchdog are alive and speak
  for themselves; nothing is sent. A stale site on a live box is the watchdog's to tell, never repeated here;
- older, or the file cannot be read on three tries half a minute apart: ONE message to the owner's chat;
  while it lasts a reminder every six hours (``REMIND_S``); one message when the stamp is fresh again.

The bot and chat are the watchdog's pair, TELEGRAM_BOT_TOKEN and CONTACT_CHAT_ID, as repository secrets. What
was last sent is kept between runs in the workflow's cache (``--state``): a lost cache only means a silence
already told is told once more. A message that cannot be delivered fails the run, so GitHub mails the
owner instead (its failure notices go to whoever last changed the cron line in the workflow file).

GitHub's documented limits (events-that-trigger-workflows, "schedule", read 2 Dec 2026): scheduled runs can
be late or dropped under load, worst at the start of the hour, so the cron line avoids :00; and in a public
repository scheduled workflows are turned off after 60 days without repository activity.

    python outside_check.py --state .outside-check/state.json
    python outside_check.py --state ... --dry-run    # print the message, send nothing, keep the state
    python outside_check.py --test                   # one test message to the owner's chat, nothing else
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import tgapi

log = logging.getLogger("outside_check")

URL = "https://cantonvenues.com/api/v1/alive.json"
SILENT_S = 30 * 60      # the watchdog stamps every ten minutes: three missed runs
REMIND_S = 6 * 3600     # while still silent, one reminder per six hours (the watchdog's own cadence)
TRIES, PAUSE_S = 3, 30  # a site that does not answer is asked again before it counts
ACT = "\nWhat to do: open a Canton session so it gets looked at."


def _when(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%d %b %H:%M UTC").lstrip("0")


def _ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f} h"


def fetch(url: str = URL, tries: int = TRIES, pause: float = PAUSE_S,
          sleep: Callable[[float], None] = time.sleep) -> tuple[float | None, str | None]:
    """The watchdog's last stamp (unix seconds), or None and why it could not be read."""
    error = None
    for attempt in range(tries):
        if attempt:
            sleep(pause)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "canton-venues-outside-check"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                t = json.loads(resp.read()).get("t")
            if isinstance(t, (int, float)):
                return float(t), None
            error = "no time in it"
        except Exception as exc:  # noqa: BLE001  (any failure to read counts the same)
            error = str(exc)[:200] or type(exc).__name__
    return None, error


def check(t: float | None, error: str | None, state: dict, now_s: float) -> tuple[str | None, dict]:
    """The message to send (None for none) and the state to keep."""
    if t is not None and now_s - t <= SILENT_S:
        if not state.get("alerted"):
            return None, {}
        since = state.get("last_t") or state.get("since", t)
        return (f"<b>cantonvenues.com's box speaks again</b>\nIts watchdog ran at {_when(t)}, after "
                f"{_ago(t - since)} of silence (since {_when(since)}). Anything still wrong on the site, "
                f"the watchdog tells you itself."), {}
    alerted = state.get("alerted")
    if alerted and now_s - alerted < REMIND_S:
        return None, state
    last = t if t is not None else state.get("last_t")
    lines = [f"<b>cantonvenues.com's box is {'still ' if alerted else ''}silent</b>"]
    if t is None:
        lines.append(f"Its watchdog's stamp could not be read: {html.escape(error or 'no answer')}.")
    if last:
        lines.append(f"The watchdog last ran {_when(last)}, {_ago(now_s - last)} ago.")
    lines.append("The box cannot tell you anything itself while this lasts.")
    return "\n".join(lines) + ACT, {"alerted": now_s, "since": state.get("since", now_s), "last_t": last}


def send(text: str) -> bool:
    """One message from the site's bot to the owner's chat; False when not configured or it fails."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("CONTACT_CHAT_ID")
    if not (token and chat):
        log.warning("telegram: TELEGRAM_BOT_TOKEN or CONTACT_CHAT_ID not set; message not sent")
        return False
    try:
        return tgapi.call(token, "sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                                 "disable_web_page_preview": "true"}, timeout=15) == 200
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram: %s", type(exc).__name__)
        return False


def run(state_path: Path, now: datetime | None = None,
        get: Callable[[], tuple[float | None, str | None]] = fetch,
        deliver: Callable[[str], bool] = send) -> bool:
    """One check: at most one message, the state kept for the next run. False when a message was due and
    could not be delivered (the old state is kept, so the next run tries again)."""
    now = now or datetime.now(UTC)
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    t, error = get()
    text, new_state = check(t, error, state, now.timestamp())
    ok = True
    if text is None:
        log.info("nothing to send: %s", f"watchdog ran {_when(t)}" if t is not None and not new_state
                 else "silent, already told")
    elif deliver(text):
        log.info("sent: %s", text.splitlines()[0])
    else:
        log.warning("not sent, will retry next run: %s", text.splitlines()[0])
        new_state, ok = state, False
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(new_state))  # always written: the workflow caches the file
    return ok


TEST = ("<b>Outside check: test</b>\nThis is the check that tells you when cantonvenues.com's box goes silent "
        "and cannot tell you itself. It reached you; nothing to do.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state", type=Path, default=Path(".outside-check/state.json"),
                    help="what was last sent, kept between runs")
    ap.add_argument("--url", default=URL, help="the watchdog's stamp")
    ap.add_argument("--dry-run", action="store_true", help="print the message, send nothing, keep the state")
    ap.add_argument("--test", action="store_true", help="send one test message, check nothing")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.test:
        sys.exit(0 if send(TEST) else 1)
    if args.dry_run:
        try:
            state = json.loads(args.state.read_text())
        except (OSError, ValueError):
            state = {}
        t, error = fetch(args.url)
        text, _ = check(t, error, state if isinstance(state, dict) else {}, time.time())
        print(text if text is not None else "nothing to send; " + (f"watchdog ran {_when(t)}" if t is not None
                                                                     else "silent, already told"))
        return
    sys.exit(0 if run(args.state, get=lambda: fetch(args.url)) else 1)


if __name__ == "__main__":
    main()
