import pytest

from conftest import bridge_device, command_topic, status_topic, wait_for, wait_until_quiet, writes

# ACs that take power, mode and temperature as separate commands.
pytestmark = pytest.mark.parametrize('mode', ['separate'])


async def turned_off(ac, temp):
  """An AC that is off, with a target temperature the bridge knows."""
  await wait_until_quiet(ac)
  await ac.report('t_temp', temp)
  await ac.report('t_power', 0)
  device = bridge_device(ac)
  await wait_for(lambda: device.get_property('t_temp') == temp and not device.get_power().value)


async def test_target_kept_when_ha_turns_on_an_ac_that_resets_it(bridge_one_ac, ac, broker,
                                                                 broker_last):
  await turned_off(ac, temp=26)
  ac.power_on_temp = 23
  await broker.send(command_topic(ac, 't_work_mode'), 'heat')
  await wait_for(lambda: not bridge_device(ac).pending, timeout=15)
  assert ac.values['t_power'] == 1
  assert ac.values['t_temp'] == 26
  assert broker_last(status_topic(ac, 't_temp')) == b'26'
  assert [name for name, _ in writes(ac)] == ['t_power', 't_work_mode', 't_temp']


async def test_temperature_ha_sends_after_turning_on_wins(bridge_one_ac, ac, broker):
  await turned_off(ac, temp=26)
  ac.power_on_temp = 23
  await broker.send(command_topic(ac, 't_work_mode'), 'heat')
  await broker.send(command_topic(ac, 't_temp'), '27')
  await wait_for(lambda: not bridge_device(ac).pending, timeout=15)
  assert ac.values['t_temp'] == 27
  assert ('t_temp', 26) not in writes(ac)


async def test_no_temperature_sent_when_the_ac_is_already_on(bridge_one_ac, ac, broker):
  await wait_until_quiet(ac)
  await broker.send(command_topic(ac, 't_work_mode'), 'cool')
  await wait_for(lambda: not bridge_device(ac).pending and writes(ac), timeout=15)
  assert 't_temp' not in [name for name, _ in writes(ac)]
