import argparse
import asyncio
import json
import os
import time
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import aiohttp
from aiohttp import web
import pytest

import aircon
import aircon.__main__ as bridge
from aircon.aircon import Device
from aircon.mqtt_client import MqttClient
from aircon.notifier import Notifier
from fake_ac import FakeAc
from fake_broker import FakeBroker, free_port

# The image also has an installed copy of the package. The tests are about the one in this repo.
assert aircon.__file__.startswith(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MAC = '0a1b2c3d4e5f'

# As in the product, before fast_bridge shortens them.
PRODUCT_TIMING = {
    name: getattr(Notifier, name)
    for name in ('_KEEP_ALIVE_INTERVAL', '_REQUEST_TIMEOUT', '_TIME_TO_HANDLE_REQUESTS')
}
PRODUCT_TIMING['_READBACK_DELAYS'] = Device._READBACK_DELAYS

_cleanups = []  # Async functions, run last to first after each test.
_web_runners = []
_mqtt_clients = []


class _RecordedAppRunner(web.AppRunner):

  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    _web_runners.append(self)


class _RecordedMqttClient(MqttClient):

  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    _mqtt_clients.append(self)


@pytest.fixture(autouse=True)
def fast_bridge(monkeypatch):
  monkeypatch.setattr(Notifier, '_get_local_ip', lambda self: '127.0.0.1')
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 0.2)
  monkeypatch.setattr(Notifier, '_REQUEST_TIMEOUT', 0.2)
  monkeypatch.setattr(Notifier, '_TIME_TO_HANDLE_REQUESTS', 0.01)
  monkeypatch.setattr(Device, '_READBACK_DELAYS', (0.05, 0.1, 0.2))
  # The bridge never closes these two, so the tests have to.
  monkeypatch.setattr(web, 'AppRunner', _RecordedAppRunner)
  monkeypatch.setattr(bridge, 'MqttClient', _RecordedMqttClient)


@pytest.fixture(autouse=True)
async def clean_up(fast_bridge):
  yield
  errors = []
  while _cleanups:
    try:
      await _cleanups.pop()()
    except Exception as ex:
      errors.append(ex)
  if errors:
    raise errors[0]


async def start_bridge(tmp_path, acs: List[FakeAc], broker: Optional[FakeBroker],
                       **flags) -> asyncio.Task:
  """Runs the real bridge until the end of the test. The fakes are started by the caller, and
  stopped after the test."""
  configs = []
  for ac in acs:
    path = tmp_path / f'config_{ac.mac}.json'
    path.write_text(json.dumps(ac.config))
    configs.append(str(path))
  args = {
      'port': acs[0].bridge_port,
      'config': configs,
      'mqtt_host': '127.0.0.1' if broker else None,
      'mqtt_port': broker.port if broker else 1883,
      'mqtt_user': None,
      'mqtt_client_id': None,
      'mqtt_topic': 'hisense_ac',
      'mqtt_discovery_prefix': 'homeassistant',
  }
  args.update(flags)
  task = asyncio.create_task(bridge.run(argparse.Namespace(**args)))

  async def stop_bridge():
    task.cancel()
    result = (await asyncio.gather(task, return_exceptions=True))[0]
    # Some of the bridge's tasks outlive run().
    leftovers = asyncio.all_tasks() - {asyncio.current_task()}
    for leftover in leftovers:
      leftover.cancel()
    await asyncio.gather(*leftovers, return_exceptions=True)
    while _mqtt_clients:
      client = _mqtt_clients.pop()
      client.disconnect()
      await asyncio.to_thread(client.loop_stop)
    while _web_runners:
      await _web_runners.pop().cleanup()
    if isinstance(result, Exception):
      raise result  # The bridge crashed during the test.

  _cleanups.extend(ac.stop for ac in acs)
  if broker:
    _cleanups.append(broker.stop)
  _cleanups.append(stop_bridge)
  return task


async def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
  deadline = time.monotonic() + timeout
  while not predicate():
    if time.monotonic() > deadline:
      pytest.fail(f'Timed out after {timeout} seconds.')
    await asyncio.sleep(0.01)


def status_topic(ac: FakeAc, prop: str) -> str:
  return f'hisense_ac/{ac.mac}/{prop}/status'


def command_topic(ac: FakeAc, prop: str) -> str:
  return f'hisense_ac/{ac.mac}/{prop}/command'


def questions(ac: FakeAc) -> List[str]:
  """The names of the values the AC was asked for, in order."""
  return [
      parse_qs(urlparse(entry['cmd']['resource']).query)['name'][0]
      for data in ac.fetched
      for entry in data.get('cmds', [])
  ]


def writes(ac: FakeAc) -> List[Tuple[str, Any]]:
  """The name and value of every write the AC fetched, in order."""
  return [(entry['property']['name'], entry['property']['value'])
          for data in ac.fetched
          for entry in data.get('properties', [])]


def written_temps(ac: FakeAc) -> List[int]:
  """The temperatures the AC was told to change to, in order."""
  return [value >> 17 & 63 if name == 't_control_value' else value
          for name, value in writes(ac)
          if name == 't_temp' or name == 't_control_value' and value >> 16 & 1]


def written_name(ac: FakeAc) -> str:
  """The property the bridge writes to change the temperature."""
  return 't_control_value' if ac.mode == 'control_value' else 't_temp'


def bridge_device(ac: FakeAc) -> Device:
  """The running bridge's own object for the AC. Needs a broker."""
  return next(device for device in _mqtt_clients[-1]._devices if device.mac_address == ac.mac)


def is_write(command: Optional[dict]) -> bool:
  return command is not None and 'properties' in command


async def take_read_back(device: Device) -> None:
  """Takes the next read-back from a device without a bridge, once it is due."""
  await wait_for(lambda: not device.commands_queue.empty())
  assert not is_write(device.next_command())
  assert device.commands_queue.empty()


async def answer_read_backs(device: Device, name: str, value) -> None:
  """Answers all read-backs that follow one write with the same value."""
  for _ in Device._READBACK_DELAYS:
    await take_read_back(device)
    device.handle_report(name, value)


async def wait_until_quiet(ac: FakeAc) -> None:
  """Waits for the answers to the first routine questions. The next ones are minutes away."""
  await wait_for(lambda: len(questions(ac)) == 7, timeout=15)
  device = bridge_device(ac)
  await wait_for(lambda: device.get_property('t_temp') == ac.values['t_temp'])
  if ac.mode == 'control_value':
    await wait_for(lambda: device.get_property('t_control_value'))


async def get_status(ac: FakeAc) -> dict:
  """The values the bridge holds for the AC."""
  url = f'http://127.0.0.1:{ac.bridge_port}/hisense/status'
  async with aiohttp.ClientSession() as session:
    async with session.get(url, params={'device_ip': ac.ip}) as resp:
      return (await resp.json())['devices'][0]['props']


@pytest.fixture
def mode() -> str:
  """How the AC takes commands. Override with @pytest.mark.parametrize('mode', ...)."""
  return 'control_value'


@pytest.fixture
async def broker() -> FakeBroker:
  fake = FakeBroker()
  await fake.start()
  _cleanups.append(fake.stop)
  return fake


@pytest.fixture
def broker_last(broker) -> Callable[[str], Optional[bytes]]:
  """The last payload published on a topic, None if there is none."""

  def last(topic: str) -> Optional[bytes]:
    return next((payload for t, payload, _ in reversed(broker.published) if t == topic), None)

  return last


@pytest.fixture
async def ac(mode) -> FakeAc:
  fake = FakeAc('127.0.0.2', MAC, free_port(), mode)
  await fake.start()
  _cleanups.append(fake.stop)
  return fake


@pytest.fixture
async def bridge_one_ac(tmp_path, ac, broker, broker_last) -> asyncio.Task:
  """The bridge with one AC and a broker, connected to both."""
  task = await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: task.done() or
                 (ac.key_exchanges and command_topic(ac, 't_temp') in broker.subscriptions and
                  f'homeassistant/climate/{ac.mac}/hvac/config' in broker.retained and
                  broker_last(status_topic(ac, 'available')) == b'online'),
                 timeout=15)
  if task.done():
    task.result()  # Raises the reason.
  return task
