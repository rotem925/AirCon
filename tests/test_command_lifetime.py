import asyncio
import logging

import pytest

from aircon.aircon import AcDevice, Device
from aircon.settings import Settings
from conftest import (answer_read_backs, bridge_device, command_topic, is_write, questions,
                      start_bridge, status_topic, wait_for, wait_until_quiet, writes, written_name,
                      written_temps)

both_modes = pytest.mark.parametrize('mode', ['control_value', 'separate'])

_DEVICE_CONFIG = {
    'name': 'Test AC',
    'app': 'tornado-us',
    'model': 'AEH-W4A1',
    'sw_version': 'test 1.0',
    'mac_address': '0a1b2c3d4e5f',
    'ip_address': '127.0.0.2',
    'lanip_key': 'made-up-key-for-tests',
    'lanip_key_id': 1234,
}


@pytest.fixture
async def device(tmp_path, ac, broker) -> Device:
  """The running bridge's object for the AC, after the first routine questions."""
  await start_bridge(tmp_path, [ac], broker, command_lifetime=1.0)
  await wait_until_quiet(ac)
  ac.fetched.clear()
  return bridge_device(ac)


@pytest.fixture
def lone_device() -> Device:
  """A device without a bridge, that takes every value separately."""
  device = AcDevice(_DEVICE_CONFIG, lambda device: None, Settings(command_lifetime=0.3))
  device.available = True
  return device


def drops(caplog):
  return [r.getMessage() for r in caplog.records
          if r.levelname == 'WARNING' and 'dropped' in r.getMessage()]


@both_modes
async def test_unconfirmed_command_dropped_after_lifetime(device, ac, broker, caplog):
  await ac.stop()
  await broker.send(command_topic(ac, 't_temp'), '25')
  await asyncio.sleep(1.3)
  assert not device.pending
  assert [message for message in drops(caplog) if ac.name in message and 't_temp=25' in message]
  await ac.start()
  await wait_for(lambda: device.available)
  await asyncio.sleep(0.5)
  assert not writes(ac)  # Never runs late.


async def test_command_never_fetched_is_dropped_in_time(lone_device, caplog):
  lone_device.queue_command('t_temp', '25')
  await asyncio.sleep(0.2)
  assert lone_device.pending and not drops(caplog)
  await asyncio.sleep(0.2)
  assert not lone_device.pending
  assert len(drops(caplog)) == 1
  assert all(text in drops(caplog)[0] for text in ('Test AC', 't_temp=25', 'not confirmed in time'))
  assert lone_device.next_command() is None  # Not the write, and no question: nothing was fetched.


@pytest.mark.parametrize('second', ['25', '26'])
async def test_command_from_ha_gets_a_full_lifetime(lone_device, caplog, second):
  lone_device.queue_command('t_temp', '25')
  await asyncio.sleep(0.2)
  lone_device.queue_command('t_temp', second)
  await asyncio.sleep(0.2)
  assert lone_device.pending and not drops(caplog)
  await asyncio.sleep(0.2)
  assert not lone_device.pending and len(drops(caplog)) == 1


async def test_resend_does_not_extend_the_lifetime(lone_device, caplog, monkeypatch):
  monkeypatch.setattr(Device, '_READBACK_DELAYS', (0.02, 0.04, 0.08))  # Half of the lifetime.
  lone_device.queue_command('t_temp', '25')
  lone_device.next_command()
  await answer_read_backs(lone_device, 't_temp', 24)
  assert lone_device.pending['t_temp'].attempts == 2
  await asyncio.sleep(0.2)
  assert not lone_device.pending and len(drops(caplog)) == 1


async def test_confirmed_command_is_not_dropped_later(lone_device, caplog):
  lone_device.queue_command('t_temp', '25')
  lone_device.next_command()
  lone_device.handle_report('t_temp', 25)
  lone_device.queue_command('t_fan_speed', 'LOW')
  await asyncio.sleep(0.4)
  assert len(drops(caplog)) == 1 and 't_fan_speed=LOW' in drops(caplog)[0]


@both_modes
async def test_different_value_is_sent_once_more_then_dropped(device, ac, broker, broker_last,
                                                              caplog, monkeypatch):
  monkeypatch.setattr(Device, '_READBACK_DELAYS', (0.02, 0.04, 0.08))  # Twice in one lifetime.
  ac.report_instead['t_temp'] = 24
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: writes(ac))
  await wait_for(lambda: not device.pending)
  await asyncio.sleep(0.3)
  assert len(writes(ac)) == 2
  assert len(drops(caplog)) == 1 and 'AC reported a different value' in drops(caplog)[0]
  assert broker_last(status_topic(ac, 't_temp')) == b'24'


@both_modes
async def test_lifetime_ends_the_second_series_of_read_backs(tmp_path, ac, broker, caplog,
                                                             monkeypatch):
  # A tenth of the product's times: the third read-back after the resend would come too late.
  monkeypatch.setattr(Device, '_READBACK_DELAYS', (0.2, 0.5, 1.0))
  await start_bridge(tmp_path, [ac], broker, command_lifetime=3.0)
  await wait_until_quiet(ac)
  ac.fetched.clear()
  ac.ignore_commands = True
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: drops(caplog))
  await asyncio.sleep(1.2)  # Longer than the read-back that was still waiting.
  # The last question is the one that follows every drop.
  assert ['write' if is_write(data) else 'read' for data in ac.fetched
         ] == ['write', 'read', 'read', 'read', 'write', 'read', 'read', 'read']
  assert set(questions(ac)) == {written_name(ac)}
  assert len(drops(caplog)) == 1 and 'not confirmed in time' in drops(caplog)[0]


@both_modes
async def test_newer_command_replaces_waiting_one(device, ac, broker, caplog):
  ac.delay = 0.15
  await broker.send(command_topic(ac, 't_temp'), '23')
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: ac.values['t_temp'] == 25)
  await wait_for(lambda: not device.pending)
  assert written_temps(ac) == [25]
  await asyncio.sleep(1.1)
  assert not drops(caplog)  # Neither of them.


@both_modes
async def test_dropped_command_asks_for_the_value_once_more(device, ac, broker, broker_last,
                                                            caplog):
  ac.ignore_commands = True
  ac.silent_properties = {written_name(ac)}
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: questions(ac) == [written_name(ac)])
  ac.silent_properties = set()
  ac.press_remote('t_temp', 22)
  await wait_for(lambda: drops(caplog))
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'22')
  await asyncio.sleep(0.5)
  assert questions(ac) == [written_name(ac)] * 2
  assert len(writes(ac)) == 1 and len(drops(caplog)) == 1


@both_modes
@pytest.mark.parametrize('name, payload, logged', [('t_temp', '25', 't_temp=25'),
                                                   ('t_work_mode', 'heat', 't_work_mode=HEAT')])
async def test_command_for_unavailable_ac_dropped_at_once(device, ac, broker, caplog, name, payload,
                                                          logged):
  await ac.stop()
  await wait_for(lambda: not device.available)
  await broker.send(command_topic(ac, name), payload)
  await wait_for(lambda: drops(caplog))
  assert not device.pending
  assert len(drops(caplog)) == 1
  assert all(text in drops(caplog)[0] for text in (ac.name, logged, 'AC unavailable'))
  await ac.start()
  await wait_for(lambda: device.available)
  await asyncio.sleep(0.5)
  assert not writes(ac)


async def test_drop_all(lone_device, caplog):
  lone_device.queue_command('t_temp', '25')
  lone_device.queue_command('t_fan_speed', 'LOW')
  lone_device.next_command()
  lone_device.queue_status()
  lone_device.drop_all('AC unavailable')
  assert not lone_device.pending
  assert lone_device.commands_queue.empty()
  assert len(drops(caplog)) == 2
  await asyncio.sleep(0.4)
  assert len(drops(caplog)) == 2


@both_modes
async def test_bad_payload_and_unknown_mac_are_ignored(device, ac, broker, caplog):

  def problems():
    return [r for r in caplog.records if r.levelno >= logging.WARNING]

  topic = command_topic(ac, 't_temp')
  bad_messages = [(topic, 'abc'), (command_topic(ac, 't_work_mode'), 'turbo'),
                  (command_topic(ac, 'f_temp_in'), '20'),
                  ('hisense_ac/000000000000/t_temp/command', '25')]
  for count, (bad_topic, payload) in enumerate(bad_messages, start=1):
    await broker.send(bad_topic, payload)
    await wait_for(lambda: len(problems()) >= count)
  assert not device.pending
  assert [r.levelname for r in problems()] == ['WARNING'] * len(bad_messages)
  assert not any(r.exc_info for r in caplog.records)
  await broker.send(topic, '25')
  await wait_for(lambda: ac.values['t_temp'] == 25)
  assert len(writes(ac)) == 1
