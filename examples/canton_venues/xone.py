"""One post on X outside the weekly schedule: a video or a picture, its text, and an optional first reply (the
link: X charges more for a post that carries one). For announcements; a timer posts it later, e.g.

    systemd-run --on-calendar='2026-12-16 11:30:00 UTC' --unit=canton-venues-xone-claude --uid=canton-venues --gid=canton-venues \\
      --property=EnvironmentFile=/opt/canton-venues/.env \\
      --working-directory=/opt/canton-venues/current/examples/canton_venues \\
      /opt/canton-venues/.venv/bin/python xone.py --media /var/www/canton-venues/demo/<film>.mp4 --text '...' --reply '...'

It posts only while the autopilot would (XAUTO=live and no STOP file, xauto.mode_now) and only as the account its
keys belong to; anything else is held and the owner is told, with the text, in the site bot's chat. The owner also
gets the link once it is up, or the reason it is not.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import xauto
import xclient

KEYS = Path("/opt/canton-venues/x")
ACCOUNT = "CantonVenues"


def run(media: Path, text: str, reply: str | None, keys: Path = KEYS, account: str = ACCOUNT,
        client: xclient.XClient | None = None, owner: xauto.Owner | None = None) -> str:
    """What happened, one word: posted, replied-not, held, refused or unsure."""
    owner = owner or xauto.Owner()
    mode = xauto.mode_now(keys)
    if mode != "live":
        owner.say(f"X one-off held: the autopilot is {mode}, nothing posted. Text:\n\n{text}")
        return "held"
    x = client or xclient.XClient(keys / "token.json")
    try:
        if x.account.lower() != account.lower():
            owner.say(f"X one-off held: the keys are @{x.account}, not @{account}. Nothing posted.")
            return "held"
        kind = "video/mp4" if media.suffix.lower() == ".mp4" else "image/png"
        pid = x.post(text, media=x.upload(media.read_bytes(), kind))
    except xclient.Unsure as exc:
        owner.say(f"X one-off may be up, check @{account} before posting again: {exc}")
        return "unsure"
    except xclient.Refused as exc:
        owner.say(f"X one-off not posted: {exc}")
        return "refused"
    link = f"https://x.com/{account}/status/{pid}"
    if reply:
        try:
            x.post(reply, reply_to=pid)
        except (xclient.Refused, xclient.Unsure) as exc:
            owner.say(f"X one-off is up: {link}\nIts reply with the link did not go: {exc}")
            return "replied-not"
    owner.say(f"X one-off is up: {link}")
    return "posted"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--media", type=Path, required=True, help="an .mp4 or a .png")
    ap.add_argument("--text", required=True)
    ap.add_argument("--reply", help="the first reply, usually the link")
    ap.add_argument("--keys", type=Path, default=KEYS, help="where token.json and STOP are")
    ap.add_argument("--account", default=ACCOUNT)
    a = ap.parse_args()
    print(run(a.media, a.text, a.reply, a.keys, a.account))


if __name__ == "__main__":
    main()
