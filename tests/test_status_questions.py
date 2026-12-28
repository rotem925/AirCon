import asyncio
from dataclasses import fields
import logging

import aiohttp
import pytest

from aircon.aircon import AcDevice, FglDevice
from aircon.properties import FglProperties
from conftest import get_status, questions, start_bridge, status_topic, wait_for

SEVEN = {
    't_power', 't_work_mode', 't_temp', 't_fan_speed', 't_fan_power', 'f_temp_in',
    't_control_value'
}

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


async def test_ac_is_asked_seven_values(bridge_one_ac, ac):
  await wait_for(lambda: len(questions(ac)) >= 7, timeout=15)
  await asyncio.sleep(0.5)
  assert set(questions(ac)) == SEVEN and len(questions(ac)) == 7


async def test_interval_is_a_setting(tmp_path, ac, broker):
  await start_bridge(tmp_path, [ac], broker, status_interval=1.5)
  await asyncio.sleep(3.7)
  assert questions(ac).count('t_power') == 3  # At 0 s, 1.5 s and 3 s.


async def test_value_sent_unasked_is_accepted(bridge_one_ac, ac):
  await ac.report('f_humidity', 40)
  assert (await get_status(ac))['f_humidity'] == 40


def test_other_device_types_ask_everything():
  config = {**_DEVICE_CONFIG, 'model': 'AP-WA1E'}
  assert len(FglDevice(config, lambda device: None).status_properties()) == len(fields(FglProperties))


def test_waiting_question_is_not_queued_twice():
  device = AcDevice(_DEVICE_CONFIG, lambda device: None)
  device.queue_status()
  device.queue_status()
  device.queue_read('t_temp')
  assert device.commands_queue.qsize() == 7
  while device.next_command():
    pass
  device.queue_read('t_temp')  # Asked before, but no longer waiting.
  assert device.commands_queue.qsize() == 1


@pytest.mark.parametrize('method, path', [('GET', '/local_lan/commands.json'),
                                          ('POST', '/local_lan/key_exchange.json'),
                                          ('POST', '/local_lan/property/datapoint.json')])
async def test_request_from_unknown_ip_is_refused(bridge_one_ac, ac, caplog, method, path):
  url = f'http://127.0.0.1:{ac.bridge_port}{path}'
  connector = aiohttp.TCPConnector(local_addr=('127.0.0.99', 0))
  async with aiohttp.ClientSession(connector=connector) as session:
    for _ in range(2):
      async with session.request(method, url, data='not json') as resp:
        assert resp.status == 404
  assert not any(r.exc_info for r in caplog.records)
  refusals = [r for r in caplog.records if '127.0.0.99' in r.getMessage() and
              r.levelno >= logging.WARNING]
  assert [r.levelname for r in refusals] == ['WARNING']


async def test_unknown_property_report_is_ignored(bridge_one_ac, ac, broker_last):
  await ac.report('t_made_up', 1)
  await ac.report('t_temp', 23)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'23')


def test_unreadable_control_value_publishes_no_defaults():
  device = AcDevice(_DEVICE_CONFIG, lambda device: None)
  published = []
  device.add_property_change_listener(lambda mac, name, value, retain: published.append(name))
  control = 2 << 1  # Fan speed 2, which the bridge does not know.
  with pytest.raises(ValueError):
    device.handle_report('t_control_value', control)
  device.handle_report('t_control_value', control)  # The same report again.
  published.clear()
  device.republish()
  assert set(published) == {'available', 't_control_value'}
