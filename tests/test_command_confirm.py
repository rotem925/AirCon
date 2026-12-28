import asyncio
import logging

import pytest

from aircon.aircon import AcDevice
from aircon.properties import Power
from conftest import (bridge_device, command_topic, questions, status_topic, wait_for,
                      wait_until_quiet, writes, written_name)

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


def control(temp, power=1, work_mode=2, fan_speed=0):
  """A control value as the AC reports it, without change flags."""
  return fan_speed << 1 | power << 6 | work_mode << 9 | temp << 17


@pytest.fixture
def device():
  """A device without a bridge, that takes commands through t_control_value."""
  device = AcDevice(_DEVICE_CONFIG, lambda device: None)
  device.available = True
  device.handle_report('t_control_value', control(temp=24))
  return device


def is_write(command):
  return command is not None and 'properties' in command


def confirmations(caplog):
  return [r for r in caplog.records if r.levelname == 'INFO' and 'confirmed' in r.getMessage()]


@both_modes
async def test_ha_not_updated_when_ac_ignores_command(bridge_one_ac, ac, broker, broker_last):
  await wait_until_quiet(ac)
  ac.ignore_commands = True
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: writes(ac))
  await asyncio.sleep(0.5)
  assert broker_last(status_topic(ac, 't_temp')) == b'24'
  assert b'25' not in [p for t, p, _ in broker.published if t == status_topic(ac, 't_temp')]


@both_modes
async def test_ha_updated_only_after_ac_answer(bridge_one_ac, ac, broker, broker_last, caplog):
  caplog.set_level(logging.INFO)
  await wait_until_quiet(ac)
  ac.fetched.clear()
  ac.silent_properties = {written_name(ac)}
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: questions(ac))
  await asyncio.sleep(0.3)
  assert broker_last(status_topic(ac, 't_temp')) == b'24'  # Fetched, but not answered.
  assert not confirmations(caplog)
  await ac.report(written_name(ac), control(temp=25) if ac.mode == 'control_value' else 25)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'25')
  assert ['properties' in data for data in ac.fetched] == [True, False]
  assert questions(ac) == [written_name(ac)]
  await wait_for(lambda: confirmations(caplog))
  message = confirmations(caplog)[0].getMessage()
  assert ac.name in message and 't_temp=25' in message
  assert not bridge_device(ac).pending


@both_modes
async def test_read_back_goes_ahead_of_routine_questions(bridge_one_ac, ac, broker):
  await wait_until_quiet(ac)
  ac.fetched.clear()
  ac.delay = 0.1  # Leaves time for the command to arrive behind the questions.
  bridge_device(ac).queue_status()
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: len(ac.fetched) == 8)
  write = next(i for i, data in enumerate(ac.fetched) if 'properties' in data)
  assert write < 3
  assert written_name(ac) in ac.fetched[write + 1]['cmds'][0]['cmd']['resource']
  # The routine question for the same value was moved up, not asked again.
  assert questions(ac).count(written_name(ac)) == 1


@both_modes
async def test_quick_commands_build_on_each_other(bridge_one_ac, ac, broker, broker_last):
  await wait_until_quiet(ac)
  ac.values.update(t_power=0, t_work_mode=1, t_temp=27)
  for name in ('t_power', 't_work_mode', 't_temp'):
    await ac.report(name, ac.values[name])
  if ac.mode == 'control_value':
    await ac.report('t_control_value', control(temp=27, power=0, work_mode=1))
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'27')
  await broker.send(command_topic(ac, 't_work_mode'), 'cool')
  await broker.send(command_topic(ac, 't_temp'), '24')
  await wait_for(lambda: (ac.values['t_power'], ac.values['t_work_mode'], ac.values['t_temp']) ==
                 (1, 2, 24))
  await wait_for(lambda: not bridge_device(ac).pending)
  await wait_for(lambda: broker_last(status_topic(ac, 't_work_mode')) == b'cool')
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  assert not ac.errors


@both_modes
async def test_same_command_twice_is_sent_once(bridge_one_ac, ac, broker, caplog):
  caplog.set_level(logging.INFO)
  await wait_until_quiet(ac)
  ac.delay = 0.1  # Leaves time for both commands to arrive.
  await broker.send(command_topic(ac, 't_temp'), '25')
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: confirmations(caplog))
  await asyncio.sleep(0.5)
  assert len(writes(ac)) == 1 and len(confirmations(caplog)) == 1


async def test_repeated_command_asks_again_instead_of_writing_again(device):
  device.queue_command('t_temp', '25')
  assert is_write(device.next_command())
  assert not is_write(device.next_command())  # The read-back, which the AC does not answer.
  device.queue_command('t_temp', '25')
  assert not is_write(device.next_command())
  assert device.next_command() is None
  device.handle_report('t_control_value', control(temp=24))  # The AC missed the write.
  assert is_write(device.next_command())


async def test_replaced_command_is_never_sent(device):
  device.queue_command('t_temp', '25')
  device.queue_command('t_temp', '26')
  command = device.next_command()
  assert command['properties'][0]['property']['value'] >> 17 & 63 == 26
  assert not is_write(device.next_command())
  assert device.next_command() is None


async def test_fetched_change_is_kept_in_the_next_command(device):
  device.queue_command('t_work_mode', 'HEAT')
  assert is_write(device.next_command())
  device.queue_command('t_temp', '26')
  assert device.pending['t_control_value'].expected.keys() == {'t_power', 't_work_mode', 't_temp'}
  device.handle_report('t_control_value', control(temp=24, work_mode=1))  # Only the first one.
  assert device.pending and device.get_property('t_temp') == 24
  assert is_write(device.next_command())
  device.handle_report('t_control_value', control(temp=26, work_mode=1))
  assert not device.pending


async def test_report_before_the_fetch_does_not_count_as_an_answer(device):
  device.queue_command('t_temp', '25')
  device.handle_report('t_control_value', control(temp=24))
  assert device.pending['t_control_value'].attempts == 1
  assert is_write(device.next_command())


async def test_unreadable_control_value_confirms_nothing(device):
  device.queue_command('t_temp', '25')
  device.next_command()
  unreadable = control(temp=25, fan_speed=2)  # The bridge does not know fan speed 2.
  with pytest.raises(ValueError):
    device.handle_report('t_control_value', unreadable)
  device.update_property('t_temp', 25)  # So that only the failed decoding is in the way.
  device.handle_report('t_control_value', unreadable)  # Accepted without an error.
  assert device.pending['t_control_value'].attempts == 1
  device.handle_report('t_control_value', control(temp=25))
  assert not device.pending


async def test_control_value_is_decoded_again_for_a_waiting_command(device):
  device.handle_report('t_temp', 26)  # From the remote. The stored control value still has 24.
  device.queue_command('t_temp', '24')
  device.next_command()
  device.handle_report('t_control_value', control(temp=24))
  assert not device.pending
  assert device.get_property('t_temp') == 24


async def test_control_value_command_replaces_separate_one():
  device = AcDevice(_DEVICE_CONFIG, lambda device: None)
  device.available = True
  device.queue_command('t_temp', '25')  # The AC has not reported t_control_value yet.
  device.handle_report('t_control_value', control(temp=24))
  device.queue_command('t_temp', '26')
  assert device.pending.keys() == {'t_control_value'}
  assert device.next_command()['properties'][0]['property']['name'] == 't_control_value'
  assert not is_write(device.next_command())


async def test_turning_on_with_a_mode_is_one_command(device, caplog):
  caplog.set_level(logging.INFO)
  device.handle_report('t_control_value', control(temp=24, power=0))
  device.queue_command('t_work_mode', 'COOL')
  assert device.pending['t_control_value'].expected['t_power'] == Power.ON
  received = [r for r in caplog.records if 'received' in r.getMessage()]
  assert len(received) == 1 and 'Test AC' in received[0].getMessage()


@both_modes
async def test_matching_report_before_the_fetch_confirms_nothing(mode, caplog):
  caplog.set_level(logging.INFO)
  device = AcDevice(_DEVICE_CONFIG, lambda device: None)
  device.available = True
  name, old, new = 't_temp', 24, 25
  if mode == 'control_value':
    name, old, new = 't_control_value', control(temp=24), control(temp=25)
  device.handle_report(name, old)
  device.queue_command('t_temp', '25')
  device.handle_report(name, new)  # A late answer to an earlier question.
  assert device.pending and not confirmations(caplog)
  assert is_write(device.next_command())
  assert device.pending and not confirmations(caplog)
  device.handle_report(name, new)
  assert not device.pending and len(confirmations(caplog)) == 1


async def test_control_value_of_0_says_nothing_about_a_command(device):
  device.queue_command('t_temp', '25')
  while device.next_command():
    pass
  device.handle_report('t_temp', 25)
  device.handle_report('t_control_value', 0)
  assert device.pending and device.commands_queue.empty()  # Not confirmed, and not sent again.
  assert device.get_property('t_temp') == 25 and device.get_property('t_power') == Power.ON
