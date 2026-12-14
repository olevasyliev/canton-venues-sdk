"""The Telegram Bot API over IPv4 only.

From the server, api.telegram.org's IPv6 address does not answer (25.11.2026: ``curl -6`` timed out at 25 s while
google.com and api.cantex.io answered over IPv6 in milliseconds). urllib and synchronous httpx try that address
first and wait out their whole timeout before the IPv4 one: a contact-form message held its visitor ~10 s, an alert
~15 s, a manual channel preview ~10 s per post. Binding an IPv4 source address makes the IPv6 attempt fail at once
(0.09 s per call, measured on the server). The collector's async client is not affected: anyio races the two
addresses and answered in 0.4 s.
"""
from __future__ import annotations

import http.client
import secrets
import urllib.parse

HOST = "api.telegram.org"
IPV4_ANY = ("0.0.0.0", 0)


def call(token: str, method: str, fields: dict, timeout: float = 15,
         files: dict[str, tuple[str, str, bytes]] | None = None) -> int:
    """POST one Bot API method (sendMessage, sendPhoto, ...) and return the HTTP status. ``files``: field ->
    (name, content type, bytes), sent as multipart/form-data.
    The request path carries the token: callers never log the path, only the status or the error's type."""
    body, kind = urllib.parse.urlencode(fields).encode(), "application/x-www-form-urlencoded"
    if files:
        body, kind = multipart(fields, files)
    conn = http.client.HTTPSConnection(HOST, timeout=timeout, source_address=IPV4_ANY)
    try:
        conn.request("POST", f"/bot{token}/{method}", body, {"Content-Type": kind})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def multipart(fields: dict, files: dict[str, tuple[str, str, bytes]]) -> tuple[bytes, str]:
    """(body, content type) of a form with files; the names are our own, so they need no escaping."""
    edge = secrets.token_hex(16)
    out = [f'--{edge}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    for k, (name, kind, data) in files.items():
        out += [f'--{edge}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\n'
                f"Content-Type: {kind}\r\n\r\n".encode(), data, b"\r\n"]
    return b"".join([*out, f"--{edge}--\r\n".encode()]), f"multipart/form-data; boundary={edge}"
