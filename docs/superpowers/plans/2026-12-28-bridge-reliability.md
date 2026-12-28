# Bridge Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the AC bridge talk to each AC as little as possible, show Home Assistant only what an AC confirmed, and keep working when one AC or the MQTT broker goes away.

**Architecture:** The existing files stay. One thread (the asyncio event loop) owns all AC logic; the MQTT library runs in its own thread and only hands messages over. Each AC gets its own keep-alive loop and its own waiting-command state inside `Device`.

**Tech Stack:** Python 3.10, asyncio, aiohttp 3.10.2, paho-mqtt 1.6.1, pycryptodome 3.20.0 (all unchanged); pytest + pytest-asyncio for tests only.

**Spec:** `docs/superpowers/specs/2026-12-28-bridge-reliability-design.md` — read it first.

## Global Constraints

- Branch `develop` only. Never push. Never commit to the `/opt` repo.
- Never start, restart or build the `tornadoac` container or image, never run `dstart`/`dupdate`, never restart Home Assistant, never send anything to a real AC (`192.168.*`). Tests run only through `tests/run.sh` (no network).
- MQTT topics, payload formats and `unique_id` must not change: `hisense_ac/<mac>/<property>/status`, `hisense_ac/<mac>/<property>/command`, `hisense_ac/<mac>/available/status`, `hisense_ac/LWT`, `homeassistant/climate/<mac>/hvac/config`.
- Keep `Notifier._KEEP_ALIVE_INTERVAL = 10.0` and `Notifier._REQUEST_TIMEOUT = 5.0`.
- No dependency changes in `setup.py`. No restructuring, no renames, no cleanup outside the task.
- Never read or print `/opt/tornadoac/config`. Tests use made-up keys. No `lanip_key` or MQTT password in a log line, test, doc or commit.
- One commit per task, message `fix: <what>` / `test: <what>` / `chore: <what>` like the existing history, made with
  `git -c user.name=Rotem -c user.email="$(git -C /opt config user.email)" commit`, ending with the session's attribution lines.
- Two-space indentation, as in the existing code (`.style.yapf`).
- A test that touches timing uses the fast values from `tests/conftest.py`; the whole suite must finish in about a minute.

## Review Focus

1. A request to the bridge's web server from an IP that is not a configured AC → an error status, no traceback, no state change (Task 5).
2. An MQTT command with a payload that can't be parsed (`abc` for temperature, an unknown mode) or for an unknown MAC → one log line, ignored, the bridge keeps running (Task 6).
3. The broker rejects the login → one error line per attempt, no crash, nothing published, keeps retrying (Task 4).
4. An AC reports a property name or value the bridge doesn't know → logged, no waiting command is confirmed by it, the next report is handled normally (Task 5).
5. HA sends the same command twice within a second → the AC receives it once, and it is confirmed once (Task 6).

---

## File map

| File | Change |
|---|---|
| `aircon/settings.py` (new) | The four settings and their defaults |
| `aircon/aircon.py` | `Device`: which values to ask, waiting commands, confirmation, reported values |
| `aircon/query_handlers.py` | `command_handler` and `property_update_handler` call the new `Device` methods; unknown IP; signature failure |
| `aircon/notifier.py` | One keep-alive loop per AC |
| `aircon/mqtt_client.py` | Background thread, hand-over to the event loop, publishing on connect, retain |
| `aircon/__main__.py` | Wiring, flags, `build_discovery_config`, log setup; `mqtt_loop` removed |
| `run.sh` | Optional settings from `options.json` |
| `tests/` (new) | `Dockerfile`, `run.sh`, `pytest.ini`, `conftest.py`, `fake_ac.py`, `fake_broker.py`, `test_*.py` |

---

### Task 1: Test harness and baseline

**Files:**
- Create: `tests/Dockerfile`, `tests/run.sh`, `tests/pytest.ini`, `tests/conftest.py`, `tests/fake_ac.py`, `tests/fake_broker.py`, `tests/test_baseline.py`

**Interfaces:**
- Produces `tests/run.sh [pytest args]`:
  ```bash
  #!/bin/bash
  set -e
  cd "$(dirname "$0")/.."
  sudo docker build -q -t aircon:test tests/
  sudo docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src \
    aircon:test python -m pytest -c tests/pytest.ini -p no:cacheprovider "$@"
  ```
  `tests/Dockerfile`: `FROM aircon:rotem925` + `RUN pip install pytest==8.3.4 pytest-asyncio==0.24.0` + `ENTRYPOINT []`. `tests/pytest.ini`: `asyncio_mode = auto`, `testpaths = tests`.
- Produces `tests/fake_ac.py`:
  ```python
  class FakeAc:
    def __init__(self, ip: str, mac: str, bridge_port: int, mode: str = 'control_value')  # or 'separate'
    config: dict                      # what Device.create() takes; temp_type 'C'; made-up lanip_key
    values: Dict[str, Any]            # what the AC has now, by property name
    ignore_commands: bool             # fetches a command, does not apply it
    report_instead: Dict[str, Any]    # reports this value for the property instead of the real one
    silent_properties: Set[str]       # questions it never answers
    delay: float                      # seconds before it answers /local_reg.json
    requests: List[Tuple[float, str, str]]   # (time.monotonic(), method, path) received on /local_reg.json
    fetched: List[dict]               # decrypted `data` of every command it fetched
    key_exchanges: int
    async def start(self) -> None     # listens on (ip, 80)
    async def stop(self) -> None      # connection refused, like a frozen AC
    def forget_session(self) -> None  # answers PUT with 404 until the next POST
    def corrupt_session(self) -> None # its next posts fail the bridge's signature check
    def press_remote(self, name: str, value) -> None   # changes `values`, reports nothing
    async def report(self, name: str, value) -> None   # posts a value on its own
  ```
  It speaks the AC's side exactly as `aircon/query_handlers.py` and `aircon/config.py` expect: after a `POST /local_reg.json` it does the key exchange; after a registration with `notify: 1` it fetches **one** command from `/local_lan/commands.json`; for a `cmds` entry it posts the value to `/local_lan/property/datapoint.json`; for a `properties` entry it applies the value (in `control_value` mode a `t_control_value` write changes only the fields whose change flag is set, see `aircon/control_value.py`). Its HTTP client binds to its own `ip`, because the bridge identifies an AC by `request.remote`. ACs use `127.0.0.2`, `127.0.0.3`, ….
- Produces `tests/fake_broker.py` — a minimal MQTT 3.1.1 QoS-0 broker on asyncio (CONNECT, SUBSCRIBE, PUBLISH, PINGREQ, DISCONNECT):
  ```python
  class FakeBroker:
    port: int
    published: List[Tuple[str, bytes, bool]]   # topic, payload, retain — in order
    retained: Dict[str, bytes]
    subscriptions: Set[str]
    connects: int
    reject_login: bool
    async def start(self) -> None
    async def stop(self) -> None               # closes the client connection too
    async def send(self, topic: str, payload: str) -> None   # deliver to the bridge
  ```
- Produces `tests/conftest.py`:
  - autouse fixture patching `Notifier._get_local_ip` to return `'127.0.0.1'` (no network in the container), `Notifier._KEEP_ALIVE_INTERVAL = 0.2`, `Notifier._REQUEST_TIMEOUT = 0.2`.
  - `async def start_bridge(tmp_path, acs: List[FakeAc], broker: Optional[FakeBroker], **flags) -> asyncio.Task` — writes each `ac.config` to a file and runs the real `aircon.__main__.run()` with an `argparse.Namespace` (`port`, `config`, `mqtt_host='127.0.0.1'`, `mqtt_port`, `mqtt_user=None`, `mqtt_client_id=None`, `mqtt_topic='hisense_ac'`, `mqtt_discovery_prefix='homeassistant'`, plus `flags`). Cancelled at teardown.
  - `async def wait_for(predicate, timeout: float = 5.0) -> None` — polls every 10 ms, fails the test on timeout.
  - `MAC`/topic helpers: `status_topic(ac, prop)`, `command_topic(ac, prop)`.

- [ ] **Step 1: Write the fakes, the fixtures and `tests/test_baseline.py`** — these pin what must not break and pass on today's code:

```python
async def test_discovery_message_unchanged(bridge_one_ac):
  cfg = json.loads(broker.retained[f'homeassistant/climate/{ac.mac}/hvac/config'])
  assert cfg['unique_id'] == ac.mac
  assert cfg['device']['identifiers'] == [f'hisense_ac_{ac.mac}']
  assert cfg['mode_command_topic'] == f'hisense_ac/{ac.mac}/t_work_mode/command'
  assert cfg['temperature_state_topic'] == f'hisense_ac/{ac.mac}/t_temp/status'
  assert cfg['current_temperature_topic'] == f'hisense_ac/{ac.mac}/f_temp_in/status'
  assert cfg['fan_mode_state_topic'] == f'hisense_ac/{ac.mac}/t_fan_speed/status'
  assert cfg['swing_mode_state_topic'] == f'hisense_ac/{ac.mac}/t_fan_power/status'
  assert cfg['availability'] == [{'topic': 'hisense_ac/LWT'}, {'topic': f'hisense_ac/{ac.mac}/available/status'}]
  assert cfg['modes'] == ['off', 'fan_only', 'heat', 'cool', 'dry', 'auto']

async def test_ac_value_reaches_broker(bridge_one_ac):      # payload formats
  ac.values.update(t_power=1, t_work_mode=2, t_temp=24, t_fan_speed=0)   # via control value in that mode
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  assert broker_last(status_topic(ac, 't_work_mode')) == b'cool'
  assert broker_last(status_topic(ac, 't_fan_speed')) == b'auto'
  assert broker.retained[f'hisense_ac/{ac.mac}/available/status'] == b'online'
  assert broker.retained['hisense_ac/LWT'] == b'online'

@pytest.mark.parametrize('mode', ['control_value', 'separate'])
async def test_command_reaches_ac(mode, ...):
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: ac.values['t_temp'] == 25)          # decoded from the control value in that mode

async def test_work_mode_off_turns_power_off(...):   # 'off' on t_work_mode/command -> AC power off, t_work_mode/status == b'off'
async def test_fan_only_payload(...):                # 'fan_only' -> AC mode FAN, status payload b'fan_only'
```

- [ ] **Step 2: Run** `tests/run.sh tests/test_baseline.py -v` — Expected: all PASS on the unchanged code. If one fails, the fake is wrong: fix the fake, not the bridge.
- [ ] **Step 3: Commit** `test: simulated AC, simulated broker and baseline tests`.

### Task 2: Settings in one place

**Files:** Create `aircon/settings.py`, `tests/test_settings.py`. Modify `aircon/__main__.py` (`ParseArguments`, `run`), `run.sh`.

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class Settings:
    status_interval: float = 600.0       # seconds between routine value questions
    command_lifetime: float = 30.0       # seconds before an unconfirmed command is dropped
    offline_after_failures: int = 3      # keep-alive failures in a row before "unavailable"
    retry_cap: float = 300.0             # longest gap between attempts on an unavailable AC
  ```
- `ParseArguments` gains `--status_interval`, `--command_lifetime`, `--offline_after_failures`, `--retry_cap`, each `default=None`. `Settings.from_args(parsed_args) -> Settings` uses the dataclass default for every `None`/missing attribute.
- `run()` builds `settings = Settings.from_args(parsed_args)` once (later tasks pass it on).
- `run.sh` adds a flag only when the key exists in `options.json` (keys named like the flags), so the defaults live only in `settings.py`.

- [ ] **Step 1: Failing tests** in `tests/test_settings.py`:

```python
def test_defaults():
  assert Settings() == Settings(600.0, 30.0, 3, 300.0)
def test_from_args_overrides_only_given():
  assert Settings.from_args(Namespace(status_interval=120.0)) == Settings(120.0, 30.0, 3, 300.0)
def test_run_sh_passes_only_present_keys(tmp_path):
  # options.json with port, log_level, mqtt_host and "command_lifetime": 20; PATH has a fake `python` that prints its arguments
  assert '--command_lifetime 20' in out and '--status_interval' not in out and '--retry_cap' not in out
def test_run_sh_without_new_keys_is_unchanged(tmp_path):
  assert out.strip().endswith(f'--config {cfg}/config_a.json --type ac')
```
- [ ] **Step 2:** `tests/run.sh tests/test_settings.py -v` → FAIL (no module `aircon.settings`).
- [ ] **Step 3:** Implement as in Interfaces.
- [ ] **Step 4:** `tests/run.sh` → all PASS.
- [ ] **Step 5: Commit** `chore: settings in one place, optional keys in options.json`.

### Task 3: Problem 1 — MQTT in its own thread

**Files:** Modify `aircon/mqtt_client.py`, `aircon/__main__.py`, `aircon/notifier.py`. Test: `tests/test_mqtt_thread.py`.

**Interfaces:**
- Produces `MqttClient.start(self, loop: asyncio.AbstractEventLoop, host: str, port: int) -> None`: stores `loop`, `reconnect_delay_set(min_delay=1, max_delay=60)`, `connect_async(host, port)`, `loop_start()`. Called from `run()` in place of `connect()`; `mqtt_loop` and its `gather` entry are deleted.
- `on_connect` and `on_message` (MQTT thread) do exactly one thing: `self._loop.call_soon_threadsafe(...)` with `self._on_connected()` / `self._handle_message(topic: str, payload: bytes)`. Those two run on the event loop and hold today's bodies of `mqtt_on_connect` / `mqtt_on_message`. Everything `run()` publishes after `connect()` today (the `online` message, the discovery messages) moves into `_on_connected()`, so it also works when the broker comes up late; Task 4 extends it.
- Extract from `run()`: `build_discovery_config(device: Device, mqtt_topics: dict) -> dict` in `__main__.py`, content unchanged; `MqttClient.__init__` gains `discovery_messages: List[Tuple[str, str]]` (topic, JSON payload).
- `Notifier.notify()` no longer calls `asyncio.get_event_loop()`; it is only ever called on the event loop now (Task 7 reshapes it).

- [ ] **Step 1: Failing tests**

```python
async def test_bridge_answers_while_mqtt_idle(bridge_one_ac):
  # 15 GETs of /hisense/status, one after another
  assert max(durations) < 0.2            # today: up to 1 s
async def test_command_handled_on_event_loop_thread(bridge_one_ac, monkeypatch):
  # record threading.get_ident() inside Device.queue_command
  await broker.send(command_topic(ac, 't_temp'), '25'); await wait_for(lambda: seen)
  assert seen[0] == threading.get_ident()
async def test_bridge_starts_while_broker_is_down(tmp_path):
  # start the bridge with the broker stopped
  await wait_for(lambda: ac.key_exchanges == 1)       # ACs are served without a broker
  await broker.start(); await wait_for(lambda: broker.connects == 1, timeout=5)
  assert broker.retained['hisense_ac/LWT'] == b'online'
  assert f'homeassistant/climate/{ac.mac}/hvac/config' in broker.retained
```
- [ ] **Step 2:** run → FAIL (first: duration; third: `run()` raises `ConnectionRefusedError`).
- [ ] **Step 3:** Implement. **Step 4:** `tests/run.sh` → all PASS, baseline included.
- [ ] **Step 5: Commit** `fix: MQTT runs in its own thread and no longer blocks the bridge`.

### Task 4: Problem 6 — reconnect to the broker

**Files:** Modify `aircon/mqtt_client.py`, `aircon/aircon.py`. Test: `tests/test_mqtt_reconnect.py`.

**Interfaces:**
- Produces `Device.republish(self) -> None`: publishes the AC's availability, then every value the AC has reported since the bridge started, through the same path as a normal update (so `t_work_mode` is `off` when the power is off). `Device` keeps the set of reported property names; a property is "reported" when an AC report sets it, directly or through `t_control_value`.
- `_on_connected()` does, in order: subscribe (as today), publish `online` retained on the LWT topic, publish the discovery messages retained, `device.republish()` for every device.
- `on_connect` with `rc != 0`: log one ERROR with paho's `connack_string(rc)`, do nothing else. `on_disconnect` with `rc != 0`: one WARNING.

- [ ] **Step 1: Failing tests**

```python
async def test_reconnect_announces_online_and_state(bridge_one_ac):
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  await broker.stop(); broker.published.clear(); broker.retained.clear(); await broker.start()
  await wait_for(lambda: broker.connects == 2, timeout=5)
  await wait_for(lambda: broker.retained.get('hisense_ac/LWT') == b'online')
  assert f'hisense_ac/{ac.mac}/t_temp/command' in broker.subscriptions
  assert f'homeassistant/climate/{ac.mac}/hvac/config' in broker.retained
  assert broker_last(f'hisense_ac/{ac.mac}/available/status') == b'online'
  assert broker_last(status_topic(ac, 't_temp')) == b'24'
async def test_change_during_outage_published_after_reconnect(...):
  # broker down; ac.press_remote('t_temp', 22) and the AC reports it; broker up -> t_temp status == b'22'
async def test_defaults_never_published(tmp_path):
  ac.silent_properties = set(ALL)        # AC registers but reports nothing
  await wait_for(lambda: broker_last(f'hisense_ac/{ac.mac}/available/status') == b'online')
  assert not [t for t, _, _ in broker.published if t.endswith('/t_power/status') or t.endswith('/t_temp/status')]
async def test_rejected_login_keeps_retrying(tmp_path, caplog):          # Review Focus 3
  broker.reject_login = True
  await wait_for(lambda: broker.connects >= 2, timeout=6)
  assert not broker.published and not bridge_task.done()
  assert any(r.levelname == 'ERROR' for r in caplog.records)
```
- [ ] **Step 2:** run → FAIL. **Step 3:** Implement. **Step 4:** `tests/run.sh` → all PASS.
- [ ] **Step 5: Commit** `fix: reconnect to the MQTT broker and publish the state again on every connect`.

### Task 5: Problems 2 and 3 groundwork, then Problem 2 — ask for 7 values

**Files:** Modify `aircon/aircon.py`, `aircon/query_handlers.py`, `aircon/__main__.py`. Test: `tests/test_status_questions.py`.

**Interfaces:**
- Produces on `Device`:
  - `status_properties(self) -> List[str]` — base class: every field name (today's behaviour for the other device types). `AcDevice.STATUS_PROPERTIES = ('t_power', 't_work_mode', 't_temp', 't_fan_speed', 't_fan_power', 'f_temp_in', 't_control_value')`.
  - `queue_read(self, name: str, priority: int = 100) -> None` — queues one question unless the same question is already waiting.
  - `queue_status(self) -> None` — `queue_read` for each of `status_properties()`.
  - `next_command(self) -> Optional[dict]` — what `command_handler` sends to the AC; `None` when nothing waits. `command_handler` becomes `command['data'] = device.next_command() or {}` (the `updater` call stays inside `next_command` until Task 6 removes it).
  - `handle_report(self, name: str, value) -> None` — what `property_update_handler` calls in place of `update_property` (marks the property reported, then updates).
- `query_status_device(device, settings)` sleeps `settings.status_interval`; the `qsize() > 10` guard stays until Task 7.
- `QueryHandlers`: a request whose `request.remote` is not a configured AC gets `404` (`web.HTTPNotFound`), logged once per IP at WARNING.

- [ ] **Step 1: Failing tests**

```python
SEVEN = {'t_power', 't_work_mode', 't_temp', 't_fan_speed', 't_fan_power', 'f_temp_in', 't_control_value'}
async def test_ac_is_asked_seven_values(bridge_one_ac):
  await wait_for(lambda: len(questions(ac)) >= 7); await asyncio.sleep(0.5)
  assert set(questions(ac)) == SEVEN and len(questions(ac)) == 7
async def test_interval_is_a_setting(tmp_path):        # status_interval=1.5
  await asyncio.sleep(3.7); assert questions(ac).count('t_power') == 3     # at 0 s, 1.5 s and 3 s
async def test_value_sent_unasked_is_accepted(bridge_one_ac):
  await ac.report('f_humidity', 40)
  assert (await get_status(ac))['f_humidity'] == 40
def test_other_device_types_ask_everything():
  assert len(FglDevice(FGL_CONFIG, lambda *a: None).status_properties()) == len(fields(FglProperties))
async def test_request_from_unknown_ip_is_refused(bridge_one_ac):      # Review Focus 1, client bound to 127.0.0.99
  assert resp.status == 404 and not any(r.exc_info for r in caplog.records)
async def test_unknown_property_report_is_ignored(bridge_one_ac):      # Review Focus 4
  await ac.report('t_made_up', 1); await ac.report('t_temp', 23)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'23')
```
- [ ] **Step 2:** run → FAIL (45 questions; KeyError → 500). **Step 3:** Implement. **Step 4:** `tests/run.sh` → all PASS.
- [ ] **Step 5: Commit** `fix: ask each AC for the 7 values Home Assistant uses`.

### Task 6: Problems 3 and 4 — confirmed commands with a lifetime

Two commits in this task (one per problem); the state they share is designed once here.

**Files:** Modify `aircon/aircon.py`, `aircon/query_handlers.py`, `aircon/mqtt_client.py`. Tests: `tests/test_command_confirm.py`, `tests/test_command_lifetime.py`.

**Interfaces:**
- Produces in `aircon/aircon.py`:
  ```python
  @dataclass
  class PendingCommand:
    name: str                 # the property written to the AC: 't_control_value' or e.g. 't_temp'
    command: Dict             # what the AC fetches
    expected: Dict[str, Any]  # logical property -> typed value that confirms it, e.g. {'t_power': Power.ON, 't_temp': 24}
    attempts: int = 1         # 2 after it was sent once more
    fetched: bool = False
    timer: Optional[asyncio.TimerHandle] = None
  ```
  `Device.pending: Dict[str, PendingCommand]`, keyed by `name`; at most one per written property.
- Rules, all on the event loop:
  1. `queue_command` creates or **replaces** `pending[name]`. A replaced command is never handed to the AC (`next_command` skips queue entries that are no longer `pending[name]`). In control-value mode every logical change merges into the one `pending['t_control_value']`: `expected` is the union, newest wins.
  2. **Building on waiting commands:** every `set_*` in `AcDevice` takes its base from `_control_base()`: the waiting `t_control_value` with its change flags **kept** if one is waiting, otherwise `control_value.clear_up_change_flags(stored value)`. (Clearing the flags of a waiting change would make the AC skip it.) `set_work_mode` uses the same base.
  3. `next_command()` marks a write as `fetched` and calls `queue_read(name, priority=20)` — ahead of routine questions (100), behind other writes (10). No stored value changes here; the `updater` field and its call are removed.
  4. `handle_report(name, value)`: after the update, if `pending[name]` exists — all `expected` equal the stored values → confirmed (INFO), remove, cancel timer. Not equal and `fetched` and `attempts == 1` → `attempts = 2`, `fetched = False`, queue the command again. Not equal and `fetched` and `attempts == 2` → drop, reason "AC reported a different value". Not `fetched` → nothing.
  5. **Lifetime (Problem 4):** `queue_command` starts `loop.call_later(settings.command_lifetime, ...)` from the first time the command was received (a replacement keeps a fresh 30 s; a resend does not extend it). On expiry → drop, reason "not confirmed in time".
  6. `_drop(pending, reason)`: one WARNING naming `self.name`, the `expected` values and the reason; remove; cancel timer; if it was `fetched`, `queue_read(name, priority=20)` once so HA gets the real value.
  7. `Device.drop_all(reason: str) -> None` drops every waiting command and empties the question queue. `queue_command` on a device that is not `available` drops at once with reason "AC unavailable".
- `Device.__init__` and `Device.create` gain `settings: Settings = Settings()`.
- `MqttClient._handle_message`: unknown MAC or a payload `queue_command` rejects → one WARNING, nothing queued, no exception escapes.

- [ ] **Step 1: Failing tests for Problem 3** (`tests/test_command_confirm.py`, each for both AC modes unless noted)

```python
async def test_ha_not_updated_when_ac_ignores_command(...):
  ac.ignore_commands = True; await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: writes(ac)); await asyncio.sleep(0.5)
  assert broker_last(status_topic(ac, 't_temp')) == b'24'
async def test_ha_updated_only_after_ac_answer(...):
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'25')
  assert ac.fetched.index(first_write) < ac.fetched.index(first_question_after_it)
async def test_read_back_goes_ahead_of_routine_questions(...):
  # 7 routine questions waiting, then a command: the question fetched right after the write is the read-back
async def test_quick_commands_build_on_each_other(...):
  ac.values.update(t_power=0, t_work_mode=1, t_temp=27)
  await broker.send(command_topic(ac, 't_work_mode'), 'cool'); await broker.send(command_topic(ac, 't_temp'), '24')
  await wait_for(lambda: (ac.values['t_power'], ac.values['t_work_mode'], ac.values['t_temp']) == (1, 2, 24))
  assert broker_last(status_topic(ac, 't_work_mode')) == b'cool' and broker_last(status_topic(ac, 't_temp')) == b'24'
async def test_same_command_twice_is_sent_once(...):          # Review Focus 5
  assert len(writes(ac)) == 1 and confirmed_log_lines == 1
```
- [ ] **Step 2:** run → FAIL. **Step 3:** Implement rules 1–4. **Step 4:** `tests/run.sh` → all PASS (update the two baseline tests only if they asserted the old "update at fetch" timing).
- [ ] **Step 5: Commit** `fix: Home Assistant is updated only from the AC's answer`.

- [ ] **Step 6: Failing tests for Problem 4** (`tests/test_command_lifetime.py`, `command_lifetime=1.0`)

```python
async def test_unconfirmed_command_dropped_after_lifetime(..., caplog):
  await ac.stop(); await broker.send(command_topic(ac, 't_temp'), '25'); await asyncio.sleep(1.3)
  assert not device.pending
  assert [r for r in caplog.records if r.levelname == 'WARNING' and ac.name in r.message and '25' in r.message]
  await ac.start(); await asyncio.sleep(1.0); assert not writes(ac)        # never runs late
async def test_different_value_is_sent_once_more_then_dropped(...):
  ac.report_instead['t_temp'] = 24; await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: not device.pending); assert len(writes(ac)) == 2
async def test_newer_command_replaces_waiting_one(...):
  ac.delay = 0.15; await broker.send(..., '24'); await broker.send(..., '25')
  await wait_for(lambda: ac.values['t_temp'] == 25); assert [w for w in writes(ac) if temp_of(w) == 24] == []
async def test_dropped_command_asks_for_the_value_once_more(...):
  # ac.ignore_commands, silent on the first two read-backs -> after the drop exactly one more question for that property
async def test_command_for_unavailable_ac_dropped_at_once(...):
async def test_bad_payload_and_unknown_mac_are_ignored(..., caplog):       # Review Focus 2
  await broker.send(command_topic(ac, 't_temp'), 'abc'); await broker.send('hisense_ac/000000000000/t_temp/command', '25')
  await broker.send(command_topic(ac, 't_temp'), '25'); await wait_for(lambda: ac.values['t_temp'] == 25)
```
- [ ] **Step 7:** run → FAIL. **Step 8:** Implement rules 5–7. **Step 9:** `tests/run.sh` → all PASS.
- [ ] **Step 10: Commit** `fix: a command is dropped after 30 seconds without confirmation`.

### Task 7: Problem 5 — one keep-alive loop per AC

**Files:** Modify `aircon/notifier.py`, `aircon/aircon.py`, `aircon/query_handlers.py`, `aircon/__main__.py`. Test: `tests/test_keep_alive.py`.

**Interfaces:**
- `Notifier.__init__(self, port: int, settings: Settings = Settings())`. `Notifier.notify(self, device: Device) -> None` wakes that AC's loop only; `Device` calls its listener with `self`. `Notifier.start(session)` runs one task per registered AC; an exception in one task is logged and that task restarts, the others are untouched.
- Per-AC state lives in `_NotifyConfiguration`: `failures: int`, `has_session: bool`, `wake: asyncio.Event`. One loop per AC:

| Result of a keep-alive | What happens |
|---|---|
| `202` | `failures = 0`, `has_session = True`. If the AC was unavailable (also the first time): `device.available = True`, then `device.queue_status()`. Next attempt: after 0.1 s if more than one item waits (as today), else when woken or after 10 s. |
| The AC answers, not `202` | `has_session = False`, `failures += 1`; next attempt at once, as `POST` (one immediate retry only; after that the normal wait). |
| No answer (timeout, connection error) | `failures += 1`, session kept; next attempt after 10 s, wake-ups ignored. |
| `failures` reaches `settings.offline_after_failures` | `device.available = False`, `has_session = False`, `device.drop_all('AC unavailable')`. Waits become 10 s, 20 s, 40 s … capped at `settings.retry_cap`. |

  Method is `PUT` when `has_session`, else `POST`. The JSON body and headers stay as today, built per request (no shared dict changed by several loops).
- Produces `Notifier.session_broken(self, device: Device) -> None`: counts one failure and clears `has_session`, at most once per session. `property_update_handler` calls it (through a callback given to `QueryHandlers`) when the signature check fails.
- `query_status_device` queues only while `device.available`; its `qsize() > 10` guard is removed.
- `Device.available` publishes only on a change.

- [ ] **Step 1: Failing tests** (interval and timeout are 0.2 s in tests; `retry_cap=1.0`)

```python
async def test_dead_ac_does_not_delay_the_others(tmp_path):
  await ac1.stop(); gaps = keep_alive_gaps(ac2, seconds=3)
  assert max(gaps) < 0.35
async def test_timeout_keeps_the_session(...):
  ac.delay = 0.5; await asyncio.sleep(0.3); ac.delay = 0
  await wait_for(lambda: methods_since(ac, t0)[-1] == 'PUT'); assert ac.key_exchanges == 1
  assert broker_last(available_topic(ac)) == b'online'
async def test_error_answer_starts_new_session_at_once(...):
  ac.forget_session(); await wait_for(lambda: ac.key_exchanges == 2, timeout=1)
  assert b'offline' not in payloads(available_topic(ac))
async def test_unavailable_after_three_failures(...):
  await ac.stop(); await wait_for(lambda: broker_last(available_topic(ac)) == b'offline', timeout=3)
  assert attempts_before_offline == 3
async def test_retry_slows_down_to_the_cap(...):
  # gaps between attempts on the stopped AC, from the third failure on: about 0.2, 0.4, 0.8, 1.0, 1.0 (each within 0.15 s)
async def test_values_asked_right_away_on_return(...):
  await ac.start(); await wait_for(lambda: set(questions_since(ac, t_back)) == SEVEN, timeout=3)
async def test_nothing_queued_while_unavailable(...):
  assert device.commands_queue.qsize() == 0 and not device.pending
async def test_broken_session_gets_a_new_one(...):
  ac.corrupt_session(); await ac.report('t_temp', 23)
  await wait_for(lambda: ac.key_exchanges == 2, timeout=2)
```
- [ ] **Step 2:** run → FAIL. **Step 3:** Implement. **Step 4:** `tests/run.sh` → all PASS.
- [ ] **Step 5: Commit** `fix: keep-alive per AC, session kept on a timeout, slow retry of an unavailable AC`.

### Task 8: Problem 7 — log events, not requests

**Files:** Modify `aircon/__main__.py`, `aircon/notifier.py`, `aircon/query_handlers.py`, `aircon/mqtt_client.py`, `aircon/aircon.py`. Test: `tests/test_logging.py`.

**Interfaces:**
- INFO: bridge start (one line with the AC names); AC available; new session; command received / confirmed; broker connected. WARNING: AC unavailable; command dropped; broker connection lost. ERROR: as today. Every line about an AC contains `device.name`.
- DEBUG: every per-request line (`Decrypted: …`, `Encrypting: …`, `MQTT message …`, `[KeepAlive] …`, each retry of an unavailable AC, `Unsupported update message`).
- The web server's access log is on only at DEBUG: `web.AppRunner(app, access_log=<logger or None>)`.

- [ ] **Step 1: Failing tests**

```python
async def test_info_has_no_per_request_lines(bridge_one_ac, caplog):      # caplog at INFO, 2 s with two status rounds
  assert not [r for r in caplog.records if r.name == 'aiohttp.access']
  assert not [r for r in caplog.records if 'Decrypted' in r.message or 'KeepAlive' in r.message or 'MQTT message' in r.message]
async def test_unavailable_and_back_logged_once_each(..., caplog):
  # AC stopped through 6 retries, then started
  assert len(lines(caplog, 'WARNING', ac.name, 'unavailable')) == 1 and len(lines(caplog, 'INFO', ac.name, 'available')) == 1
async def test_command_lines(..., caplog):   # one "received" and one "confirmed" INFO line naming the AC and the value
async def test_debug_shows_requests(..., caplog):    # caplog at DEBUG -> a 'Decrypted' line exists
async def test_no_secret_in_any_log(..., caplog):    # DEBUG
  assert ac.config['lanip_key'] not in caplog.text
```
- [ ] **Step 2:** run → FAIL. **Step 3:** Implement. **Step 4:** `tests/run.sh` → all PASS.
- [ ] **Step 5: Commit** `fix: log events at INFO, per-request lines only at DEBUG`.

### Task 9: Problem 8 — values survive a Home Assistant restart

**Files:** Modify `aircon/aircon.py` (`_notify_listeners` default). Test: `tests/test_retain.py`.

- [ ] **Step 1: Failing test**

```python
async def test_values_are_retained(bridge_one_ac):
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  value_publishes = [(t, r) for t, _, r in broker.published if t.startswith(f'hisense_ac/{ac.mac}/') and t.endswith('/status')]
  assert value_publishes and all(r for _, r in value_publishes)
  assert broker.retained[status_topic(ac, 't_temp')] == b'24'
```
- [ ] **Step 2:** run → FAIL. **Step 3:** value publishes use `retain=True`. **Step 4:** `tests/run.sh` → all PASS.
- [ ] **Step 5: Commit** `fix: publish AC values retained, so they survive a Home Assistant restart`.

### Task 10: Finish

- [ ] **Step 1:** `tests/run.sh -q` → all PASS, and the run takes about a minute or less.
- [ ] **Step 2:** `bash -n run.sh` and `git status --short` (clean) and `git log --oneline master..develop` (one commit per task).
- [ ] **Step 3:** Stop. Report to the owner. Building the image and starting the container (testing step 2 in the spec) happen only with the owner's OK.
