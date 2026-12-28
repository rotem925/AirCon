import asyncio
import logging

import pytest

from aircon.aircon import Device
from aircon.notifier import Notifier
from conftest import command_topic, start_bridge, status_topic, wait_for


def lines(caplog, level: str, *texts: str):
  return [r.getMessage() for r in caplog.records
          if r.levelname == level and all(text in r.getMessage() for text in texts)]


def problems(caplog):
  return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def test_info_has_no_per_request_lines(tmp_path, ac, broker, broker_last, caplog):
  caplog.set_level(logging.INFO)
  await start_bridge(tmp_path, [ac], broker, status_interval=0.5)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  await asyncio.sleep(1.5)
  assert len(ac.fetched) >= 14  # Two status rounds.
  assert not [r for r in caplog.records if r.name == 'aiohttp.access']
  assert not [r for r in caplog.records
              if any(text in r.getMessage()
                     for text in ('Decrypted', 'Encrypting', 'KeepAlive', 'MQTT message'))]
  assert len(lines(caplog, 'INFO', 'Bridge started', ac.name)) == 1
  assert len(lines(caplog, 'INFO', ac.name, 'new session')) == 1
  assert len(lines(caplog, 'INFO', 'Connected to the MQTT broker')) == 1
  assert len(caplog.records) == 3 + len(lines(caplog, 'INFO', ac.name, ': available'))
  assert not problems(caplog)


async def test_unavailable_and_back_logged_once_each(tmp_path, ac, broker, broker_last, caplog):
  caplog.set_level(logging.DEBUG)
  await start_bridge(tmp_path, [ac], broker, retry_cap=0.3)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  caplog.clear()
  await ac.stop()
  await wait_for(lambda: len(lines(caplog, 'DEBUG', ac.name, 'Failed to connect')) >= 6)
  await ac.start()
  await wait_for(lambda: broker_last(status_topic(ac, 'available')) == b'online')
  assert len(lines(caplog, 'WARNING', ac.name, 'unavailable')) == 1
  assert len(lines(caplog, 'INFO', ac.name, ': available')) == 1
  assert len(problems(caplog)) == 1


async def test_ac_never_reached_is_logged_once(tmp_path, ac, broker, caplog):
  caplog.set_level(logging.DEBUG)
  await ac.stop()
  await start_bridge(tmp_path, [ac], broker, retry_cap=0.3)
  await wait_for(lambda: len(lines(caplog, 'DEBUG', ac.name, 'Failed to connect')) >= 5)
  assert len(problems(caplog)) == 1
  assert len(lines(caplog, 'WARNING', ac.name, 'unavailable')) == 1


async def test_command_lines(bridge_one_ac, ac, broker, caplog):
  caplog.set_level(logging.INFO)
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: lines(caplog, 'INFO', 'confirmed'))
  assert len(lines(caplog, 'INFO', ac.name, 'received', 't_temp=25')) == 1
  assert len(lines(caplog, 'INFO', ac.name, 'confirmed', 't_temp=25')) == 1


async def test_debug_shows_requests_and_no_secret(tmp_path, ac, broker, broker_last, caplog):
  caplog.set_level(logging.DEBUG)
  await start_bridge(tmp_path, [ac], broker, mqtt_user='someone:made-up-password')
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24')
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: lines(caplog, 'INFO', 'confirmed'))
  for text in ('Decrypted', 'Encrypting', '[KeepAlive] Sending'):
    assert lines(caplog, 'DEBUG', ac.name, text)
  assert lines(caplog, 'DEBUG', 'MQTT message')
  assert [r for r in caplog.records if r.name == 'aiohttp.access']
  assert ac.config['lanip_key'] not in caplog.text
  assert 'made-up-password' not in caplog.text


async def test_unreadable_messages_logged_once(tmp_path, ac, broker, caplog):
  caplog.set_level(logging.INFO)
  ac.corrupt_sessions = True
  await start_bridge(tmp_path, [ac], broker, retry_cap=0.3)
  await wait_for(lambda: ac.key_exchanges >= 6)
  assert len(lines(caplog, 'ERROR', ac.name, 'signature')) == 1
  assert len(lines(caplog, 'WARNING', ac.name, 'unavailable')) == 1
  assert len(problems(caplog)) == 2
  assert len(lines(caplog, 'INFO', ac.name, 'new session')) == 1


async def test_rejected_puts_logged_once(tmp_path, ac, broker, caplog):
  caplog.set_level(logging.INFO)
  ac.reject_puts = True
  await start_bridge(tmp_path, [ac], broker, retry_cap=0.3)
  await wait_for(lambda: ac.key_exchanges >= 6)
  assert len(problems(caplog)) == 1
  assert len(lines(caplog, 'INFO', ac.name, 'new session')) <= 2


async def test_replaced_key_id_logged_once(tmp_path, ac, broker, caplog):
  await start_bridge(tmp_path, [ac], broker, retry_cap=0.3)
  ac.config['lanip_key_id'] = 99  # The bridge's file still has the old one.
  await wait_for(lambda: len([r for r in ac.requests if r[1] == 'POST']) >= 6)
  assert len(lines(caplog, 'ERROR', ac.name, 'key_id')) == 1
  assert len(problems(caplog)) == 2  # And the AC is unavailable.


async def test_value_that_cannot_be_read_logged_once(tmp_path, ac, broker, caplog):
  ac.report_instead = {'f_temp_in': 'abc'}
  await start_bridge(tmp_path, [ac], broker, status_interval=0.3)
  await wait_for(lambda: sum('Failed to handle' in m for m in problems(caplog)) >= 1)
  await asyncio.sleep(1.0)
  assert len(problems(caplog)) == 1 and ac.name in problems(caplog)[0]


async def test_broker_down_at_start_logged_once(tmp_path, ac, broker, caplog):
  caplog.set_level(logging.DEBUG)
  await broker.stop()
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: lines(caplog, 'DEBUG', 'Cannot connect to the MQTT broker'))
  await broker.start()
  await wait_for(lambda: lines(caplog, 'INFO', 'Connected to the MQTT broker'), timeout=8)
  assert len(problems(caplog)) == 1


async def test_rejected_login_warns_once(tmp_path, ac, broker, caplog):
  broker.reject_login = True
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: len(lines(caplog, 'ERROR', 'MQTT')) >= 2, timeout=6)
  await asyncio.sleep(0.2)
  assert len(lines(caplog, 'WARNING', 'MQTT')) == 1


async def test_crashing_loop_logged_once(tmp_path, ac, broker, caplog, monkeypatch):
  crashes = []

  async def crash(self, session, config):
    crashes.append(config)
    raise RuntimeError('made up')

  monkeypatch.setattr(Notifier, '_perform_request', crash)
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: len(crashes) >= 3)
  assert len(problems(caplog)) == 1


def test_stale_updates_logged_once(ac, caplog):
  device = Device.create(ac.config, lambda device: None)
  assert device.is_update_valid(5)
  assert not device.is_update_valid(3) and not device.is_update_valid(4)
  assert len(problems(caplog)) == 1 and ac.name in problems(caplog)[0]
  assert device.is_update_valid(6)
  assert not device.is_update_valid(2)
  assert len(problems(caplog)) == 2


async def test_unknown_value_name_is_information_not_an_error(bridge_one_ac, ac, broker_last, caplog):
  caplog.set_level(logging.DEBUG)
  await ac.report('t_made_up', 1)
  await ac.report('t_made_up', 2)
  await ac.report('t_temp', 23)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'23')
  assert len(lines(caplog, 'INFO', ac.name, 't_made_up')) == 1
  assert len(lines(caplog, 'DEBUG', ac.name, 't_made_up', 'does not use')) == 1
  assert not problems(caplog)
