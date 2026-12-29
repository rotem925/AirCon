# AirCon — bridge between Hisense/Tornado ACs and an MQTT broker

A fork of deiger/AirCon. One Python program (`aircon/`, asyncio) that lets Home Assistant (HA) control
air conditioners (ACs) with Hisense Wi-Fi modules. It runs in a Docker container built from this folder.

## How the parts talk

- The bridge registers with each AC (`PUT`/`POST http://<ac>/local_reg.json`, the "keep-alive").
- The AC then calls the bridge's web server: key exchange, fetch one command, post one value.
- The bridge publishes values to the MQTT broker and reads commands from it. HA only talks to the broker;
  nothing connects to HA directly.

## Rules

- Give each change its own branch, named for the change (e.g. `fix/power-on-keeps-target-temperature`).
  Never push, and never merge to `master`, without asking. Delete the local branch after the merge.
- Never start, build or restart the bridge's container, and never contact a real AC, without asking.
  Tests use the simulated AC only.
- Never print or log an AC key (`lanip_key`), a session key or a password. Tests use made-up values.
- Keep the folder structure and the existing files. Small separate changes, one commit per change,
  each with its tests. Commit messages: `fix: …`, `test: …`, `chore: …`, `docs: …`.
- Write the failing test first, then the fix.

## Must not break

- MQTT topics and payloads: `hisense_ac/<mac>/<property>/status`, `hisense_ac/<mac>/<property>/command`,
  `hisense_ac/<mac>/available/status`, `hisense_ac/LWT`, `homeassistant/climate/<mac>/hvac/config`,
  and the `unique_id` in the discovery message. HA entities depend on them.
- `Notifier._KEEP_ALIVE_INTERVAL = 10.0` and `Notifier._REQUEST_TIMEOUT = 5.0`.
- Pinned versions in `setup.py` (Python 3.10, paho-mqtt 1.6.1, aiohttp 3.10.2).

## Tests

- Run all: `tests/run.sh` (under a minute). One file: `tests/run.sh tests/test_keep_alive.py -v`.
- It builds the image `aircon:test` on top of the bridge's own image `aircon:rotem925` (which must exist
  locally; the first build needs internet), then runs each test file in its own throwaway container with
  no network and the repo mounted read-only. It cannot reach real ACs.
- `tests/fake_ac.py` is the simulated AC, `tests/fake_broker.py` the simulated broker, `tests/conftest.py`
  starts the real bridge against them with shortened timings.
- The other `run.sh`, in the top folder, is the container's start script, not a test script.

## Where things are

- `aircon/__main__.py` — start-up, flags, discovery message. `aircon/settings.py` — the four settings and
  their defaults; each can be overridden by a key of the same name in `options.json`.
- `aircon/notifier.py` — one keep-alive loop per AC and its connection state.
- `aircon/aircon.py` — `Device`: which values are asked, waiting commands and their confirmation.
- `aircon/query_handlers.py` — the web server the ACs call. `aircon/mqtt_client.py` — the MQTT side;
  the MQTT thread only hands messages to the event loop, all AC logic runs on the event loop.
- Design, plan and build notes of the 2026-12 reliability work: `docs/superpowers/specs/`,
  `docs/superpowers/plans/` (the notes file lists known gaps and what to check on real ACs).

## Behaviour to keep in mind

- HA is updated only from what an AC reports, never from a command that was merely sent.
- A command lives 30 seconds; unconfirmed, it is dropped with one WARNING.
- An AC is unavailable after 3 failed keep-alives in a row, then retried at 10 s, 20 s, 40 s … up to 5 min.
- HA shows an AC as available only when the bridge and the AC both say online (`availability_mode: all`).
- INFO logs events only; per-request lines are DEBUG.
