import asyncio
import logging
import time

import aiohttp
import pytest

from aircon.aircon import AcDevice, Device
from aircon.notifier import Notifier
from aircon.settings import Settings
from conftest import (PRODUCT_TIMING, _cleanups, bridge_device, command_topic, questions,
                      start_bridge, status_topic, wait_for, wait_until_quiet, writes)
from fake_ac import FakeAc

SEVEN = {
    't_power', 't_work_mode', 't_temp', 't_fan_speed', 't_fan_power', 'f_temp_in',
    't_control_value'
}


@pytest.fixture
async def device(tmp_path, ac, broker):
  """The running bridge's object for the AC, after the first routine questions."""
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0)
  await wait_until_quiet(ac)
  return bridge_device(ac)


async def add_ac(ac, number) -> FakeAc:
  """One more AC for the same bridge."""
  fake = FakeAc(f'127.0.0.{number}', f'0a1b2c3d4e6{number}', ac.bridge_port)
  await fake.start()
  _cleanups.append(fake.stop)
  return fake


@pytest.fixture
def notifier() -> Notifier:
  """A notifier with one AC, that is not running."""
  notifier = Notifier(8888, Settings(retry_cap=1.0))
  config = FakeAc('127.0.0.2', '0a1b2c3d4e5f', 8888).config
  notifier.register_device(AcDevice(config, notifier.notify))
  return notifier


@pytest.fixture
def real_spacing(monkeypatch) -> None:
  """The time the AC gets after a fetch, as in the product."""
  monkeypatch.setattr(Notifier, '_TIME_TO_HANDLE_REQUESTS', 0.1)


@pytest.fixture
def attempts(monkeypatch) -> list:
  """The time of every keep-alive the bridge sends. A stopped AC can't record them itself."""
  times = []
  perform_request = Notifier._perform_request

  async def recording_perform_request(self, session, config):
    times.append(time.monotonic())
    return await perform_request(self, session, config)

  monkeypatch.setattr(Notifier, '_perform_request', recording_perform_request)
  return times


def requests_since(ac, start):
  return [(when, method) for when, method, _ in ac.requests if when >= start]


def methods_since(ac, start):
  return [method for _, method in requests_since(ac, start)]


def gaps(times):
  return [after - before for before, after in zip(times, times[1:])]


def availability(ac, broker):
  return [payload for topic, payload, _ in broker.published
          if topic == status_topic(ac, 'available')]


async def post_unreadable(ac, message) -> int:
  connector = aiohttp.TCPConnector(local_addr=(ac.ip, 0))
  async with aiohttp.ClientSession(connector=connector) as session:
    url = f'http://127.0.0.1:{ac.bridge_port}/local_lan/property/datapoint.json'
    async with session.post(url, json=message) as resp:
      return resp.status


def test_product_timing():
  assert PRODUCT_TIMING == {
      '_KEEP_ALIVE_INTERVAL': 10.0,
      '_REQUEST_TIMEOUT': 5.0,
      '_TIME_TO_HANDLE_REQUESTS': 0.1,
      '_READBACK_DELAYS': (2.0, 5.0, 10.0)
  }


async def test_dead_ac_does_not_delay_the_others(tmp_path, ac, broker):
  silent_ac, healthy_ac = await add_ac(ac, 3), await add_ac(ac, 4)
  acs = [ac, silent_ac, healthy_ac]
  await start_bridge(tmp_path, acs, broker, retry_cap=1.0)
  for each in acs:
    await wait_until_quiet(each)
  await ac.stop()
  silent_ac.delay = 1.0
  start = time.monotonic()
  await asyncio.sleep(2.5)
  times = [when for when, _ in requests_since(healthy_ac, start)]
  assert len(times) > 7 and max(gaps(times)) < 0.35


async def test_timeout_keeps_the_session(device, ac, broker, broker_last):
  before = len(availability(ac, broker))
  start = time.monotonic()
  ac.delay = 0.5
  await asyncio.sleep(0.3)
  ac.delay = 0
  seen = len(ac.requests)
  await wait_for(lambda: len(ac.requests) >= seen + 3)
  assert set(methods_since(ac, start)) == {'PUT'}
  assert ac.key_exchanges == 1
  assert broker_last(status_topic(ac, 'available')) == b'online'
  assert len(availability(ac, broker)) == before


async def test_error_answer_starts_new_session_at_once(device, ac, broker):
  before = len(availability(ac, broker))
  start = time.monotonic()
  ac.forget_session()
  await wait_for(lambda: ac.key_exchanges == 2, timeout=1)
  requests = requests_since(ac, start)
  post = [method for _, method in requests].index('POST')
  assert requests[post][0] - requests[post - 1][0] < 0.1
  await asyncio.sleep(0.5)
  assert len(availability(ac, broker)) == before  # Neither offline, nor online again.
  assert methods_since(ac, start).count('POST') == 1


async def test_error_answers_get_one_immediate_retry(tmp_path, ac, broker):
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0, offline_after_failures=6)
  await wait_until_quiet(ac)
  start = time.monotonic()
  ac.reject = True
  await wait_for(lambda: methods_since(ac, start).count('POST') >= 4)
  requests = requests_since(ac, start)
  first = [method for _, method in requests].index('POST')
  assert [method for _, method in requests[first:]].count('PUT') == 0
  retries = gaps([when for when, _ in requests[first - 1:]])
  assert retries[0] < 0.1 and min(retries[1:]) > 0.15


async def test_rejected_puts_do_not_cause_a_fast_loop(tmp_path, ac, broker, real_spacing,
                                                      monkeypatch):
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 10.0)
  ac.reject_puts = ac.never_fetch = True
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: ac.requests)
  await asyncio.sleep(1.5)
  # Only the first rejected PUT is followed by a new session at once.
  assert methods_since(ac, 0) == ['POST', 'PUT', 'POST', 'PUT']
  assert ac.key_exchanges == 2


async def test_ac_that_rejects_every_put_becomes_unavailable(tmp_path, ac, broker, broker_last):
  ac.reject_puts = True
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0)
  # Before that it is offline too, because it has no session yet.
  await wait_for(lambda: b'online' in availability(ac, broker))
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'offline')
  assert methods_since(ac, 0) == ['POST', 'PUT'] * 3
  await wait_for(lambda: methods_since(ac, 0).count('POST') >= 7)
  posts = [when for when, method in requests_since(ac, 0) if method == 'POST']
  assert gaps(posts[2:7]) == pytest.approx([0.2, 0.4, 0.8, 1.0], abs=0.15)
  # A registration alone doesn't make it available again.
  assert availability(ac, broker).count(b'online') == 1
  assert broker_last(status_topic(ac, 'available')) == b'offline'
  ac.reject_puts = False
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'online', timeout=3)
  await wait_for(lambda: set(questions(ac)) == SEVEN)


async def test_new_session_resets_the_failures_only_of_an_unavailable_ac(notifier):
  config = notifier._configurations[0]
  for available, failures in ((True, 2), (False, 0)):
    config.device.available = available
    config.has_session, config.failures, config.registered = False, 2, True
    notifier.key_exchanged(config.device)
    assert config.has_session and config.device.available and config.failures == failures


async def test_unavailable_after_three_failures(device, ac, broker, broker_last, attempts, caplog):
  await ac.stop()
  attempts.clear()
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'offline', timeout=3)
  assert len(attempts) == 3
  drops = [r.getMessage() for r in caplog.records if 'dropped' in r.getMessage()]
  assert len(drops) == 1 and 'AC unavailable' in drops[0]
  assert not device.pending and device.commands_queue.empty()


async def test_retry_slows_down_to_the_cap(device, ac, attempts):
  await ac.stop()
  attempts.clear()
  await wait_for(lambda: len(attempts) >= 8, timeout=10)
  assert gaps(attempts[2:8]) == pytest.approx([0.2, 0.4, 0.8, 1.0, 1.0], abs=0.15)


async def test_retry_delay_after_days(notifier):
  config = notifier._configurations[0]
  config.failures = 100000
  assert notifier._delay(config) == 1.0


async def test_values_asked_right_away_on_return(device, ac, broker_last):
  await ac.stop()
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'offline')
  ac.fetched.clear()
  await ac.start()
  await wait_for(lambda: set(questions(ac)) == SEVEN, timeout=3)
  assert broker_last(status_topic(ac, 'available')) == b'online'
  assert ac.key_exchanges == 2
  await asyncio.sleep(0.3)
  assert len(questions(ac)) == 7


async def test_nothing_queued_while_unavailable(tmp_path, ac, broker):
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0, status_interval=0.3)
  await wait_for(lambda: len(questions(ac)) >= 7)
  device = bridge_device(ac)
  await ac.stop()
  await wait_for(lambda: not device.available)
  for _ in range(6):
    assert device.commands_queue.qsize() == 0 and not device.pending
    await asyncio.sleep(0.1)


async def test_lost_key_exchange_is_no_session(tmp_path, ac, broker, broker_last):
  ac.lose_key_exchanges = True
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0)
  await wait_for(lambda: len(ac.requests) >= 5)
  assert set(methods_since(ac, 0)) == {'POST'}
  assert b'online' not in availability(ac, broker)
  # Accepted three times: retried like any unavailable AC.
  assert gaps([when for when, _ in requests_since(ac, 0)][:5]) == pytest.approx(
      [0.2, 0.2, 0.2, 0.4], abs=0.15)
  ac.lose_key_exchanges = False
  await wait_for(lambda: set(questions(ac)) == SEVEN, timeout=3)
  assert broker_last(status_topic(ac, 'available')) == b'online'


async def test_lost_key_exchange_makes_ac_unavailable(device, ac, broker_last):
  ac.lose_key_exchanges = True
  ac.forget_session()
  start = time.monotonic()
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'offline', timeout=3)
  # The PUT that got an error, and two registrations without a key exchange. The third
  # registration goes out when the second one is counted.
  assert methods_since(ac, start)[:3] == ['PUT', 'POST', 'POST']


async def test_command_during_a_key_exchange_is_not_held_up(device, ac, broker, monkeypatch):
  seen = len(ac.requests)
  await wait_for(lambda: len(ac.requests) > seen)
  await asyncio.sleep(0.05)  # The bridge now waits for the short interval, one last time.
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 10.0)
  start = time.monotonic()
  ac.key_exchange_delay = 0.5
  ac.forget_session()
  await wait_for(lambda: 'POST' in methods_since(ac, start))
  await broker.send(command_topic(ac, 't_temp'), '25')  # The AC was told that nothing waits.
  await wait_for(lambda: ac.values['t_temp'] == 25 and not device.pending, timeout=2)
  assert ac.key_exchanges == 2 and len(writes(ac)) == 1
  assert device.available


async def test_ac_that_never_fetches_is_not_flooded(tmp_path, ac, broker, real_spacing,
                                                    monkeypatch):
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 1.0)
  ac.never_fetch = True
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: ac.requests)
  await asyncio.sleep(2)
  assert bridge_device(ac).commands_queue.qsize() == 7
  first = ac.requests[0][0]
  # The new session, the news that questions are waiting, and one normal keep-alive.
  assert len([when for when, _ in requests_since(ac, 0) if when < first + 2]) <= 3


async def test_waiting_questions_are_fetched_without_the_interval(tmp_path, ac, broker,
                                                                  real_spacing, monkeypatch):
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 10.0)
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: ac.requests)
  await wait_for(lambda: set(questions(ac)) == SEVEN, timeout=1.5)
  await asyncio.sleep(0.3)
  # One for the new session, and one for each question.
  assert len(ac.requests) == 8


async def test_ac_gets_time_after_each_fetch(tmp_path, ac, broker, real_spacing, monkeypatch):
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 10.0)  # Only wake-ups send anything.
  # As in the product, a read-back comes later than the time the AC gets after a fetch.
  monkeypatch.setattr(Device, '_READBACK_DELAYS', (0.2, 0.4, 0.8))
  await start_bridge(tmp_path, [ac], broker)
  await wait_until_quiet(ac)
  device = bridge_device(ac)
  await asyncio.sleep(0.2)  # A new command does not wait for the last answer.
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: ac.values['t_temp'] == 25 and not device.pending)
  # The 7 questions, the command, and the question that reads it back.
  assert len(ac.fetch_times) == 9
  pauses = [min(when for when, _ in requests_since(ac, fetch)) - fetch
            for fetch in ac.fetch_times[:-1]]
  assert min(pauses) > 0.08


async def test_burst_of_commands_is_one_keep_alive(device, ac, monkeypatch):
  seen = len(ac.requests)
  await wait_for(lambda: len(ac.requests) > seen)
  await asyncio.sleep(0.05)  # The bridge now waits for the short interval, one last time.
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 10.0)
  ac.never_fetch = True
  start = time.monotonic()
  device.queue_status()
  await asyncio.sleep(0.6)
  assert methods_since(ac, start) == ['PUT']
  assert requests_since(ac, start)[0][0] - start < 0.05  # Nothing was fetched just before.


@pytest.mark.parametrize('answered, has_session, ends_early', [(True, True, True),
                                                               (False, True, False),
                                                               (True, False, False)])
async def test_queued_command_ends_the_wait_only_in_a_working_session(notifier, answered,
                                                                      has_session, ends_early):
  notifier._running = True  # Otherwise anything ends the wait.
  config = notifier._configurations[0]
  config.has_session = has_session
  start = time.monotonic()
  waiting = asyncio.create_task(notifier._wait(config, answered))
  await asyncio.sleep(0.05)
  config.device.queue_read('t_temp')
  await waiting
  assert (time.monotonic() - start < 0.15) == ends_early


async def test_broken_session_gets_a_new_one(device, ac, broker, broker_last, caplog):
  before = len(availability(ac, broker))
  ac.corrupt_session()
  await ac.report('t_temp', 23)
  assert ac.errors == ['The bridge answered 400 to the value of t_temp.']
  await wait_for(lambda: ac.key_exchanges == 2, timeout=2)
  problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
  assert len(problems) == 1 and ac.name in problems[0].getMessage()
  assert not problems[0].exc_info
  await ac.report('t_temp', 22)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'22')
  assert len(availability(ac, broker)) == before


async def test_unreadable_message_breaks_the_session(device, ac, caplog):
  messages = [{'enc': 'AAAA', 'sign': ''}, {'enc': 'A', 'sign': ''},
              {'enc': 'AAAAAAAAAAAAAAAAAAAAAA==', 'sign': 'AAAA'}, {}]
  for count, message in enumerate(messages, start=1):
    assert await post_unreadable(ac, message) == 400
    await wait_for(lambda: ac.key_exchanges == count + 1, timeout=2)
    # Errors only: the third one in a row also makes the AC unavailable, which is a warning.
    problems = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(problems) == count and not problems[-1].exc_info
    await ac.report('t_temp', 24)  # Readable, so the broken sessions are not in a row.
  assert device.available


async def test_session_broken_during_a_request_stays_broken(device, ac, monkeypatch):
  monkeypatch.setattr(Notifier, '_REQUEST_TIMEOUT', 2.0)
  ac.delay = 0.5
  await asyncio.sleep(0.3)
  seen = len(ac.requests)
  await wait_for(lambda: len(ac.requests) > seen)
  assert ac.requests[-1][1] == 'PUT'
  ac.corrupt_session()
  await ac.report('t_temp', 23)
  ac.delay = 0
  seen = len(ac.requests)
  await wait_for(lambda: len(ac.requests) > seen)
  assert ac.requests[seen][1] == 'POST'
  await wait_for(lambda: ac.key_exchanges == 2)


async def test_ac_with_only_broken_sessions_becomes_unavailable(tmp_path, ac, broker, broker_last):
  ac.corrupt_sessions = True
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0)
  await wait_for(lambda: methods_since(ac, 0).count('POST') >= 6, timeout=10)
  posts = [when for when, method in requests_since(ac, 0) if method == 'POST']
  assert gaps(posts[:6]) == pytest.approx([0.2, 0.2, 0.2, 0.4, 0.8], abs=0.15)
  # A registration alone doesn't make it available again.
  assert [p for p in availability(ac, broker) if p == b'online'] == [b'online']
  assert broker_last(status_topic(ac, 'available')) == b'offline'
  ac.corrupt_sessions = False
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24', timeout=3)
  assert broker_last(status_topic(ac, 'available')) == b'online'
  await wait_for(lambda: bridge_device(ac).commands_queue.empty())


async def test_silent_ac_gets_new_sessions_slowly(tmp_path, ac, broker, broker_last):
  ac.corrupt_sessions = True
  await start_bridge(tmp_path, [ac], broker, retry_cap=1.0)
  await wait_for(lambda: b'online' in availability(ac, broker))
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'offline')
  start = time.monotonic()
  ac.corrupt_sessions = False
  ac.silent_properties = SEVEN  # The AC fetches the questions, but answers none.
  ac.fetched.clear()
  await wait_for(lambda: methods_since(ac, start).count('POST') >= 5, timeout=10)
  # Each session: the 7 questions, and one keep-alive that shows that none was answered.
  assert methods_since(ac, start)[:37] == (['POST'] + ['PUT'] * 8) * 4 + ['POST']
  assert len(questions(ac)) == 7 * 4 and set(questions(ac)) == SEVEN
  # Two waits per session: until that keep-alive, and from there to the next session.
  posts = [when for when, method in requests_since(ac, start) if method == 'POST']
  assert gaps(posts[:5]) == pytest.approx([0.2 + 0.4, 0.4 + 0.8, 0.8 + 1.0, 1.0 + 1.0], abs=0.3)
  assert broker_last(status_topic(ac, 'available')) == b'offline'
  ac.silent_properties = set()
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'online', timeout=4)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')


async def test_session_is_given_up_only_after_the_ac_had_time_to_answer(notifier):
  config = notifier._configurations[0]
  config.has_session, config.broken_sessions = True, 3
  config.device.queue_read('t_temp')

  class Answer:
    status = 202

    async def __aenter__(self):
      config.device.next_command()  # The AC can fetch before its answer gets here.
      return self

    async def __aexit__(self, *args):
      pass

  class Session:

    def request(self, *args, **kwargs):
      return Answer()

  await notifier._perform_request(Session(), config)
  assert config.has_session and config.broken_sessions == 3
  await notifier._perform_request(Session(), config)
  assert not config.has_session and config.broken_sessions == 4


async def test_readable_message_resets_the_broken_sessions(device, ac, broker):
  before = len(availability(ac, broker))
  for count in range(2, 6):  # More broken sessions than it takes to become unavailable.
    ac.corrupt_session()
    await ac.report('t_temp', 23)
    await wait_for(lambda: ac.key_exchanges == count, timeout=2)
    await ac.report('t_temp', 22)
    # An accepted keep-alive, so the failures are not in a row either.
    await wait_for(lambda: ac.requests[-1][1] == 'PUT')
    await asyncio.sleep(0.05)
  assert len(availability(ac, broker)) == before and device.available


async def test_only_a_readable_message_resets_the_broken_sessions(notifier):
  config = notifier._configurations[0]
  device = config.device

  def new_session():
    config.registered = True
    notifier.key_exchanged(device)

  new_session()
  notifier.session_broken(device)
  new_session()
  assert config.broken_sessions == 1
  notifier.session_readable(device)
  assert config.broken_sessions == 0 and device.available


async def test_broken_session_counts_once(notifier):
  config = notifier._configurations[0]
  config.has_session = True
  config.device.available = True
  for _ in range(5):
    notifier.session_broken(config.device)
  assert config.failures == 1 and not config.has_session
  assert config.device.available


async def test_broken_session_as_third_failure_makes_ac_unavailable(notifier):
  config = notifier._configurations[0]
  config.has_session = True
  config.failures = 2
  config.device.available = True
  config.device.queue_status()
  notifier.session_broken(config.device)
  assert not config.device.available and config.device.commands_queue.empty()


async def test_crashed_loop_restarts_alone(tmp_path, ac, broker, caplog, monkeypatch):
  other_ac = await add_ac(ac, 3)
  await start_bridge(tmp_path, [ac, other_ac], broker)
  await wait_until_quiet(ac)
  await wait_until_quiet(other_ac)
  perform_request = Notifier._perform_request
  crashes = []

  async def crash_once(self, session, config):
    if config.device.ip_address == ac.ip and not crashes:
      crashes.append(time.monotonic())
      raise RuntimeError('made up')
    return await perform_request(self, session, config)

  monkeypatch.setattr(Notifier, '_perform_request', crash_once)
  start = time.monotonic()
  await wait_for(lambda: crashes)
  await wait_for(lambda: len(requests_since(ac, crashes[0])) >= 3)
  assert len([r for r in caplog.records if r.exc_info]) == 1
  assert max(gaps([when for when, _ in requests_since(other_ac, start)])) < 0.35
  assert ac.key_exchanges == other_ac.key_exchanges == 1


async def test_crashed_loop_of_an_unavailable_ac_restarts_slowly(notifier, monkeypatch):
  notifier._configurations[0].failures = 5
  crashes = []

  async def crash(self, session, config):
    crashes.append(time.monotonic())
    raise RuntimeError('made up')

  monkeypatch.setattr(Notifier, '_perform_request', crash)
  loop = asyncio.create_task(notifier.start(None))
  await wait_for(lambda: len(crashes) >= 3)
  loop.cancel()
  assert gaps(crashes[:3]) == pytest.approx([0.8, 0.8], abs=0.15)


def test_available_is_published_on_a_change_only(notifier):
  device = notifier._configurations[0].device
  published = []
  device.add_property_change_listener(lambda mac, name, value, retain: published.append(value))
  for value in (False, True, True, False, False):
    device.available = value
  assert published == ['online', 'offline']
  device.republish()
  device.republish()
  assert published == ['online', 'offline', 'offline', 'offline']
