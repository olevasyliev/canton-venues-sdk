"""Infra fixes from the 30 Nov 2026 audit (canton/docs/2026-11-30-audit/C-infra-findings.md): limits on
/mcp and per IPv6 /64, gzip for JSON, a vhost install that never leaves the site without HTTPS, systemd
hardening, a pinned cantex-sdk, the watchdog's look at the box, and long contact messages in parts.
nginx and systemd do not run here: their files are parsed and checked against the code they serve."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tomllib
import urllib.error
import urllib.request
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "examples" / "canton_venues"
DEPLOY = SITE / "deploy"
sys.path.insert(0, str(SITE))

import contact  # noqa: E402
import watchdog as wd  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
ACT_END = "What to do: open a Canton session so it gets looked at."


# --- nginx ----------------------------------------------------------------------------------------

def _nginx_tree(text: str) -> list:
    """nginx's grammar, enough to catch a missing ';' or brace: [(words, children | None)]."""
    tokens, i = [], 0
    while i < len(text):
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "#":
            i = text.find("\n", i) if "\n" in text[i:] else len(text)
        elif c in "{};":
            tokens.append(c)
            i += 1
        elif c in "\"'":
            j = i + 1
            while text[j] != c:
                j += 2 if text[j] == "\\" else 1
            tokens.append(text[i:j + 1])
            i = j + 1
        else:
            j = i
            while j < len(text) and not text[j].isspace() and text[j] not in "{};":
                j += 1
            tokens.append(text[i:j])
            i = j
    pos = 0

    def block() -> list:
        nonlocal pos
        out, words = [], []
        while pos < len(tokens):
            t = tokens[pos]
            pos += 1
            if t == ";":
                assert words, "an empty statement"
                out.append((words, None))
                words = []
            elif t == "{":
                out.append((words, block()))
                words = []
            elif t == "}":
                assert not words, f"statement without ';' before '}}': {words}"
                return out
            else:
                words.append(t)
        assert not words, f"statement without ';' at the end: {words}"
        return out

    tree = block()
    assert pos == len(tokens), "a '}' too many"
    return tree


CONF = (DEPLOY / "nginx.conf").read_text()
TREE = _nginx_tree(CONF)


def _top(name: str) -> list[list[str]]:
    return [w for w, kids in TREE if w[0] == name]


def _server() -> list:
    return next(kids for w, kids in TREE if w == ["server"] and any(
        x[0] == ["server_name", "cantonvenues.com", "www.cantonvenues.com"] for x in kids))


def _location(*match: str) -> dict[str, list[str]]:
    kids = next(k for w, k in _server() if w[0] == "location" and tuple(w[1:]) == match)
    return {w[0]: w[1:] for w, _ in kids}


def test_the_vhost_parses_and_its_version_moved_on():
    assert CONF.splitlines()[0] == "# conf-version: 16"
    assert len([w for w, _ in TREE if w == ["server"]]) == 1  # the old nip.io address stays with the old box (25 Dec 2026)


def test_every_limit_counts_an_ipv4_address_or_an_ipv6_slash_64():
    zones = _top("limit_req_zone") + _top("limit_conn_zone")
    assert {z[2].split(":")[0].removeprefix("zone=") for z in zones} == {
        "venues_contact_net", "venues_compute_net", "venues_mcp", "venues_conn_compute", "venues_conn_mcp",
        "venues_files", "venues_histories", "venues_conn_files"}
    assert all(z[1] == "$venues_client" for z in zones), zones
    (m,) = [kids for w, kids in TREE if w == ["map", "$binary_remote_addr", "$venues_client"]]
    entries = {w[0]: w[1] for w, _ in m}
    assert entries["default"] == "$binary_remote_addr"
    (pattern,) = [k for k in entries if k.startswith('"~')]
    value = entries[pattern]
    # the same regex in Python's dialect, run on the bytes nginx gives it
    py = re.compile(pattern.strip('"')[1:].replace("(?<", "(?P<").encode())
    name = re.search(r"\(\?<(\w+)>", pattern).group(1)
    assert value == f"${name}"

    def key(raw: bytes) -> bytes:
        hit = py.match(raw)
        return hit.group(name) if hit else raw

    v4 = bytes([10, 0, 0, 10])  # a 0x0a byte, as any IPv4 or IPv6 address can carry
    assert key(v4) == v4
    a = bytes.fromhex("20010db80a0aff01") + bytes.fromhex("000000000000000a")
    b = bytes.fromhex("20010db80a0aff01") + bytes.fromhex("0a0a0a0a12345678")
    other = bytes.fromhex("20010db80a0aff02") + bytes.fromhex("000000000000000a")
    assert key(a) == key(b) == a[:8] and key(other) != key(a)
    assert key(a[:15]) == a[:15]  # never a partial match on anything but the 16-byte form


def test_mcp_is_limited_like_a_client_and_the_compute_routes_hold_two_at_once():
    mcp = _location("=", "/mcp")
    assert mcp["limit_req"][0] == "zone=venues_mcp" and mcp["limit_req"][1:] == ["burst=20", "nodelay"]
    assert mcp["limit_req_status"] == ["429"] and mcp["limit_conn_status"] == ["429"]
    assert mcp["limit_conn"] == ["venues_conn_mcp", "4"] and mcp["client_max_body_size"] == ["64k"]
    (rate,) = [z[3] for z in _top("limit_req_zone") if z[2].startswith("zone=venues_mcp:")]
    assert rate == "rate=30r/m"
    for route in ("/api/v1/quote", "/api/v1/check"):
        loc = _location("=", route)
        assert loc["limit_conn"] == ["venues_conn_compute", "2"] and loc["limit_conn_status"] == ["429"]
        assert loc["limit_req"][0] == "zone=venues_compute_net"


def test_json_is_gzipped_and_caching_is_as_it_was():
    srv = {w[0]: w[1:] for w, kids in _server() if kids is None}
    assert srv["gzip"] == ["on"] and srv["gzip_vary"] == ["on"] and srv["gzip_proxied"] == ["any"]
    assert "application/json" in srv["gzip_types"] and "text/plain" in srv["gzip_types"]
    assert 3 <= int(srv["gzip_comp_level"][0]) <= 6 and int(srv["gzip_min_length"][0]) >= 256
    api = next(k for w, k in _server() if w == ["location", "/api/"])
    assert ["add_header", "Cache-Control", '"no-store"'] in [w for w, _ in api]
    assert "etag" not in srv and not any(w[0] == "etag" for w, _ in api)  # nginx's own ETags, untouched


# --- vhost.sh: the working config stays until certbot is done --------------------------------------

OLD_VHOST = "# conf-version: 11\nserver {\n    listen 443 ssl; # managed by Certbot\n}\n"

STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0")" in
  nginx)
    if [ -n "$NGINX_FAIL_IF" ] && grep -qF "$NGINX_FAIL_IF" "$VENUES_VHOST"; then exit 1; fi ;;
  certbot)
    [ "$CERTBOT_FAIL" = 1 ] && exit 1
    [ "$CERTBOT_TLS" = 1 ] && echo "    listen 443 ssl; # managed by Certbot" >> "$VENUES_VHOST" ;;
  systemctl)
    # the running master refuses a config that nginx -t passed: only the error log says so
    if [ -n "$RELOAD_REFUSED_IF" ] && grep -qF "$RELOAD_REFUSED_IF" "$VENUES_VHOST"; then
      echo '2026/11/30 18:05:56 [emerg] 1#1: limit_req "z" uses the "$a" key while previously it used the "$b" key' >> "$VENUES_NGINX_ERRLOG"
    fi ;;
esac
exit 0
"""


def _vhost(tmp_path: Path, previous: str | None = OLD_VHOST, **env: str):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name in ("nginx", "certbot", "systemctl"):
        (stubs / name).write_text(STUB)
        (stubs / name).chmod(0o755)
    vhost = tmp_path / "sites-available" / "canton-venues"
    vhost.parent.mkdir()
    if previous is not None:
        vhost.write_text(previous)
    log = tmp_path / "calls.log"
    log.touch()
    run_env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log),
               "VENUES_VHOST": str(vhost), "VENUES_VHOST_LINK": str(tmp_path / "enabled"),
               "VENUES_VHOST_PREV": str(tmp_path / "vhost.prev"),
               "VENUES_NGINX_ERRLOG": str(tmp_path / "error.log"), "VENUES_RELOAD_WAIT_S": "0", **env}
    r = subprocess.run(["bash", str(DEPLOY / "vhost.sh"), "cantonvenues.com"],
                       capture_output=True, text=True, env=run_env, timeout=30)
    return r, vhost, log.read_text().splitlines()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_a_new_version_gets_tls_before_nginx_ever_reloads_it(tmp_path):
    r, vhost, calls = _vhost(tmp_path, CERTBOT_TLS="1")
    assert r.returncode == 0, r.stderr
    assert vhost.read_text().startswith("# conf-version: 16") and vhost.read_text().count("listen 443 ssl;") == 1
    assert [c.split()[0] for c in calls] == ["nginx", "certbot", "nginx", "systemctl"]
    assert calls[1].startswith("certbot --nginx -d cantonvenues.com -d www.cantonvenues.com")
    assert calls[-1] == "systemctl reload nginx"
    assert (tmp_path / "vhost.prev").read_text() == OLD_VHOST
    # the same version again: nothing runs
    (tmp_path / "bin").rename(tmp_path / "bin0")
    again = subprocess.run(["bash", str(DEPLOY / "vhost.sh"), "cantonvenues.com"],
                           capture_output=True, text=True, timeout=30,
                           env={**os.environ, "VENUES_VHOST": str(vhost)})
    assert again.returncode == 0 and again.stdout == ""


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("env, why", [
    ({"CERTBOT_FAIL": "1"}, "certbot did not add TLS for cantonvenues.com"),
    ({}, "certbot left 0 IPv4 443 listener(s) for 1 server block(s)"),
    ({"NGINX_FAIL_IF": "conf-version: 16"}, "the new vhost does not pass nginx -t"),
])
def test_a_failed_install_puts_the_working_vhost_back_and_exits_1(tmp_path, env, why):
    r, vhost, calls = _vhost(tmp_path, **env)
    assert r.returncode == 1 and why in r.stderr and "the previous vhost is back in place" in r.stderr
    assert vhost.read_text() == OLD_VHOST
    assert calls[-2:] == ["nginx -t", "systemctl reload nginx"]  # the restored file, tested, then loaded
    assert "systemctl reload nginx" not in calls[:-1]  # never a reload of the port-80-only file
    if "NGINX_FAIL_IF" in env:
        assert not any(c.startswith("certbot") for c in calls)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_a_reload_the_running_nginx_refuses_puts_the_working_vhost_back(tmp_path):
    """30 Nov 2026, conf-version 12: nginx -t passed, the master refused the reload (a zone's key had
    changed) and kept the old config, and the script said it was live."""
    (tmp_path / "error.log").write_text("2026/11/01 00:00:00 [emerg] 1#1: an old one\n")
    r, vhost, calls = _vhost(tmp_path, CERTBOT_TLS="1", RELOAD_REFUSED_IF="conf-version: 16")
    assert r.returncode == 1 and "nginx refused the new config on reload" in r.stderr
    assert "previously it used" in r.stderr and vhost.read_text() == OLD_VHOST
    assert calls[-2:] == ["nginx -t", "systemctl reload nginx"]


def test_a_zone_whose_key_changed_has_a_new_name():
    old = {"venues_contact", "venues_compute"}  # keyed on $binary_remote_addr up to conf-version 11
    assert not old & set(re.findall(r"zone=(\w+)", CONF))


def test_deploy_runs_the_vhost_script_and_makes_what_the_units_need():
    sh = (DEPLOY / "deploy.sh").read_text()
    assert subprocess.run(["bash", "-n", str(DEPLOY / "deploy.sh")]).returncode == 0
    assert subprocess.run(["bash", "-n", str(DEPLOY / "vhost.sh")]).returncode == 0
    assert "bash current/examples/canton_venues/deploy/vhost.sh $HOST\n" in sh
    code = [x for x in sh.splitlines() if not x.lstrip().startswith("#")]
    assert not any("certbot" in x or "reload nginx" in x for x in code)  # both live in vhost.sh now
    assert "mkdir -p /var/www/canton-venues-state" in sh
    assert "test -e /opt/canton-venues/contact.jsonl || install -m 600 /dev/null" in sh  # never truncated
    installed = set(re.findall(r"deploy/(canton-venues[\w-]*\.(?:service|timer))", sh))
    assert installed == {p.name for p in DEPLOY.glob("canton-venues*.service")} | {
        p.name for p in DEPLOY.glob("canton-venues*.timer")}


# --- systemd ---------------------------------------------------------------------------------------

def _unit(name: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in (DEPLOY / name).read_text().splitlines():
        if line.strip() and not line.startswith(("#", ";", "[")):
            k, _, v = line.partition("=")
            out.setdefault(k.strip(), []).append(v.strip())
    return out


HARDENING = {"NoNewPrivileges": "yes", "PrivateTmp": "yes", "ProtectSystem": "strict", "ProtectHome": "yes",
             "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes", "ProtectControlGroups": "yes",
             "RestrictAddressFamilies": "AF_INET AF_INET6 AF_UNIX", "LockPersonality": "yes",
             "RestrictSUIDSGID": "yes", "SystemCallFilter": "~@mount"}
WEB, STATE = "/var/www/canton-venues", "/var/www/canton-venues-state"
RW = {"canton-venues.service": {WEB, STATE},
      "canton-venues-mcp.service": {STATE + "/mcp"},  # 25 Dec 2026: its call log's directory only
      "canton-venues-contact.service": {"/opt/canton-venues/contact.jsonl"},
      "canton-venues-study.service": {WEB, STATE},
      "canton-venues-weekly.service": {WEB, STATE},
      "canton-venues-quotecheck.service": {WEB + "/api/v1", STATE},
      "canton-venues-arkiv.service": {WEB + "/api/v1"},
      "canton-venues-crosscheck.service": {STATE},
      "canton-venues-watchdog.service": {WEB + "/api/v1", STATE},  # alive.json since 2 Dec 2026
      "canton-venues-selfcheck.service": {STATE},
      "canton-venues-xauto.service": {STATE, "/opt/canton-venues/x"}}  # 14 Dec 2026


# the services strangers reach run as users of their own, with no key but what they need (25 Dec 2026)
OWN_USER = {"canton-venues-mcp.service": ["canton-mcp"], "canton-venues-contact.service": ["canton-contact"]}  # the rest: canton-venues


def _writes(unit: dict[str, list[str]]) -> set[str]:
    """What each script writes, read off its ExecStart (the code says where: collect.py, weekly.py and
    spread_study.py's Collector put records in <out>-state; the others write their --api, --state, --log)."""
    args = unit["ExecStart"][0].split()
    script = args[1]
    opt = {a: b for a, b in zip(args, args[1:]) if a.startswith("--")}
    if script == "mcp_server.py":
        env = dict(e.split("=", 1) for e in unit["Environment"])
        return {env["VENUES_CALL_LOG"], env["VENUES_CALL_LOG"] + ".1"}
    if script in ("collect.py", "weekly.py", "spread_study.py"):
        return {opt["--out"] + "/api/v1/x.json", opt["--out"] + "-state/x.json"}
    if script == "quotecheck.py":
        return {opt["--api"] + "/quotecheck.json", opt["--state"] + "/quote_check.json"}
    if script == "arkiv_log.py":
        return {opt["--api"] + "/arkiv.json", opt["--api"] + "/arkiv.tmp"}
    if script == "watchdog.py":  # its state, and the stamp the outside check reads (2 Dec 2026)
        return {opt["--state"], str(Path(opt["--state"]).with_suffix(".tmp")),
                opt["--alive"], str(Path(opt["--alive"]).with_suffix(".tmp"))}
    if script == "crosscheck.py":
        return {opt["--state"], str(Path(opt["--state"]).with_suffix(".tmp"))}
    if script == "selfcheck.py":  # --state is the directory: selfcheck.json, written through selfcheck.tmp
        return {opt["--state"] + "/selfcheck.json", opt["--state"] + "/selfcheck.tmp"}
    if script == "contact.py":
        return {opt["--log"]}
    if script == "xauto.py":  # the ledger and the icons, and the X sign-in it renews
        return {opt["--state"] + "/xauto.json", opt["--state"] + "/x-icons/CC.img", opt["--keys"] + "/token.json.new"}
    raise AssertionError(f"what does {script} write?")


@pytest.mark.parametrize("name", sorted(RW))
def test_every_service_is_hardened_and_can_write_what_its_code_writes(name):
    unit = _unit(name)
    for k, v in HARDENING.items():
        assert unit.get(k) == [v], (name, k)
    assert "MemoryDenyWriteExecute" not in unit  # it breaks a start
    assert unit.get("User") == OWN_USER.get(name, ["canton-venues"])  # none as root
    (rw,) = unit["ReadWritePaths"]
    paths = rw.split()
    assert all(p.startswith("-/") for p in paths), "a missing path must never stop the start"
    paths = {p[1:] for p in paths}
    assert paths == RW[name]
    for target in _writes(unit):
        assert any(target == p or target.startswith(p + "/") for p in paths), (name, target)


def test_the_public_services_hold_no_key_they_do_not_need():
    contact, mcp = _unit("canton-venues-contact.service"), _unit("canton-venues-mcp.service")
    assert contact["EnvironmentFile"] == ["-/opt/canton-venues/contact.env"]
    assert "EnvironmentFile" not in mcp
    sh = (DEPLOY / "deploy.sh").read_text()
    assert "grep -E '^(TELEGRAM_BOT_TOKEN|CONTACT_CHAT_ID)=' /opt/canton-venues/.env > /opt/canton-venues/contact.env" in sh
    assert "useradd --system --no-create-home --shell /usr/sbin/nologin" in sh
    assert "chown canton-contact:canton-contact /opt/canton-venues/contact.jsonl" in sh
    assert "install -d -o canton-mcp -g canton-mcp -m 750 /var/www/canton-venues-state/mcp" in sh
    # the pages are written by root during a deploy, so they are handed over after the last of them
    assert sh.index("about_page.py --out") < sh.index("chown -R canton-venues:canton-venues /var/www/canton-venues /opt/canton-venues/x")


def test_the_collector_stops_in_time():
    assert _unit("canton-venues.service")["TimeoutStopSec"] == ["20"]
    assert int(_unit("canton-venues-watchdog.service")["TimeoutStartSec"][0]) >= 120


# --- pyproject -------------------------------------------------------------------------------------

def test_every_git_dependency_is_pinned_to_a_commit():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    deps = project["dependencies"] + [d for ds in project["optional-dependencies"].values() for d in ds]
    git = [d for d in deps if "git+" in d]
    assert git and all(re.search(r"@[0-9a-f]{40}$", d) for d in git), git
    assert any(d.startswith("cantex-sdk @ git+https://github.com/caviarnine/cantex_sdk@") for d in git)


# --- watchdog: the box ----------------------------------------------------------------------------

Usage = namedtuple("Usage", "total used free")


def test_disk_under_2_gb_or_5_percent_is_a_trouble(monkeypatch, tmp_path):
    gb = 1024**3
    for total, free, bad in ((38 * gb, 8 * gb, False), (38 * gb, int(1.5 * gb), True),
                             (100 * gb, 4 * gb, True), (10 * gb, int(2.1 * gb), False)):
        monkeypatch.setattr(wd.shutil, "disk_usage", lambda p, t=total, f=free: Usage(t, t - f, f))
        found = wd.disk_trouble(tmp_path)
        assert bool(found) is bad, (total, free)
    monkeypatch.setattr(wd.shutil, "disk_usage", lambda p: Usage(38 * gb, 37 * gb, int(1.5 * gb)))
    assert wd.disk_trouble(tmp_path)["disk"].startswith("1.5 GB free of 38 GB (4%)")
    monkeypatch.setattr(wd.shutil, "disk_usage", lambda p: (_ for _ in ()).throw(FileNotFoundError(p)))
    assert wd.disk_trouble(tmp_path) is None  # could not look: nothing known, nothing cleared


@pytest.fixture()
def quote_server():
    status = {"code": 200}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b'{"error": "no venue trades CC"}' if status["code"] != 200 else b'{"venues": []}'
            self.send_response(status["code"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/quote?sell=CC&buy=USDCx&amount_usd=1000", status
    srv.shutdown()


def test_the_local_quote_probe(quote_server):
    url, status = quote_server
    assert wd.mcp_trouble(url) == {}
    status["code"] = 400
    assert "HTTP 400" in wd.mcp_trouble(url)["mcp"] and "no venue trades CC" in wd.mcp_trouble(url)["mcp"]
    closed = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = closed.server_port
    closed.server_close()
    assert "refused" in wd.mcp_trouble(f"http://127.0.0.1:{port}/quote")["mcp"].lower()
    assert wd.MCP_URL == "http://127.0.0.1:8097/quote?sell=CC&buy=USDCx&amount_usd=1000"


def test_api_files_behind_a_fresh_snapshot(tmp_path):
    t = NOW.timestamp() - 120
    for name in wd.WATCHED_FILES:
        (tmp_path / name).write_text("{}")
        os.utime(tmp_path / name, (t + 5, t + 5))
    fresh = {"t": t, "status": "ok"}
    assert wd.files_trouble(tmp_path, fresh, NOW.timestamp()) == {}
    os.utime(tmp_path / "exit.json", (t - 3 * 3600, t - 3 * 3600))
    (tmp_path / "tokens.json").unlink()
    found = wd.files_trouble(tmp_path, fresh, NOW.timestamp())
    assert found == {"files:exit.json": "exit.json last written 30 Nov 08:58 UTC, 3.0 h before the snapshot.",
                     "files:tokens.json": "tokens.json is missing."}
    # an old snapshot is the site's own alert; a box without the API files knows nothing
    assert wd.files_trouble(tmp_path, {"t": NOW.timestamp() - 3600}, NOW.timestamp()) is None
    assert wd.files_trouble(tmp_path / "nope", fresh, NOW.timestamp()) is None


def test_failed_units_from_systemctl(tmp_path):
    out = ("canton-venues-arkiv.service loaded failed failed Canton Venues Arkiv log\n"
           "● canton-venues-quotecheck.service loaded failed failed Canton Venues quote check\n")
    seen = []

    def fake(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    found = wd.units_trouble(fake)
    assert seen[0][:2] == ["systemctl", "--failed"] and seen[0][-1] == "canton-venues*"
    assert found == {"units:canton-venues-arkiv.service": "canton-venues-arkiv.service (the hourly Arkiv log) "
                                                          "is marked failed.",
                     "units:canton-venues-quotecheck.service": "canton-venues-quotecheck.service (the hourly "
                     "quote check, which the channel's alerts wait on) is marked failed."}

    def missing(cmd, **kw):
        raise FileNotFoundError("systemctl")

    assert wd.units_trouble(missing) is None
    assert wd.units_trouble(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "no bus")) is None


def test_each_check_is_switched_off_by_its_env_var(tmp_path, monkeypatch):
    monkeypatch.setattr(wd, "mcp_trouble", lambda url: {})
    env = {"WATCHDOG_DISK": "0", "WATCHDOG_MCP": "1", "WATCHDOG_FILES": "off", "WATCHDOG_UNITS": "no"}
    found = wd.probe_box({"t": NOW.timestamp()}, NOW, tmp_path, tmp_path, env=env)
    assert found == {"mcp": {}}
    assert set(wd.probe_box({"t": NOW.timestamp()}, NOW, tmp_path, tmp_path / "x", env={},
                            run_cmd=lambda c, **k: subprocess.CompletedProcess(c, 0, "", ""))) == set(wd.BOX)


def _runs(path: Path, sent: list, now: datetime, found: dict, ok: bool = True):
    def deliver(text):
        if ok:
            sent.append(text)
        return ok

    return wd.run(path, now, get=lambda: ({"t": now.timestamp() - 60, "status": "ok"}, None),
                  deliver=deliver, box=lambda s, n: found)


def test_the_quote_service_is_told_after_two_failed_runs_once_and_when_it_answers(tmp_path):
    path, sent = tmp_path / "watchdog.json", []
    down = {"mcp": {"mcp": "A quote asked on the box itself failed: URLError: refused."}}
    _runs(path, sent, NOW, down)
    assert sent == []  # one failure is a restart
    _runs(path, sent, NOW + timedelta(minutes=10), down)
    assert len(sent) == 1 and "the quote service is not answering" in sent[0] and sent[0].endswith(ACT_END)
    for i in range(2, 6):  # still down: never reminded, and a restart of the watchdog changes nothing
        _runs(path, sent, NOW + timedelta(minutes=10 * i), down)
    assert len(sent) == 1
    _runs(path, sent, NOW + timedelta(minutes=60), {"mcp": {}})
    assert len(sent) == 2 and "answers again" in sent[1] and "Out for 60 min" in sent[1]
    assert json.loads(path.read_text()) == {}
    # a single failure that clears is a blip: nothing said
    _runs(path, sent, NOW + timedelta(minutes=70), down)
    _runs(path, sent, NOW + timedelta(minutes=80), {"mcp": {}})
    assert len(sent) == 2


def test_an_undelivered_box_message_is_tried_again_and_the_site_state_is_kept_apart(tmp_path):
    path, sent = tmp_path / "watchdog.json", []
    full = {"disk": {"disk": "1.5 GB free of 38 GB (4%) on the disk holding the site's records."}}
    _runs(path, sent, NOW, full, ok=False)
    assert sent == [] and json.loads(path.read_text())["box"]["disk"].get("told") is None
    _runs(path, sent, NOW + timedelta(minutes=10), full)
    assert len(sent) == 1 and "disk is nearly full" in sent[0] and sent[0].endswith(ACT_END)
    state = json.loads(path.read_text())
    assert set(state) == {"box"} and state["box"]["disk"]["told"] == (NOW + timedelta(minutes=10)).timestamp()
    # a stale site alongside: its message and its state as before, the box's kept beside them
    wd.run(path, NOW + timedelta(minutes=20), get=lambda: ({"t": NOW.timestamp() - 3600}, None),
           deliver=lambda t: sent.append(t) or True, box=lambda s, n: full)
    state = json.loads(path.read_text())
    assert "is not refreshing" in sent[-1] and state["kind"] == "stale" and "disk" in state["box"]
    _runs(path, sent, NOW + timedelta(minutes=30), {"disk": {}})
    assert "disk space is fine again" in sent[-1]
    assert "box" not in json.loads(path.read_text())


def test_a_failed_unit_waits_an_hour_and_a_check_that_cannot_look_clears_nothing(tmp_path):
    path, sent = tmp_path / "watchdog.json", []
    failed = {"units": {"units:canton-venues-arkiv.service": "canton-venues-arkiv.service is marked failed."}}
    for minutes in (0, 10, 30, 60):
        _runs(path, sent, NOW + timedelta(minutes=minutes), failed)
    assert sent == []
    _runs(path, sent, NOW + timedelta(minutes=70), failed)
    assert len(sent) == 1 and "a background job failed" in sent[0] and sent[0].endswith(ACT_END)
    _runs(path, sent, NOW + timedelta(minutes=80), {"units": None})  # systemctl did not answer
    assert len(sent) == 1 and "units:canton-venues-arkiv.service" in json.loads(path.read_text())["box"]
    _runs(path, sent, NOW + timedelta(minutes=90), {"units": {}})
    assert "no failed job now" in sent[-1] and "canton-venues-arkiv.service ran again" in sent[-1]


def test_stale_files_are_told_with_what_to_do(tmp_path):
    path, sent = tmp_path / "watchdog.json", []
    _runs(path, sent, NOW, {"files": {"files:exit.json": "exit.json last written 30 Nov 08:58 UTC, 3.0 h "
                                                         "before the snapshot."}})
    assert "part of the data is not refreshing" in sent[0] and "exit.json last written" in sent[0]
    assert sent[0].endswith(ACT_END)
    _runs(path, sent, NOW + timedelta(minutes=10), {"files": {}})
    assert "the data is whole again" in sent[1] and "exit.json written again" in sent[1]


def test_the_site_checks_alone_behave_as_before(tmp_path):
    """run() without ``box`` (as the existing tests call it) writes no ``box`` key and sends as before."""
    path, sent = tmp_path / "watchdog.json", []
    wd.run(path, NOW, get=lambda: ({"t": NOW.timestamp() - 3600}, None), deliver=lambda t: sent.append(t) or True)
    assert len(sent) == 1 and "box" not in json.loads(path.read_text())


# --- contact: long messages in parts --------------------------------------------------------------

def _plain(parts: list[str]) -> str:
    return "".join(re.sub(r"^\(\d+/\d+\) ", "", p) for p in parts)


def _units(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def test_a_short_message_is_one_unnumbered_part():
    text = contact.notify_text({"name": "A", "contact": "@a", "message": "hello"})
    assert contact.split_text(text) == [text]


def test_the_longest_register_form_goes_out_whole_in_parts_under_telegrams_limit():
    form = {"kind": "register", "contact": "@t", "listed": True} | {
        k: '"<&>' * 2000 for k in ("app", "url", "uses", "wants", "message", "line")}
    entry, _ = contact.read_form(form)
    text = contact.notify_text(entry)
    parts = contact.split_text(text)
    assert 2 <= len(parts) <= 9
    assert all(_units(p) <= 4096 for p in parts)
    assert [p.split(" ")[0] for p in parts] == [f"({i}/{len(parts)})" for i in range(1, len(parts) + 1)]
    assert _plain(parts) == text  # nothing lost, nothing added
    for p in parts:  # no entity or tag cut: every & starts an entity, every < closes
        body = re.sub(r"^\(\d+/\d+\) ", "", p)
        assert re.fullmatch(r"(?:[^&<]|&(?:amp|lt|gt|quot|#x27);|</?b>)*", body, re.S), body[:80]
    assert "<b>" in parts[0] and "</b>" in parts[0]


def test_parts_break_at_a_line_or_a_space_and_count_utf16_units():
    text = "<b>x</b>\n" + ("word " * 1500) + "\n" + ("🙂" * 3000)
    parts = contact.split_text(text)
    assert _plain(parts) == text and all(_units(p) <= 4096 for p in parts)
    assert all(re.sub(r"^\(\d+/\d+\) ", "", p).endswith((" ", "\n")) for p in parts[:2])


def test_a_long_message_is_sent_in_order_and_a_failed_part_is_logged(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t0k3n")
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    entry = {"kind": "pricing", "plan": "pro", "app": "Desk", "contact": "@d", "message": "&" * 4000}
    sent = []
    monkeypatch.setattr(contact.tgapi, "call", lambda tok, m, f, timeout=15: sent.append(f["text"]) or 200)
    assert contact.notify(entry) is True
    assert len(sent) == len(contact.split_text(contact.notify_text(entry))) > 1
    assert _plain(sent) == contact.notify_text(entry)
    codes = iter([200, 400, 200])
    monkeypatch.setattr(contact.tgapi, "call", lambda tok, m, f, timeout=15: next(codes))
    assert contact.notify(entry) is False
    assert "part 2/" in caplog.text and "HTTP 400" in caplog.text and "the rest skipped" in caplog.text
    assert "t0k3n" not in caplog.text


@pytest.fixture()
def contact_server(tmp_path, monkeypatch):
    def start(log_path: Path):
        handler = type("H", (contact.Handler,), {"log_path": log_path})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv

    servers = []
    yield start
    for s in servers:
        s.shutdown()


def _post(srv, body: dict) -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as err:
        return err.code


def test_a_message_that_cannot_be_stored_is_still_forwarded(contact_server, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t0k3n")
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    sent = []
    monkeypatch.setattr(contact.tgapi, "call", lambda tok, m, f, timeout=15: sent.append(f["text"]) or 200)
    srv = contact_server(tmp_path / "read-only" / "contact.jsonl")  # its directory does not exist
    assert _post(srv, {"name": "A", "contact": "a@b.c", "message": "hello <there>"}) == 200
    assert len(sent) == 1 and html.escape("hello <there>") in sent[0]
    monkeypatch.setattr(contact.tgapi, "call", lambda tok, m, f, timeout=15: 502)
    assert _post(srv, {"name": "A", "contact": "a@b.c", "message": "hello"}) == 500  # neither worked
    ok = contact_server(tmp_path / "contact.jsonl")
    assert _post(ok, {"name": "A", "contact": "a@b.c", "message": "hello"}) == 200  # stored is enough
