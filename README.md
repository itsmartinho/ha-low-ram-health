# ha-low-ram-health

Single-template, zero-dependency Home Assistant health monitor built for **2 GB Raspberry Pi 4** hosts.

## Why This Exists

Polling `/api/states` on a Home Assistant instance with 2,000+ entities serializes ~1 MB of JSON on every check and spikes memory on low-RAM boards. `ha-low-ram-health` uses **one targeted `POST /api/template` request (~15 KB)** over an explicit watchlist, plus a minimal stdlib WebSocket helper (`ws_command`) for endpoints like `repairs/list_issues`.

### Key Features
- **~65× smaller payload** than `/api/states` (`POST /api/template` with explicit entity IDs and 1-level group expansion).
- **Latched safety alarms:** water-leak / smoke alerts only clear when the sensor explicitly reads `off` (`unknown` or `unavailable` never silently clears an active alarm).
- **Restart-tolerant offline checks:** battery sensors reporting `unknown` after a reboot are not falsely flagged as dead; `unavailable` triggers only after 2 consecutive checks.
- **Pi memory guard:** alerts when `sensor.memory_free` stays below threshold across 2 checks.
- **Quiet battery tracking:** logs low batteries (≤10%) in `state.json` for a weekly digest instead of spamming alerts.

## Quick Start

```bash
cp watchlist.example.json watchlist.json
export HASS_URL="http://192.0.2.10:8123"
export HASS_TOKEN="your-long-lived-access-token"
export ALERT_WEBHOOK_URL="https://example.com/webhook"  # optional

python3 ha_low_ram_health.py --watchlist watchlist.json --dry-run
python3 ha_low_ram_health.py --watchlist watchlist.json --state ~/.cache/ha-health/state.json
```

## Library Usage

```python
from ha_template import fetch_states, ws_command

snap = fetch_states(["sensor.memory_free", "binary_sensor.kitchen_water_leak"])
repairs = ws_command("repairs/list_issues")
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
