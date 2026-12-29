"""29 Dec 2026: what one address may take. Every page and file has a limit in nginx, checks of trades older
than eight days are counted per address (they answer from the archive), and past the day's 20th form
message the owner's chat stays quiet while the file keeps everything."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from starlette.requests import Request

SITE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.insert(0, str(SITE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import contact  # noqa: E402
import legal_pages  # noqa: E402
from test_audit_infra_2026_11_30 import CONF, _location, _server  # noqa: E402

DAY = 86400


@pytest.fixture()
def ms(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    import mcp_server
    monkeypatch.setattr(mcp_server, "STATE_DIR", str(tmp_path))  # an empty archive: a counted check gets a 400
    monkeypatch.setattr(mcp_server, "OLD_CHECKS", 3)
    monkeypatch.setattr(mcp_server, "_old", {"day": None, "n": {}})
    return mcp_server


def _check(ms, days_ago: float, ip: str) -> tuple[int, dict]:
    t = int(time.time() - days_ago * DAY)
    req = Request({"type": "http", "method": "GET", "path": "/check", "headers": [], "client": (ip, 1),
                   "query_string": f"sell=CC&buy=USDCx&amount_in=10&amount_out=1&time={t}".encode()})
    r = anyio.run(ms.check_route, req)
    return r.status_code, json.loads(r.body)


def test_old_checks_are_counted_per_address_and_new_ones_never(ms):
    assert [_check(ms, 9, "192.0.2.1")[0] for _ in range(4)] == [400, 400, 400, 429]
    status, body = _check(ms, 30, "192.0.2.1")
    assert status == 429 and "3 checks a day" in body["error"] and body["error"].endswith("/pricing/")
    assert [_check(ms, 7.9, "192.0.2.1")[0] for _ in range(9)] == [400] * 9  # newer: not counted, not refused
    assert _check(ms, 9, "192.0.2.2")[0] == 400  # someone else's count is their own


def test_one_ipv6_network_is_one_address_and_midnight_starts_again(ms, monkeypatch):
    assert [_check(ms, 9, f"2001:db8:a:b::{i}")[0] for i in range(1, 5)] == [400, 400, 400, 429]
    assert _check(ms, 9, "2001:db8:a:c::1")[0] == 400
    real = time.time
    monkeypatch.setattr(ms.time, "time", lambda: real() + DAY)
    assert _check(ms, 9, "2001:db8:a:b::1")[0] == 400


def test_the_memory_of_addresses_is_bounded(ms, monkeypatch):
    monkeypatch.setattr(ms, "OLD_CLIENTS_MAX", 5)
    for i in range(23):
        _check(ms, 9, f"192.0.2.{i}")
    assert len(ms._old["n"]) <= 5


def test_the_tool_counts_with_the_route(ms):
    tool = getattr(ms.check_trade, "fn", ms.check_trade)
    old = str(int(time.time() - 9 * DAY))
    token = ms._client.set("192.0.2.9")
    try:
        for _ in range(3):
            with pytest.raises(ms.ToolError, match="no market reading"):
                tool("CC", "USDCx", 10.0, 1.0, old)
        with pytest.raises(ms.OldChecksSpent, match="part of Pro"):
            tool("CC", "USDCx", 10.0, 1.0, old)
    finally:
        ms._client.reset(token)
    assert _check(ms, 9, "192.0.2.9")[0] == 429


def test_a_copy_of_the_server_has_no_such_limit_and_ours_does(ms, monkeypatch):
    monkeypatch.setattr(ms, "OLD_CHECKS", 0)
    assert {_check(ms, 9, "192.0.2.1")[0] for _ in range(80)} == {400} and ms._old["n"] == {}
    unit = (SITE / "deploy" / "canton-venues-mcp.service").read_text()
    assert "\nEnvironment=VENUES_OLD_CHECKS=50\n" in unit
    # the address comes from nginx and is set, not appended: a caller cannot pick whose count it is
    assert _location("=", "/api/v1/check")["proxy_set_header"] == ["X-Forwarded-For", "$remote_addr"]


def test_the_limits_are_said_where_people_read_about_the_check():
    for text in (legal_pages.TERMS, (SITE / "site" / "llms.txt").read_text(), (SITE / "build_page.py").read_text(),
                 (SITE / "site" / "api-index.json").read_text()):
        assert "50 checks a day" in text and "older than eight days" in re.sub(r"Trades", "trades", text)


def test_every_page_and_file_has_a_limit():
    srv = [w for w, kids in _server() if kids is None]
    assert ["limit_req", "zone=venues_files", "burst=100", "nodelay"] in srv
    assert ["limit_conn", "venues_conn_files", "30"] in srv
    assert ["limit_req_status", "429"] in srv and ["limit_conn_status", "429"] in srv
    assert "zone=venues_files:10m rate=10r/s;" in CONF and "zone=venues_histories:1m rate=30r/m;" in CONF
    kids = next(k for w, k in _server() if w[:2] == ["location", "~"] and "history" in w[2])
    rules = [w for w, _ in kids]
    # a location with a limit of its own inherits none: the histories name both
    assert ["limit_req", "zone=venues_files", "burst=100", "nodelay"] in rules
    assert ["limit_req", "zone=venues_histories", "burst=10", "nodelay"] in rules
    api = [w for w, _ in next(k for w, k in _server() if w == ["location", "/api/"])]
    assert [w for w in rules if w[0] != "limit_req"] == api  # served otherwise as every other API file


def test_the_twentieth_message_says_so_and_the_rest_are_only_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    monkeypatch.setattr(contact, "_pings", {"day": None, "n": 0})
    sent = []
    monkeypatch.setattr(contact.tgapi, "call", lambda tok, m, f, timeout=15: sent.append(f["text"]) or 200)
    path = tmp_path / "contact.jsonl"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), type("H", (contact.Handler,), {"log_path": path}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for i in range(25):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/", json.dumps(
                {"contact": "a@b.c", "message": f"hello {i}"}).encode())
            with urllib.request.urlopen(req, timeout=5) as r:
                assert r.status == 200  # the sender is told nothing of it
    finally:
        srv.shutdown()
    assert len(path.read_text().splitlines()) == 25
    assert len(sent) == contact.PINGS_A_DAY == 20
    assert "form message 20 today" in sent[-1] and not any("form message" in s for s in sent[:-1])
    real = time.time
    monkeypatch.setattr(contact.time, "time", lambda: real() + DAY)
    assert contact.ping_number() == 1


def test_a_visitor_behind_cloudflare_is_counted_by_his_own_address():
    """Cloudflare in front (29 Dec 2026): without this every visitor would share the limits of the few Cloudflare
    addresses the site sees. The header counts only when it comes from Cloudflare's own ranges."""
    server = re.sub(r"#.*", "", CONF[CONF.index("server {"):CONF.index("location")])
    ranges = re.findall(r"set_real_ip_from (\S+);", server)
    assert len(ranges) == len(set(ranges)) == 22 and not {"0.0.0.0/0", "::/0"} & set(ranges)
    assert {"104.16.0.0/13", "172.64.0.0/13", "2400:cb00::/32", "2606:4700::/32"} <= set(ranges)
    assert server.count("real_ip_header CF-Connecting-IP;") == 1 and "real_ip_recursive" not in server
