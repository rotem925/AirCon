import json

import pytest

from conftest import command_topic, start_bridge, status_topic, wait_for

# Generous, because the bridge can block its event loop for a second at a time.
_TIMEOUT = 15

both_modes = pytest.mark.parametrize('mode', ['control_value', 'separate'])


def written_properties(ac):
  return {
      entry['property']['name'] for data in ac.fetched for entry in data.get('properties', [])
  }


async def wait_until_ready_for_commands(ac, broker_last):
  # The bridge uses t_control_value only once the AC has reported it.
  if ac.mode == 'control_value':
    await wait_for(lambda: broker_last(status_topic(ac, 't_control_value')), _TIMEOUT)


async def test_discovery_message_unchanged(bridge_one_ac, ac, broker):
  cfg = json.loads(broker.retained[f'homeassistant/climate/{ac.mac}/hvac/config'])
  assert cfg['unique_id'] == ac.mac
  assert cfg['device']['identifiers'] == [f'hisense_ac_{ac.mac}']
  assert cfg['mode_command_topic'] == f'hisense_ac/{ac.mac}/t_work_mode/command'
  assert cfg['temperature_state_topic'] == f'hisense_ac/{ac.mac}/t_temp/status'
  assert cfg['current_temperature_topic'] == f'hisense_ac/{ac.mac}/f_temp_in/status'
  assert cfg['fan_mode_state_topic'] == f'hisense_ac/{ac.mac}/t_fan_speed/status'
  assert cfg['swing_mode_state_topic'] == f'hisense_ac/{ac.mac}/t_fan_power/status'
  assert cfg['availability'] == [{
      'topic': 'hisense_ac/LWT'
  }, {
      'topic': f'hisense_ac/{ac.mac}/available/status'
  }]
  assert cfg['availability_mode'] == 'all'  # Both topics have to say online.
  assert cfg['modes'] == ['off', 'fan_only', 'heat', 'cool', 'dry', 'auto']


@both_modes
async def test_ac_value_reaches_broker(mode, tmp_path, ac, broker, broker_last):
  values = {'t_power': 1, 't_work_mode': 2, 't_temp': 24, 't_fan_speed': 0}
  ac.values.update(values)
  if mode == 'control_value':
    # Only t_control_value can bring them, so a wrong decoding is not covered up by a direct answer.
    ac.silent_properties = set(values)
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24', _TIMEOUT)
  await wait_for(lambda: broker_last(status_topic(ac, 't_work_mode')) == b'cool', _TIMEOUT)
  await wait_for(lambda: broker_last(status_topic(ac, 't_fan_speed')) == b'auto', _TIMEOUT)
  assert broker.retained[f'hisense_ac/{ac.mac}/available/status'] == b'online'
  assert broker.retained['hisense_ac/LWT'] == b'online'
  assert not ac.errors


@both_modes
async def test_command_reaches_ac(mode, bridge_one_ac, ac, broker, broker_last):
  await wait_until_ready_for_commands(ac, broker_last)
  before = dict(ac.values)
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: ac.values['t_temp'] == 25, _TIMEOUT)
  assert ac.values == {**before, 't_temp': 25}
  assert written_properties(ac) == {'t_control_value' if mode == 'control_value' else 't_temp'}
  assert not ac.errors


@both_modes
async def test_work_mode_off_turns_power_off(bridge_one_ac, ac, broker, broker_last):
  await wait_until_ready_for_commands(ac, broker_last)
  await broker.send(command_topic(ac, 't_work_mode'), 'off')
  await wait_for(lambda: ac.values['t_power'] == 0, _TIMEOUT)
  await wait_for(lambda: broker_last(status_topic(ac, 't_work_mode')) == b'off', _TIMEOUT)


@both_modes
async def test_fan_only_payload(bridge_one_ac, ac, broker, broker_last):
  await wait_until_ready_for_commands(ac, broker_last)
  await broker.send(command_topic(ac, 't_work_mode'), 'fan_only')
  await wait_for(lambda: ac.values['t_work_mode'] == 0, _TIMEOUT)
  await wait_for(lambda: broker_last(status_topic(ac, 't_work_mode')) == b'fan_only', _TIMEOUT)
