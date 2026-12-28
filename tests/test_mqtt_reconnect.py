from dataclasses import fields
import logging

import pytest

from aircon.properties import AcProperties
from conftest import command_topic, get_status, start_bridge, status_topic, wait_for

_TIMEOUT = 15

_ALL_PROPERTIES = {data_field.name for data_field in fields(AcProperties)}


async def restart_broker(broker):
  """A broker that comes back empty, after the bridge lost its connection to it."""
  connects = broker.connects
  await broker.stop()
  broker.published.clear()
  broker.retained.clear()
  await broker.start()
  await wait_for(lambda: broker.connects == connects + 1, timeout=5)


def published_to(broker, topic):
  return [payload for t, payload, _ in broker.published if t == topic]


async def test_reconnect_announces_online_and_state(bridge_one_ac, ac, broker, broker_last,
                                                    caplog):
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24', _TIMEOUT)
  ac.silent_properties = {'t_temp', 't_control_value'}  # No routine question brings it back.
  await restart_broker(broker)
  await wait_for(lambda: broker.retained.get('hisense_ac/LWT') == b'online')
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  assert command_topic(ac, 't_temp') in broker.subscriptions
  assert f'homeassistant/climate/{ac.mac}/hvac/config' in broker.retained
  assert broker.retained[status_topic(ac, 'available')] == b'online'
  # Home Assistant has to know the AC before its values mean anything.
  topics = [topic for topic, _, _ in broker.published]
  assert topics[:3] == ['hisense_ac/LWT', f'homeassistant/climate/{ac.mac}/hvac/config',
                        status_topic(ac, 'available')]
  assert topics.index(status_topic(ac, 't_temp')) > 2
  warnings = [r for r in caplog.records if r.levelname == 'WARNING' and 'MQTT' in r.message]
  assert len(warnings) == 1


async def test_values_from_control_value_published_after_reconnect(tmp_path, ac, broker,
                                                                   broker_last):
  ac.values['t_power'] = 0
  ac.silent_properties = {'t_power', 't_work_mode', 't_temp', 't_fan_speed'}
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24', _TIMEOUT)
  await restart_broker(broker)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  await wait_for(lambda: broker_last(status_topic(ac, 't_fan_speed')) == b'auto')
  assert set(published_to(broker, status_topic(ac, 't_work_mode'))) == {b'off'}


@pytest.mark.parametrize('mode', ['separate'])
async def test_control_value_of_0_changes_no_other_value(tmp_path, ac, broker, broker_last):
  ac.values.update(t_fan_speed=9, t_fan_power=1)
  ac.report_instead = {'t_control_value': 0}  # Asked for last, so after the real values.
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: broker_last(status_topic(ac, 't_control_value')) == b'0', _TIMEOUT)
  expected = {'t_power': b'on', 't_work_mode': b'cool', 't_temp': b'24', 't_fan_speed': b'higher',
              't_fan_power': b'on'}

  def published():
    return {name: set(published_to(broker, status_topic(ac, name))) for name in expected}

  assert published() == {name: {value} for name, value in expected.items()}
  props = await get_status(ac)
  assert props['t_temp'] == 24 and props['t_power'] == 'ON'
  await restart_broker(broker)
  await wait_for(lambda: broker_last(status_topic(ac, 't_work_mode')))
  await wait_for(lambda: all(published().values()))
  assert published() == {name: {value} for name, value in expected.items()}


async def test_change_during_outage_published_after_reconnect(bridge_one_ac, ac, broker,
                                                              broker_last):
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24', _TIMEOUT)
  await broker.stop()
  # So that no routine question brings the value back: only the lost report has it.
  ac.silent_properties = {'t_temp', 't_control_value'}
  ac.press_remote('t_temp', 22)
  await ac.report('t_temp', 22)
  broker.published.clear()
  await broker.start()
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'22', timeout=5)


async def test_defaults_never_published(tmp_path, ac, broker, broker_last):
  ac.silent_properties = _ALL_PROPERTIES  # The AC registers but reports nothing.
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'online')
  await restart_broker(broker)
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'online')
  values = [t for t, _, _ in broker.published
            if t.endswith('/status') and t != status_topic(ac, 'available')]
  assert not values


async def test_power_report_brings_no_default_work_mode(tmp_path, ac, broker, broker_last):
  ac.silent_properties = _ALL_PROPERTIES
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'online')
  await ac.report('t_power', 1)
  await wait_for(lambda: broker_last(status_topic(ac, 't_power')) == b'on')
  await restart_broker(broker)
  await wait_for(lambda: broker_last(status_topic(ac, 't_power')) == b'on')
  assert not published_to(broker, status_topic(ac, 't_work_mode'))
  # An AC that is off has the work mode 'off', whatever its mode is.
  await ac.report('t_power', 0)
  await wait_for(lambda: broker_last(status_topic(ac, 't_work_mode')) == b'off')


async def test_rejected_login_keeps_retrying(tmp_path, ac, broker, caplog):
  broker.reject_login = True
  task = await start_bridge(tmp_path, [ac], broker)

  def errors():
    return [r for r in caplog.records if r.levelname == 'ERROR' and 'MQTT' in r.message]

  await wait_for(lambda: broker.connects >= 2 and len(errors()) >= 2, timeout=6)
  assert len(errors()) <= broker.connects
  assert 'not authorised' in errors()[0].message
  assert not broker.published and not task.done()
