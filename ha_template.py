"""Targeted low-RAM Home Assistant reader using POST /api/template (stdlib only).

Fetching `/api/states` on a Home Assistant instance with 2,000+ entities serializes ~1 MB
of JSON on every poll — expensive for a 2 GB Raspberry Pi 4. This helper requests only an
explicit watchlist of entity IDs (plus optional 1-level group expansion) in a single
`POST /api/template` call (~10–25 KB).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.parse
import urllib.request
from typing import Any, Iterable

DEFAULT_ATTRS = ("friendly_name", "device_class", "unit_of_measurement", "entity_id")

_TEMPLATE = (
    "{%- set ns = namespace(ids=ids, o={}) -%}"
    "{%- for g in groups -%}{%- set gs = states[g] -%}"
    "{%- if gs -%}{%- set ns.ids = ns.ids + [g] + (gs.attributes.entity_id or []) -%}{%- endif -%}"
    "{%- endfor -%}"
    "{%- for e in ns.ids | unique -%}{%- set s = states[e] -%}{%- if s -%}"
    "{%- set ns.o = dict(ns.o, **{e: {'state': s.state, 'last_changed': (s.last_changed.isoformat() if lc else none),"
    " 'attributes': dict(dict(s.attributes.items() | selectattr(0, 'in', keep) | list),"
    " **({'registry_device': device_id(e) is not none} if 'registry_device' in keep else {}))}}) -%}"
    "{%- endif -%}{%- endfor -%}"
    "{{ {'now': now().isoformat(), 'states': ns.o} | tojson }}"
)


def fetch_states(
    entity_ids: Iterable[str],
    *,
    hass_url: str | None = None,
    hass_token: str | None = None,
    groups: Iterable[str] = (),
    attrs: Iterable[str] = DEFAULT_ATTRS,
    timeout: int = 12,
    last_changed: bool = True,
) -> dict[str, Any]:
    """Fetch a targeted subset of HA states via one POST /api/template call."""
    url = (hass_url or os.environ.get("HASS_URL") or "").rstrip("/")
    tok = hass_token or os.environ.get("HASS_TOKEN") or ""
    if not url or not tok:
        raise RuntimeError("HASS_URL and HASS_TOKEN must be provided")
    body = {
        "template": _TEMPLATE,
        "variables": {
            "ids": sorted(set(entity_ids)),
            "groups": list(groups),
            "keep": list(attrs),
            "lc": last_changed,
        },
    }
    req = urllib.request.Request(
        f"{url}/api/template",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ws_command(
    msg_type: str,
    *,
    hass_url: str | None = None,
    hass_token: str | None = None,
    timeout: int = 20,
    **fields: Any,
) -> Any:
    """Run a single Home Assistant WebSocket API command (plain ws:// over local/VPN link)."""
    url = (hass_url or os.environ.get("HASS_URL") or "").rstrip("/")
    tok = hass_token or os.environ.get("HASS_TOKEN") or ""
    u = urllib.parse.urlparse(url)
    if u.scheme != "http" or not u.hostname:
        raise RuntimeError("ws_command requires a plain http:// HASS_URL")
    sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
    upgraded = False
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                f"GET /api/websocket HTTP/1.1\r\n"
                f"Host: {u.hostname}:{u.port or 80}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake closed")
            buf += chunk
        head, buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError("websocket handshake refused")
        upgraded = True

        def read_exact(n: int) -> bytes:
            nonlocal buf
            while len(buf) < n:
                chunk = sock.recv(65536)
                if not chunk:
                    raise RuntimeError("websocket closed")
                buf += chunk
            out, buf = buf[:n], buf[n:]
            return out

        def send_frame(opcode: int, payload: bytes) -> None:
            mask = os.urandom(4)
            n = len(payload)
            hdr = bytes([0x80 | opcode]) + (
                bytes([0x80 | n])
                if n < 126
                else bytes([0x80 | 126]) + struct.pack(">H", n)
                if n < 65536
                else bytes([0x80 | 127]) + struct.pack(">Q", n)
            )
            sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

        def send(obj: dict[str, Any]) -> None:
            send_frame(0x1, json.dumps(obj).encode("utf-8"))

        def recv() -> Any:
            data = b""
            while True:
                b1, b2 = read_exact(2)
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                n = b2 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", read_exact(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", read_exact(8))[0]
                mask_key = read_exact(4) if masked else b""
                payload = read_exact(n)
                if masked:
                    payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
                if opcode == 0x9:  # PING -> reply with PONG
                    send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # PONG -> ignore
                    continue
                if opcode == 0x8:  # CLOSE
                    raise RuntimeError("websocket closed by server")
                data += payload
                if b1 & 0x80:
                    return json.loads(data.decode("utf-8"))

        recv()
        send({"type": "auth", "access_token": tok})
        if recv().get("type") != "auth_ok":
            raise RuntimeError("websocket auth failed")
        send({"id": 1, "type": msg_type, **fields})
        while True:
            msg = recv()
            if msg.get("id") == 1 and msg.get("type") == "result":
                if not msg.get("success"):
                    raise RuntimeError(f"{msg_type}: {msg.get('error')}")
                return msg.get("result")
    finally:
        try:
            if upgraded:
                sock.sendall(bytes([0x88, 0x80]) + os.urandom(4))
        except OSError:
            pass
        finally:
            sock.close()
