# Bridge reliability: design

> What changed while building and on the first run against real ACs is in
> `docs/superpowers/plans/2026-12-28-bridge-reliability-notes.md`. Where the two differ, the notes are right.

Date: 2026-12-28. Branch: `develop` (local only, never pushed until the owner says so).

## Why

The bridge connects 8 Tornado ACs to Home Assistant (HA) through an MQTT broker. Six of the ACs
(2018 "hisense ameba" Wi-Fi firmware) freeze one by one: they stay on the Wi-Fi but refuse
connections. The theory, not proven, is that the bridge's traffic causes this. The goal is a bridge
that talks to the ACs as little as it can, never shows HA something that did not happen, and keeps
working when one AC or the broker goes away. Success is two weeks with no frozen AC.

How the parts talk (this does not change):

- The bridge registers with each AC (`PUT`/`POST http://<ac>/local_reg.json`, the "keep-alive").
- The AC then calls the bridge's web server: key exchange, fetch one command, post one value.
- The bridge publishes values to the MQTT broker and reads commands from it. HA only talks to the
  broker. Nothing connects to HA directly.

## Goals

1. Less traffic to each AC.
2. HA shows only what an AC has confirmed.
3. One dead AC, or a broker outage, does not disturb the rest.
4. The code stays maintainable (see Constraints).

## Not in this work

- No Slack message for a dropped command (log line only).
- No "AC answers keep-alives but not value questions" check.
- No removal of the HA automation `HA - Restart Tornado AC on Startup` (owner decides later).
- No dependency upgrades (Python 3.10, paho-mqtt 1.6.1, aiohttp 3.10.2 stay), no new features
  (e.g. horizontal swing), no merge of the original project (deiger/AirCon).
- Device types other than the AC (`FglDevice`, `FglBDevice`, `HumidifierDevice`) keep today's
  behaviour wherever a change below is written for the AC.

## Would make it a failure

- An MQTT topic, payload format or `unique_id` changes: the owner's HA entities, automations and
  dashboards must keep working untouched.
- The 5-second request timeout in `notifier.py` is lost.
- A command runs long after it was sent.
- An AC key (`lanip_key`) or the MQTT password appears in a log, test, doc or commit.

## Constraints

- Keep the folder structure and the existing files. No rewrite, no restructuring.
- Small separate changes: one commit per problem, each with its own tests.
- New settings in one place, with defaults, so `options.json` needs no edit.
- Tests run against a simulated AC only. The real ACs are used only with the owner's OK. A freeze
  test is running: the container must not be started without asking.

## Approaches considered

- **Fix the fork in place (chosen by the owner).** Each problem is fixed where it is; one structural
  change only (a keep-alive loop per AC). Each fix can be tested and judged on its own.
- **Move to the original project and patch it.** Rejected by the owner: problems 1-4 exist there
  too, and one dead AC can hold up the others.
- **Rewrite the bridge.** Rejected: breaks the structure rule, and after two weeks nobody could say
  which change stopped the freezing.
- **Replace the Wi-Fi modules with ESP32s.** The fallback if the ACs freeze with the bridge off.

## Decisions (made by the owner)

### 1. MQTT no longer blocks the program

Today `mqtt_loop` (`__main__.py`) calls `mqtt_client.loop()`, which blocks everything for up to 1
second out of every 2. Change: the MQTT library runs its own background thread (`loop_start()`),
and `mqtt_loop` is removed.
Alternative not taken: one thread, with the event loop watching the MQTT socket (more code, and
reconnect written by hand).

### 2. Ask the AC for 7 values, not 45

Today `queue_status` (`aircon.py`) queues a question for every field (45 for an AC) every 10
minutes. Change: for an AC ask only `t_power`, `t_work_mode`, `t_temp`, `t_fan_speed`,
`t_fan_power`, `f_temp_in`, `t_control_value`. Interval stays 10 minutes and becomes a setting.
A value an AC sends on its own is still accepted. The other values stay at their defaults in
`/hisense/status`; nothing of the owner's reads them.

### 3. HA is updated only from the AC's answer

Today `command_handler` (`query_handlers.py`) updates the stored value, and so HA, when the AC
fetches the command. Change:

- Fetching a command no longer updates anything.
- Right after the AC fetches a command, the bridge asks the AC for that value back, ahead of the
  routine questions.
- The stored value and HA change only when the AC reports the value.
- Commands sent in quick succession build on each other: a new command is built on top of the
  commands still waiting, not on the last confirmed state. This happens daily (HA sends mode and
  then temperature back to back).

Alternative not taken: update at once and let the read-back correct it.

### 4. A command lives 30 seconds

Today a queued command waits forever. Change:

- A command is confirmed when the AC reports the value it asked for.
- If the AC reports a different value, the command is sent once more.
- 30 seconds after the bridge received it (a setting), an unconfirmed command is dropped, with one
  warning line in the log naming the AC, the value and the reason. HA keeps showing the real state.
- A newer command for the same value replaces an older one that is still waiting.

Why not longer: HA does not send actions to an unavailable entity, so a long lifetime would not
save a scheduled command during a drop; it would only let commands run late.

### 5. Keep-alive per AC, patient with a silent AC

Today (`notifier.py`) all ACs share one round, one failure throws the session away, and a frozen AC
is retried every 10 seconds forever. Change:

- Each AC has its own keep-alive loop and its own connection state. A slow or dead AC never delays
  another.
- No answer (timeout, connection error): keep the session and try again at the normal 10 seconds.
- The AC answers with an error: start a new session at once.
- 3 failures in a row: the AC is published as unavailable and its session is dropped.
- While unavailable: retry after 10 s, 20 s, 40 s ... up to every 5 minutes (a setting), for as
  long as it takes. The first success returns it to normal.
- When an AC becomes available (also the first time after start), the bridge asks for its 7 values
  right away. Routine questions are not queued for an unavailable AC.
- The 10-second interval, the 5-second timeout and the way the AC is told that commands are waiting
  stay as they are.

### 6. Reconnect to the MQTT broker

Today nothing reconnects. Change:

- The background thread from decision 1 reconnects by itself.
- On every connect the bridge subscribes (as today), publishes `online` on its status topic,
  publishes the discovery messages, and publishes each AC's availability and current values.
- If the broker is not up when the bridge starts, the bridge waits and retries instead of crashing.

### 7. Log events, not requests

Today, at the owner's level INFO, every value, MQTT message and web request is a line, and a frozen
AC adds two error lines every 10 seconds. Change:

- INFO: bridge start with the list of ACs; an AC becoming unavailable or available (once per
  change); a new session; a command received, confirmed or dropped (dropped is WARNING); broker
  connection lost or restored; errors.
- DEBUG: everything per request, including retries of an unavailable AC and the web server's
  access lines.
- The size cap is in the owner's `compose.yml` (done, outside this repo). The bridge writes no
  log files.

### 8. Values survive an HA restart

Today values are published without "retain", so after an HA restart the broker has nothing to give
HA. Change: publish the AC values with "retain". Topics and payloads stay the same.
Alternative not taken: republish when HA publishes `online` on `homeassistant/status`.

## My calls (not discussed; the owner can overrule)

- **One thread owns the AC logic.** The MQTT thread only hands each incoming message to the event
  loop; all queueing, state and publishing decisions run there. This removes the thread risk of
  decision 1 without adding locks. `Notifier.notify()` looks up the event loop in a way that fails
  off the main thread and is fixed as part of this.
- **Only real values are published.** A value is published (decisions 6 and 8) only after the AC
  has reported it since the bridge started. Otherwise HA would get the built-in defaults (power on,
  27 °C). The original project hit exactly this.
- **Settings:** status interval (600 s), command lifetime (30 s), failures before unavailable (3),
  retry cap (300 s). Defaults live in one place in the code; each can be overridden by an optional
  key in `options.json`, read in `run.sh` the way `port` is today.
- **Tests:** `pytest` in a new `tests/` folder, with a simulated AC that speaks the AC's side of the
  protocol (registration, key exchange, fetching commands, posting values, real encryption) and can
  be told to: use `t_control_value` or separate values, ignore a command, report a different value,
  stop answering, answer slowly, or forget its session. A fake broker or a stubbed MQTT client for
  the MQTT side. Test tools are not added to the image's runtime requirements.
- **A session the bridge cannot read is a broken session.** The encryption runs as one stream per
  session, so one lost message puts the AC and the bridge out of step. Decision 5 keeps a session
  through timeouts, so this could otherwise last for days with the AC shown as available. When a
  message from an AC fails the signature check, it counts as one keep-alive failure and the next
  keep-alive starts a new session. Three in a row make the AC unavailable, like any other failure.
- **Read-back questions.** The bridge asks for the value once after each time the AC fetches the
  command (so at most twice per command). When a command is dropped after the AC fetched it, the
  bridge asks for the value one more time, so HA shows what the AC really has.
- **A command for an unavailable AC** is dropped at once, with the same warning line.
- **Where tests run:** in a throwaway container made from the bridge's own image (same Python and
  library versions), with no network and the repo mounted read-only. It cannot reach the ACs and it
  is not the `tornadoac` container.
- **Left alone:** the unused `$SYS/broker/log/M/subscribe` code in `mqtt_client.py`, the version
  number, the HTTP endpoints `/hisense/status` and `/hisense/command`.

## Not knowable without the real ACs

- Whether the owner's ACs take commands through `t_control_value` or through separate values. Both
  must work and both are tested.
- How long the AC firmware keeps a session after a missed keep-alive. If it forgets quickly, the
  bridge loses a few seconds before starting a new session.
- What exactly an AC reports after a command. The first real run (step 2 below) checks this before
  the two-week test starts.

## Left to the builder

Names, where each piece of state lives inside the existing files, how the simulated AC is built,
how waiting commands are stored, and the exact log wording.

## Testing order

1. Simulated AC only: every decision above has tests; all pass.
2. With the owner's OK: build and start with compose; check on/off, mode, temperature, fan and
   swing from HA, and a change made with the remote.
3. Two weeks without a freeze. Then the owner decides about merging to `master`.

Way back: switch the repo to `master` and rebuild.
