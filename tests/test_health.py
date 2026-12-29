"""Unit tests for ha-low-ram-health."""
from __future__ import annotations

import unittest

import ha_low_ram_health as health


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


if __name__ == "__main__":
    unittest.main()
