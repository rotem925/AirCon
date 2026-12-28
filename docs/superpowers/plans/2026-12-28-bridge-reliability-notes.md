# Bridge reliability: what was decided while building, and what is left

Written 2026-12-28, when the code on `develop` passed its final review (129 tests). It records the
decisions made during the build that are not in the design doc, the known gaps, and what to check on the
first run against real ACs. The design doc is `docs/superpowers/specs/2026-12-28-bridge-reliability-design.md`.

## Where the code differs from the design doc

- **Telling the AC that items are waiting** (design: "stays as it is"). The old code contacted the AC every
  0.1 s while more than one item waited, without limit. Now the bridge contacts the AC when something is
  queued, or 0.1 s after the AC fetched an item while more are waiting; otherwise at the normal 10 s.
- **A command is confirmed only after the AC fetched it.** A matching report before the fetch confirms nothing.
- **A new session counts only when the AC's key exchange completed.** Until then the AC is not available.
- **Failures are counted in three ways** (`aircon/notifier.py`, comment table at the top): keep-alives with
  no answer, sessions whose messages the bridge cannot read, and keep-alives the AC rejects. Each reaches
  the limit of 3 and then the slow retry.
- **`availability_mode: all`** was added to the discovery message (owner's decision): HA shows an AC as
  available only when the bridge and the AC both say online.
- **A control value of 0 is ignored** (an AC that uses separate values may answer 0 for it).
- **Discovery** no longer logs or prints the account password, the access token or an AC key.
- **Tests** run each test file in its own container in parallel (`tests/run.sh`).

## What the first run against the real ACs showed (2026-12-28)

- **An AC needs time to apply a command.** The 2016-firmware AC returned the old value when asked 0.2 s
  after a write, and had applied it about a second later. The bridge now waits before it reads back:
  2 s after the AC fetched the command, then 5 s and 10 s later if the value is still different
  (`Device._READBACK_DELAYS`), and only then sends the command once more. This replaces "asks once"
  in the design doc.
- **One item per contact:** each AC fetches exactly one item when told that something is waiting.
- **No AC here has `t_control_value`.** The 2018 firmware answers that question with status 404 and the
  2016 firmware with 500; all use separate values.
- **A module that cannot reach its cloud reports stale values.** With the internet blocked on the
  router, the 2018-firmware modules answered every question with the last state set over the LAN: a
  change made with the IR remote never showed, and the room temperature did not move for 14 hours. The
  old code got the same answers. Minutes after the block was lifted the modules connected to the cloud
  (TCP 80/443, UDP 55055/55056) and began reporting the real state by themselves. The 2016 firmware
  reports remote changes by itself even while blocked. Whether a module needs the cloud once after
  power-up or all the time is not known yet.
- **ACs send values the bridge does not model** (`t_IAB`, `t_IBC`, `f_e_inhight`, `version`,
  `hardware_type`, `oem_host_version`). They are ignored and logged once as information.
- Two ACs with a weak Wi-Fi link dropped off the network for 10 to 60 s every few minutes, with or
  without the bridge running.

## Check on the first run against real ACs (log level DEBUG for the first minutes)

1. What the AC reports right after a write. If the read-back 0.1 s later still returns the old value, every
   command is written twice and logged "dropped" although it worked.
2. Whether a read-back merely echoes what was written (try a temperature change in fan mode).
3. What an AC that uses separate values answers for `t_control_value`: nothing, an error, or 0.
4. Requests per AC for one status round: 1 `POST` or `PUT`, then 7 × (`PUT` + fetch + report) in about a
   second, then one `PUT` per 10 s.
5. Whether the AC fetches one item per contact or empties the queue by itself.
6. Whether a real AC answers `404` to a `PUT` without a session, and does a key exchange after every `POST`.

## Known gaps (none blocks the first run)

- An AC that accepts a new session but never answers a keep-alive (timeout) switches between available and
  unavailable about every 55 s and never reaches the slow retry. Traffic is no higher than for a healthy AC.
- An AC that stayed available and gets a new session (for example after a short power cut) is not asked
  for its values at once; HA can show the old values for up to 10 minutes.
- An AC that answered nothing after three unreadable sessions and then reports by itself becomes available
  only at the next retry (up to 5 minutes).
- An AC in that same state that accepts keep-alives but never fetches is contacted every 10 s, as before.
- In control-value mode a second command merges with a waiting one and restarts its 30 seconds, so the
  first change can take effect up to about 60 s after HA sent it (accepted by the owner).
- A repeated command that arrives after the first was confirmed is sent again (harmless).
- If the answer to an AC's command fetch is lost, the AC can stay "available" while commands are dropped
  after 30 s. Not checked by design.
- aiohttp re-sends a `PUT` once when a reused connection is reset, so one keep-alive can be two connections.
- A raw `t_control_value` command without change flags is confirmed by any report. HA never sends one.
- `t_temp_heatcold` ON in control-value mode is partly sent and logged as "Ignored" (was so before).
- `run.sh` still passes the MQTT password and the app password on the command line (was so before).
- There is no `.dockerignore`: the image also contains `tests/` and `docs/`.
- Tests: some upper-bound timing assertions can fail on a loaded machine; one rare failure when the
  simulated AC stops (`test_unavailable_and_back_logged_once_each`); the simulated AC applies a write at
  once and fetches one item per contact, which are assumptions about the real firmware.

## Decisions taken during the build (from the build log)

- Ruling 1: FakeBroker and FakeAc run on their own background thread with their own event loop; their async methods stay awaitable from the test loop (wrapped futures) — the old bridge blocks its loop for 1 s at a time and real ACs/broker are separate processes anyway — cost if wrong: harness rework in Task 1 only.
- Ruling 2: models — T1, T3, T6, T7 implementers on opus (protocol fake, threads, shared command state); T2, T4, T5, T8, T9 on sonnet; reviewers sonnet except T1/T6/T7 on opus.
- Ruling 3: spec says one lost message breaks the session; in fact AES-CBC recovers after one bad message. The spec's rule stands (signature failure = one failure + new session at next keep-alive) — it is what the owner approved and costs one key exchange on a rare event — if wrong: an unneeded key exchange; report to owner at the end.
- Ruling 4: commit attribution lines — each implementer uses the lines its own session specifies (they name the model that did the work); no more amending — cost if wrong: mixed co-author lines in local history.
- Ruling 5: suite time — tests/run.sh will run each test file in its own container in parallel (each container has its own loopback, so the fixed 127.0.0.x:80 addresses don't clash); "about a minute" then applies to the wall-clock of tests/run.sh. Carried into Task 5's dispatch as a separate `test:` commit — the serial suite would pass a minute by Task 6 — cost if wrong: harness tweak to redo.
- Ruling 6: (concern 1, Review Focus 5) a repeated command that arrives after the first was already confirmed is sent again — skipping it on the stored state could suppress a needed command when the stored state is stale (remote change within the 10-minute window) — cost if wrong: one harmless duplicate write.
- Ruling 7: (concern 2, plan rule 4) a report confirms a waiting command only after the AC fetched it; a matching report before the fetch does nothing and the command is still sent — removes the out-of-order-answer risk at the cost of one redundant write — plan rule 4 amended; sent to the implementer before review.
- Ruling 8 (Task 7): a new session (POST) counts as established only when the AC's key exchange has completed; `available` turns true then. If no key exchange has completed by the next keep-alive, that is one failure and the next attempt is POST again — closes "registration ok, key exchange failed, AC silently without session" found in Task 3 — cost if wrong: an AC that key-exchanges slower than 10 s would be re-registered once.
- Ruling 9 (concern 1): broken sessions are counted on their own — the count resets only when a message from the AC passes the signature check, not on a successful registration; at `offline_after_failures` in a row the AC becomes unavailable with the normal slow retry — spec says "three in a row make the AC unavailable"; otherwise an AC with unreadable messages gets a key exchange every ~10 s forever while shown available — cost if wrong: an AC with a real key problem shows unavailable (correct anyway).
- Ruling 10 (concern 2, TELL OWNER): the 0.1 s re-notify polling is replaced by event-driven re-notify: after a 202 the next attempt comes when woken or after the normal interval; wake sources are "something was queued" and "the AC just fetched an item and more are waiting". An AC that answers 202 but never fetches is then contacted once per wake/interval, not 10 times a second (today's code does that forever, a plausible freeze contributor). Deviates from the spec line "the way the AC is told that commands are waiting stays as it is", in favour of spec goal 1 (less traffic) — cost if wrong: slower delivery of several waiting items on a real AC; visible at once in testing step 2.
- Ruling 11: after a fetch-triggered wake the bridge waits the old 0.1 s (`_TIME_TO_HANDLE_REQUESTS`) before the next registration — never tighter with the AC than the old code — sent to the implementer before review — cost if wrong: 0.1 s per waiting item.
- Ruling 12: `failures` resets to 0 only on a `202` to a `PUT` on an established session, or when an unavailable AC comes back (session established while unavailable). A new session for an AC that is still available keeps the count. The immediate retry is given back only after a `PUT` got `202`. So an AC that rejects every PUT reaches the limit and gets the slow retry — spec "3 failures in a row" — cost if wrong: such an AC flaps available/unavailable once per retry cycle.
- Ruling 13: R11 means what was built — the 0.1 s pause applies when the AC fetched an item and more are waiting; a command queued after the last fetch, and a keep-alive due by the interval, are not spaced (the old code had no pause there either).
- Ruling 14: discovery.py DEBUG lines log the account password, access token and each AC's lanip_key (pre-existing). The "no key or password in a log line" rule covers them: fix in Task 8 with a test, before review — cost if wrong: less detail when debugging discovery.
- Ruling 15: fix-wave scope — both Importants, the cheap safety/test guards and the two maintainability items (owner asked for maintainable code); left out: issue 3 flapping, issue 4 questions on every new session, issue 6-8, issue 10 tolerances, issue 12 fake fidelity — bounded traffic or no user effect; cost if wrong: they stay as known gaps in the report.

## Small findings the reviews set aside

- Task 1: minor (deferred): implementer ran one read-only `docker run --network none` on aircon:rotem925 to print versions (not allowed image; nothing touched).
- Task 1: test_baseline.py:44 values.update equals fake defaults (does nothing).
- Task 1: off / fan_only baseline tests don't assert `not ac.errors`.
- Task 1: fake_ac forget_session only on key-exchange error status, not on timeout/refused — may matter for Task 7 tests; carry pointer to Task 7.
- Task 1: fake_broker unsupported packet raises silently inside the connection task.
- Task 1: pytest.ini `testpaths` has no effect (plan-mandated, harmless).
- Task 2: test_run_sh_without_new_keys_is_unchanged checks only the end of the command line (plan-mandated).
- Task 2: tests/test_settings.py:65 line is 103 chars (> column_limit 100).
- Task 4: aircon.py update_property stores t_control_value before deriving; a control value with an unknown enum raises partway, and the next identical report marks all controlled properties as reported (defaults could be published). Pointer carried to Task 5.
- Task 4: republish() can publish the running work mode after a lone t_power=off report while the stored control value still says on (get_power precedence, pre-existing).
- Task 4: test_reconnect_announces_online_and_state does not pin the publish order on connect.
- Task 5: an unreadable control value is logged only the first time; the identical repeat is accepted silently and marks t_control_value reported. Carried to Task 6: such a repeat must not confirm a command.
- Task 5: tests/run.sh `-[km]*` misses `--keyword=`/`--markexpr=` long forms.
- Task 5: tests/run.sh Ctrl-C leaves test containers running until they finish.
- Task 5: test_unknown_property_report_is_ignored does not assert the log line; unknown-IP test does not assert "no state change".
- Task 6: pre-existing — t_temp_heatcold ON in control-value mode is partly queued then fails on t_sleep, logged as "Ignored".
- Task 6: in control-value mode a later command merges into the waiting one and renews its lifetime, so an older change can run up to ~60 s after HA sent it (30 s is not strict per value).
- Task 6: raw t_control_value command without change flags has empty `expected` -> any readable control report confirms it; also replaces a waiting merged command.
- Task 6: t_temp_heatcold ON (control-value mode) logs "Ignored" although part is sent (pre-existing).
- Task 6: no final question if a command expires while its resend is unfetched (fetched reset); `pending.fetched or attempts == 2` would match the spec more exactly.
- Task 6: _DEVICE_CONFIG duplicated in two test files; no test for `off` while a mode command waits (and the reverse).
- Task 7: aiohttp re-sends an idempotent PUT once when a reused connection is reset — one keep-alive can be two connections. Unchanged.
- Task 7: after 3 broken sessions, if the AC fetches the 7 questions but none of its answers arrives, it can stay unavailable until it reports by itself (routine questions are skipped while unavailable). Fix idea: after a 202 to PUT, queue_status() if still unavailable and queue empty.
- Task 7: a crashed AC loop restarts after 10 s even when the AC is unavailable (should use _delay).
- Task 7: an AC that accepts every POST but times out on every PUT flaps online/offline under ruling 12(b); attempts stay 10 s apart, never reaches the slow schedule (read, not tested).
- Task 7: `free_port` can pick a port that is taken before the bridge binds it — 1 failure in 20 runs of the keep-alive file.
- Task 7: POST accepted but PUT never answered (timeout) -> AC flaps online/offline, ~4 requests per 45 s, never reaches the slow schedule (ruling 12(b) resets failures; rejected_puts does not count timeouts).
- Task 8: a real new session on an AC that stayed available can be logged only at DEBUG if it drops again before any readable message (notifier.py logged_session damping); add a comment or fix.
- Task 8: mqtt_client.py:74 DEBUG "MQTT message Topic" line has the MAC, not device.name.
- Task 8: no logging test for a second cycle (AC down-up-down; broker lost after a successful connect) — the reset of logged_unavailable / _logged_outage is untested.
- Task 9: a report of t_control_value == 0 (first report, stored default None) derives and publishes decoded zeros (power off, t_temp 0 ...), now retained; with t_control_value asked last of the 7, an AC that uses separate values and reports 0 could show zeros in HA until the next round. Fix idea: skip deriving when the control value is 0 (the rest of the code treats a falsy control value as "not used").
