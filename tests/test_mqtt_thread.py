import asyncio
import threading
import time

import aiohttp
from aiohttp import web

from aircon.aircon import Device
from aircon.notifier import Notifier
from conftest import command_topic, start_bridge, wait_for
from fake_broker import FakeBroker, in_background


@in_background  # On the bridge's own event loop, the requests would wait whenever the bridge does.
async def time_status_requests(port: int, count: int):
  durations = []
  async with aiohttp.ClientSession() as session:
    for _ in range(count):
      start = time.monotonic()
      async with session.get(f'http://127.0.0.1:{port}/hisense/status') as resp:
        resp.raise_for_status()
        await resp.read()
      durations.append(time.monotonic() - start)
      await asyncio.sleep(0.25)  # Long enough for the broker's answers to the login to be read.
  return durations


async def test_bridge_answers_while_mqtt_idle(bridge_one_ac, ac, monkeypatch):
  # Every publish wakes the MQTT client, so an idle one needs the real interval and no AC values.
  monkeypatch.setattr(Notifier, '_KEEP_ALIVE_INTERVAL', 10.0)
  await ac.stop()
  durations = await time_status_requests(ac.bridge_port, 15)
  assert max(durations) < 0.2


async def test_command_handled_on_event_loop_thread(bridge_one_ac, ac, broker, monkeypatch):
  seen = []
  queue_command = Device.queue_command

  def recording_queue_command(self, name, value):
    seen.append(threading.get_ident())
    queue_command(self, name, value)

  monkeypatch.setattr(Device, 'queue_command', recording_queue_command)
  await broker.send(command_topic(ac, 't_temp'), '25')
  await wait_for(lambda: seen)
  assert seen[0] == threading.get_ident()
  await wait_for(lambda: ac.values['t_temp'] == 25)


async def test_bridge_starts_while_broker_is_down(tmp_path, ac):
  broker = FakeBroker()
  task = await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: task.done() or ac.key_exchanges == 1)  # ACs are served without a broker.
  assert not task.done()
  await broker.start()
  await wait_for(lambda: broker.connects == 1, timeout=5)
  discovery_topic = f'homeassistant/climate/{ac.mac}/hvac/config'
  await wait_for(lambda: discovery_topic in broker.retained)
  assert broker.retained['hisense_ac/LWT'] == b'online'
  assert command_topic(ac, 't_temp') in broker.subscriptions


async def test_web_server_listens_before_first_registration(tmp_path, ac, broker, monkeypatch):
  # An AC that can't reach the bridge right after its registration never gets a session.
  start_site = web.TCPSite.start

  async def slow_start_site(self):
    await asyncio.sleep(0.3)
    await start_site(self)

  monkeypatch.setattr(web.TCPSite, 'start', slow_start_site)
  await start_bridge(tmp_path, [ac], broker)
  await wait_for(lambda: ac.key_exchanges == 1)
  assert not ac.errors
