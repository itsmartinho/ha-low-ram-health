"""Unit tests for ha-low-ram-health."""
from __future__ import annotations

import json
import socket
import struct
import threading
import unittest

import ha_low_ram_health as health
import ha_template


def _ws_server_frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    if n < 126:
        return bytes([0x80 | opcode, n]) + payload
    return bytes([0x80 | opcode, 126]) + struct.pack(">H", n) + payload


def _read_ws_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    def rx(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    b1, b2 = rx(2)
    opcode = b1 & 0x0F
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack(">H", rx(2))[0]
    mask = rx(4) if (b2 & 0x80) else b""
    payload = rx(n)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


class LowRamHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wl = {
            "memory_free_entity": "sensor.memory_free",
            "safety_entities": ["binary_sensor.kitchen_leak"],
            "battery_entities": ["sensor.door_battery"],
        }

    def test_safety_latch_and_recovery(self) -> None:
        s1, a1 = health.evaluate_snapshot(
            {"now": "2026-01-01T00:00:00Z", "states": {"binary_sensor.kitchen_leak": {"state": "on"}}},
            self.wl,
            {},
        )
        self.assertEqual([a["level"] for a in a1], ["critical"])
        self.assertIn("binary_sensor.kitchen_leak", s1["active_safety"])

        # Unknown does NOT clear an active safety alarm
        s2, a2 = health.evaluate_snapshot(
            {"now": "2026-01-01T00:15:00Z", "states": {"binary_sensor.kitchen_leak": {"state": "unknown"}}},
            self.wl,
            s1,
        )
        self.assertEqual(a2, [])
        self.assertIn("binary_sensor.kitchen_leak", s2["active_safety"])

        # Explicit 'off' clears and emits recovery
        s3, a3 = health.evaluate_snapshot(
            {"now": "2026-01-01T00:30:00Z", "states": {"binary_sensor.kitchen_leak": {"state": "off"}}},
            self.wl,
            s2,
        )
        self.assertEqual([a["level"] for a in a3], ["recovery"])
        self.assertEqual(s3["active_safety"], {})

    def test_low_ram_alerts_on_second_consecutive_hit(self) -> None:
        snap = {"now": "2026-01-01T00:00:00Z", "states": {"sensor.memory_free": {"state": "120.5"}}}
        s1, a1 = health.evaluate_snapshot(snap, self.wl, {}, min_free_mib=150.0)
        self.assertEqual(a1, [])
        _, a2 = health.evaluate_snapshot(snap, self.wl, s1, min_free_mib=150.0)
        self.assertEqual([a["key"] for a in a2], ["low_ram"])

    def test_low_battery_tracked_quietly(self) -> None:
        snap = {"now": "2026-01-01T00:00:00Z", "states": {"sensor.door_battery": {"state": "8"}}}
        s1, a1 = health.evaluate_snapshot(snap, self.wl, {}, low_battery_pct=10.0)
        self.assertEqual(a1, [])
        self.assertEqual(s1["low_batteries"], {"sensor.door_battery": 8.0})

    def test_nonfinite_values_are_ignored_and_do_not_reset_low_ram(self) -> None:
        low_snap = {"now": "2026-01-01T00:00:00Z", "states": {"sensor.memory_free": {"state": "100.0"}}}
        s1, _ = health.evaluate_snapshot(low_snap, self.wl, {}, min_free_mib=150.0)
        nan_snap = {
            "now": "2026-01-01T00:05:00Z",
            "states": {"sensor.memory_free": {"state": "nan"}, "sensor.door_battery": {"state": "inf"}},
        }
        s2, _ = health.evaluate_snapshot(nan_snap, self.wl, s1, min_free_mib=150.0)
        self.assertIsNone(s2["memory_free_mib"])
        self.assertEqual(s2["miss_counts"]["low_ram"], 1)
        self.assertEqual(s2["low_batteries"], {})
        # Strict JSON serialization must succeed without NaN/Infinity tokens
        json.dumps(s2, allow_nan=False)

    def test_ws_command_handles_server_ping_before_result(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        seen_pong: list[bytes] = []

        def serve() -> None:
            conn, _ = srv.accept()
            with conn:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                conn.sendall(_ws_server_frame(0x1, json.dumps({"type": "auth_required"}).encode()))
                _read_ws_client_frame(conn)  # auth
                conn.sendall(_ws_server_frame(0x1, json.dumps({"type": "auth_ok"}).encode()))
                _read_ws_client_frame(conn)  # command
                # Send PING before result and verify client sends PONG
                conn.sendall(_ws_server_frame(0x9, b"hb"))
                op, pong_payload = _read_ws_client_frame(conn)
                if op == 0xA:
                    seen_pong.append(pong_payload)
                conn.sendall(_ws_server_frame(0x1, json.dumps({"id": 1, "type": "result", "success": True, "result": {"ok": 1}}).encode()))

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            res = ha_template.ws_command("ping_test", hass_url=f"http://127.0.0.1:{port}", hass_token="tok", timeout=5)
            self.assertEqual(res, {"ok": 1})
            t.join(timeout=2)
            self.assertEqual(seen_pong, [b"hb"])
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
