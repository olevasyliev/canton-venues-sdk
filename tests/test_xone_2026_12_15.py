"""xone.py: one post outside the schedule, held unless the autopilot is live, the link as the first reply."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

VENUES = Path(__file__).resolve().parent.parent / "examples" / "canton_venues"
sys.path.insert(0, str(VENUES))

import xclient  # noqa: E402
import xone  # noqa: E402


class FakeX:
    def __init__(self, account="CantonVenues", fail_reply=False, fail_post=None):
        self.account, self.fail_reply, self.fail_post = account, fail_reply, fail_post
        self.uploads, self.posts = [], []

    def upload(self, data, kind):
        self.uploads.append((len(data), kind))
        return "77"

    def post(self, text, media=None, reply_to=None):
        if reply_to and self.fail_reply:
            raise xclient.Refused("reply: no")
        if not reply_to and self.fail_post:
            raise self.fail_post
        self.posts.append({"text": text, "media": media, "reply_to": reply_to})
        return str(100 + len(self.posts))


class FakeOwner:
    def __init__(self):
        self.said = []

    def say(self, text):
        self.said.append(text)
        return True


@pytest.fixture
def media(tmp_path):
    p = tmp_path / "film.mp4"
    p.write_bytes(b"\0" * 1000)
    return p


@pytest.fixture
def keys(tmp_path, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    k = tmp_path / "x"
    k.mkdir()
    return k


def test_live_posts_the_video_then_the_link_as_its_reply(media, keys):
    x, o = FakeX(), FakeOwner()
    assert xone.run(media, "Now in Claude.", "Add it: https://example.com", keys, client=x, owner=o) == "posted"
    assert x.uploads == [(1000, "video/mp4")]
    assert x.posts == [{"text": "Now in Claude.", "media": "77", "reply_to": None},
                       {"text": "Add it: https://example.com", "media": None, "reply_to": "101"}]
    assert o.said == ["X one-off is up: https://x.com/CantonVenues/status/101"]


@pytest.mark.parametrize("mode", ["dry", "off", "stop"])
def test_held_unless_the_autopilot_is_live(media, keys, monkeypatch, mode):
    if mode == "stop":
        (keys / "STOP").touch()
    else:
        monkeypatch.setenv("XAUTO", mode)
    x, o = FakeX(), FakeOwner()
    assert xone.run(media, "Now in Claude.", None, keys, client=x, owner=o) == "held"
    assert x.uploads == [] and x.posts == []
    assert "nothing posted" in o.said[0] and "Now in Claude." in o.said[0]


def test_other_account_is_held(media, keys):
    x, o = FakeX(account="someoneelse"), FakeOwner()
    assert xone.run(media, "t", None, keys, client=x, owner=o) == "held"
    assert x.posts == []


def test_reply_failure_still_reports_the_post(media, keys):
    x, o = FakeX(fail_reply=True), FakeOwner()
    assert xone.run(media, "t", "link", keys, client=x, owner=o) == "replied-not"
    assert "https://x.com/CantonVenues/status/101" in o.said[0] and "did not go" in o.said[0]


@pytest.mark.parametrize("exc,word", [(xclient.Refused("402"), "refused"), (xclient.Unsure("timeout"), "unsure")])
def test_post_failure_is_told(media, keys, exc, word):
    x, o = FakeX(fail_post=exc), FakeOwner()
    assert xone.run(media, "t", "link", keys, client=x, owner=o) == word
    assert len(o.said) == 1


def test_client_post_carries_the_reply_field(monkeypatch, tmp_path):
    sent = {}
    c = xclient.XClient(tmp_path / "token.json")

    def fake_call(method, path, body=None, kind=None, timeout=60):
        sent["body"] = body
        return 201, {"data": {"id": "555"}}

    monkeypatch.setattr(c, "_call", fake_call)
    assert c.post("hi", reply_to="42") == "555"
    import json
    assert json.loads(sent["body"]) == {"text": "hi", "reply": {"in_reply_to_tweet_id": "42"}}
