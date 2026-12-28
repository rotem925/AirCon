import aiohttp
import asyncio
import concurrent
from dataclasses import dataclass, field
from http import HTTPStatus
import json
import logging
import socket
import sys
import time
import threading
from typing import Optional

from .aircon import Device
from .settings import Settings

if sys.version_info < (3, 8):
  TimeoutError = concurrent.futures.TimeoutError
else:
  TimeoutError = asyncio.exceptions.TimeoutError


@dataclass
class _NotifyConfiguration:
  device: Device
  headers: dict
  failures: int = 0  # In a row.
  has_session: bool = False
  registered: bool = False  # The AC accepted a new session, which waits for its key exchange.
  keys_exchanged: bool = False  # Since the last request for a new session.
  wake: asyncio.Event = field(default_factory=asyncio.Event)


class Notifier:
  """Keeps a session with each AC, and tells it when commands are waiting."""
  _KEEP_ALIVE_INTERVAL = 10.0
  _TIME_TO_HANDLE_REQUESTS = 100e-3
  _REQUEST_TIMEOUT = 5.0

  def __init__(self, port: int, settings: Settings = Settings()):
    self._configurations = []
    self._settings = settings
    self._running = False
    self._port = port
    self._local_ip = self._get_local_ip()

  def _get_local_ip(self):
    sock = None
    try:
      sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
      sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
      sock.connect(('10.255.255.255', 1))
      return sock.getsockname()[0]
    finally:
      if sock:
        sock.close()

  def register_device(self, device: Device):
    if device not in (conf.device for conf in self._configurations):
      headers = {
          'Accept': 'application/json',
          'Connection': 'keep-alive',
          'Content-Type': 'application/json',
          'Host': device.ip_address,
          'Accept-Encoding': 'gzip'
      }
      self._configurations.append(_NotifyConfiguration(device, headers))

  def _get_configuration(self, device: Device) -> Optional[_NotifyConfiguration]:
    return next((config for config in self._configurations if config.device is device), None)

  def notify(self, device: Device) -> None:
    """Something was queued for the AC."""
    config = self._get_configuration(device)
    if config:
      config.wake.set()

  def key_exchanged(self, device: Device) -> None:
    """The AC completed a key exchange."""
    config = self._get_configuration(device)
    config.keys_exchanged = True
    self._start_session_if_ready(config)

  def session_broken(self, device: Device) -> None:
    """The bridge can't read what the AC sends. The next keep-alive starts a new session."""
    config = self._get_configuration(device)
    if config.has_session:  # Otherwise it was already counted.
      config.has_session = False
      self._count_failure(config)

  async def start(self, session: aiohttp.ClientSession):
    self._running = True
    await asyncio.gather(*(self._run(session, config) for config in self._configurations))

  async def stop(self):
    self._running = False
    for config in self._configurations:
      config.wake.set()

  async def _run(self, session: aiohttp.ClientSession, config: _NotifyConfiguration) -> None:
    while self._running:
      try:
        await self._keep_alive(session, config)
      except Exception:
        logging.exception(f'[KeepAlive] The loop of {config.device.name} failed, restarting it.')
        await asyncio.sleep(self._KEEP_ALIVE_INTERVAL)

  async def _keep_alive(self, session: aiohttp.ClientSession, config: _NotifyConfiguration) -> None:
    retried = False  # After an error answer, only one attempt is made at once.
    while self._running:
      config.wake.clear()
      queue_size = config.device.commands_queue.qsize()
      status = await self._perform_request(session, config)
      if status == HTTPStatus.ACCEPTED.value:
        retried = False
        if config.has_session and max(queue_size, config.device.commands_queue.qsize()) > 1:
          # give some time to clean up the queues
          await asyncio.sleep(self._TIME_TO_HANDLE_REQUESTS)
          continue
      elif status is not None and not retried and not self._is_offline(config.failures):
        retried = True
        continue
      # Without a key exchange, an accepted registration is going to count as a failure.
      await self._wait(config, self._delay(config.failures + int(config.registered)))

  async def _wait(self, config: _NotifyConfiguration, seconds: float) -> None:
    """Waits for the next attempt, which comes early only if the AC can be told of a command."""
    logging.debug('[KeepAlive] Waiting for notification or timeout')
    deadline = time.monotonic() + seconds
    had_session = config.has_session
    while self._running:
      try:
        await asyncio.wait_for(config.wake.wait(), timeout=deadline - time.monotonic())
      except TimeoutError:
        return
      config.wake.clear()
      if not config.has_session or config.failures:
        continue
      if not had_session:
        # The AC is still waiting for the answer to its key exchange, and may then fetch a command.
        had_session = True
        await asyncio.sleep(self._TIME_TO_HANDLE_REQUESTS)
      if config.device.commands_queue.qsize():
        return

  def _is_offline(self, failures: int) -> bool:
    return failures >= self._settings.offline_after_failures

  def _delay(self, failures: int) -> float:
    """Seconds until the next attempt, after a number of failures in a row."""
    if not self._is_offline(failures):
      return self._KEEP_ALIVE_INTERVAL
    # The limit on the exponent keeps the number from overflowing after days of failures.
    doublings = min(failures - self._settings.offline_after_failures, 30)
    return min(self._KEEP_ALIVE_INTERVAL * 2**doublings, self._settings.retry_cap)

  def _count_failure(self, config: _NotifyConfiguration) -> None:
    config.failures += 1
    if self._is_offline(config.failures):
      config.has_session = False
      config.device.available = False
      config.device.drop_all('AC unavailable')

  def _start_session_if_ready(self, config: _NotifyConfiguration) -> None:
    if not (config.registered and config.keys_exchanged):
      return
    config.registered = False
    config.has_session = True
    config.failures = 0
    if not config.device.available:
      config.device.available = True
      config.device.queue_status()
    config.wake.set()  # For what was queued since the registration.

  async def _perform_request(self, session: aiohttp.ClientSession,
                             config: _NotifyConfiguration) -> Optional[int]:
    """Sends one keep-alive. Returns the status of the AC's answer, None if there was none."""
    if config.registered:
      logging.error(f'[KeepAlive] {config.device.ip_address} did not complete a key exchange.')
      self._count_failure(config)
    config.registered = False
    config.keys_exchanged = False
    method = 'PUT' if config.has_session else 'POST'
    body = {
        'local_reg': {
            'ip': self._local_ip,
            'notify': int(config.device.commands_queue.qsize() > 0),
            'port': self._port,
            'uri': '/local_lan'
        }
    }
    url = f'http://{config.device.ip_address}/local_reg.json'
    logging.debug(f'[KeepAlive] Sending {method} {url} {json.dumps(body)}')
    status = None
    try:
      async with session.request(method, url, json=body, headers=config.headers, timeout=self._REQUEST_TIMEOUT) as resp:
        status = resp.status
        if status != HTTPStatus.ACCEPTED.value:
          resp_data = await resp.text()
          raise ConnectionError(f'{resp.status}, {resp_data}')
    except Exception as e:
      logging.error(f'[KeepAlive] Error: {repr(e)}')
      logging.error(f'[KeepAlive] Failed to connect to {config.device.ip_address}, maybe it is offline?')
      if status is not None:
        config.has_session = False
      self._count_failure(config)
      return status

    if method == 'POST':
      config.registered = True
      self._start_session_if_ready(config)
    elif config.has_session:  # Not if it broke in the meantime.
      config.failures = 0
    return status
