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


# The situations of an AC, and what the bridge sends it next:
#
#   no session      has_session=False                            POST
#   registered      registered=True, until its key exchange      POST if that doesn't come in time
#   working         has_session=True, available                  PUT
#   on probation    has_session=True, unavailable: a new session PUT
#                   after too many that did not work
#
# Probation ends well once no counter is at the limit. It ends with "no session" on an error, an
# unreadable message, or a PUT accepted after the AC fetched every question and answered none.
#
# The AC is unavailable, and retried ever more slowly, once one of these counters reaches
# `offline_after_failures`:
#
#                    goes up on                                  goes back to 0 on
#   failures         every attempt or session that failed        an accepted PUT, or a new session of
#                                                                an unavailable AC
#   broken_sessions  a session with an unreadable message, or    a readable message
#                    on probation with no answers
#   rejected_puts    a PUT that got an error                     an accepted PUT
@dataclass
class _NotifyConfiguration:
  device: Device
  headers: dict
  failures: int = 0  # In a row.
  broken_sessions: int = 0  # In a row, without a readable message from the AC in between.
  rejected_puts: int = 0  # In a row, without an accepted one in between.
  retried: bool = False  # The immediate retry was used. An accepted PUT gives it back.
  has_session: bool = False
  registered: bool = False  # The AC accepted a new session, which waits for its key exchange.
  keys_exchanged: bool = False  # Since the last request for a new session.
  busy_until: float = 0.0  # time.monotonic(). The AC still handles what the bridge sent it.
  # What was already logged, so that a fault that persists is logged once.
  logged_unavailable: bool = False
  logged_session: bool = False
  logged_crash: bool = False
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

  def more_waiting(self, device: Device) -> None:
    """The AC fetched something, and has to be told of the rest once it had time to answer."""
    config = self._get_configuration(device)
    config.busy_until = time.monotonic() + self._TIME_TO_HANDLE_REQUESTS
    config.wake.set()

  def key_exchanged(self, device: Device) -> None:
    """The AC completed a key exchange."""
    config = self._get_configuration(device)
    config.keys_exchanged = True
    config.busy_until = time.monotonic() + self._TIME_TO_HANDLE_REQUESTS
    self._start_session_if_ready(config)

  def session_broken(self, device: Device) -> None:
    """The bridge can't read what the AC sends. The next keep-alive starts a new session."""
    config = self._get_configuration(device)
    if config.has_session:  # Otherwise it was already counted.
      config.has_session = False
      config.broken_sessions += 1
      self._count_failure(config, 'its messages can\'t be read')
      config.wake.set()  # The time until the next attempt may have changed.

  def session_readable(self, device: Device) -> None:
    """The bridge could read a message from the AC."""
    config = self._get_configuration(device)
    config.broken_sessions = 0
    if not config.rejected_puts:
      config.logged_session = False  # This session works, so the next one is news.
    if config.has_session and not self._on_probation(config):
      self._set_available(config)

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
        level = logging.DEBUG if config.logged_crash else logging.ERROR
        config.logged_crash = True
        logging.log(level, f'[KeepAlive] The loop of {config.device.name} failed, restarting it.',
                    exc_info=True)
        await asyncio.sleep(self._delay(config))

  async def _keep_alive(self, session: aiohttp.ClientSession, config: _NotifyConfiguration) -> None:
    while self._running:
      config.wake.clear()
      status = await self._perform_request(session, config)
      answered = status is not None
      if (answered and status != HTTPStatus.ACCEPTED.value and not config.retried and
          not self._is_offline(config)):
        config.retried = True
        continue
      await self._wait(config, answered)
      config.logged_crash = False

  async def _wait(self, config: _NotifyConfiguration, answered: bool) -> None:
    """Waits for the next attempt, which comes early only if the AC can be told of a command:
    it has a session, and answered the last attempt."""
    logging.debug(f'[KeepAlive] {config.device.name}: waiting for notification or timeout')
    start = time.monotonic()
    while self._running:
      remaining = start + self._delay(config) - time.monotonic()
      try:
        await asyncio.wait_for(config.wake.wait(), timeout=remaining)
      except TimeoutError:
        return
      config.wake.clear()
      await asyncio.sleep(config.busy_until - time.monotonic())  # Not at all if it has passed.
      if config.has_session and answered and config.device.commands_queue.qsize():
        return

  def _is_offline(self, config: _NotifyConfiguration) -> bool:
    return max(config.failures, config.broken_sessions,
               config.rejected_puts) >= self._settings.offline_after_failures

  def _on_probation(self, config: _NotifyConfiguration) -> bool:
    """Whether the AC has a session that still has to show that it works."""
    return config.has_session and self._is_offline(config)

  def _delay(self, config: _NotifyConfiguration) -> float:
    """Seconds from one attempt to the next."""
    # Without a key exchange, an accepted registration is going to count as a failure.
    failures = max(config.failures + int(config.registered), config.broken_sessions,
                   config.rejected_puts)
    if failures < self._settings.offline_after_failures:
      return self._KEEP_ALIVE_INTERVAL
    # The limit on the exponent keeps the number from overflowing after days of failures.
    doublings = min(failures - self._settings.offline_after_failures, 30)
    return min(self._KEEP_ALIVE_INTERVAL * 2**doublings, self._settings.retry_cap)

  def _set_available(self, config: _NotifyConfiguration) -> None:
    if not config.device.available:
      logging.info(f'{config.device.name}: available.')
      config.logged_unavailable = False
      config.device.available = True

  def _count_failure(self, config: _NotifyConfiguration, reason: str) -> None:
    config.failures += 1
    if self._is_offline(config):
      if not config.logged_unavailable:
        config.logged_unavailable = True
        logging.warning(f'{config.device.name}: unavailable, {reason}.')
      config.has_session = False
      config.device.available = False
      config.device.drop_all('AC unavailable')

  def _start_session_if_ready(self, config: _NotifyConfiguration) -> None:
    if not (config.registered and config.keys_exchanged):
      return
    config.registered = False
    config.has_session = True
    level = logging.DEBUG if config.logged_session else logging.INFO
    config.logged_session = True
    logging.log(level, f'{config.device.name}: new session.')
    if not config.device.available:
      config.failures = 0
      if not self._on_probation(config):
        self._set_available(config)
      config.device.queue_status()
    config.wake.set()  # For what was queued since the registration.

  async def _perform_request(self, session: aiohttp.ClientSession,
                             config: _NotifyConfiguration) -> Optional[int]:
    """Sends one keep-alive. Returns the status of the AC's answer, None if there was none."""
    if config.registered:
      logging.debug(f'[KeepAlive] {config.device.name} did not complete a key exchange.')
      self._count_failure(config, 'it did not complete a key exchange')
    config.registered = False
    config.keys_exchanged = False
    method = 'PUT' if config.has_session else 'POST'
    waiting = config.device.commands_queue.qsize() > 0
    body = {
        'local_reg': {
            'ip': self._local_ip,
            'notify': int(waiting),
            'port': self._port,
            'uri': '/local_lan'
        }
    }
    url = f'http://{config.device.ip_address}/local_reg.json'
    logging.debug(f'[KeepAlive] Sending {method} {url} {json.dumps(body)} to {config.device.name}')
    status = None
    try:
      async with session.request(method, url, json=body, headers=config.headers, timeout=self._REQUEST_TIMEOUT) as resp:
        status = resp.status
        if status != HTTPStatus.ACCEPTED.value:
          resp_data = await resp.text()
          raise ConnectionError(f'{resp.status}, {resp_data}')
    except Exception as e:
      logging.debug(f'[KeepAlive] {config.device.name}: Error: {repr(e)}')
      logging.debug(f'[KeepAlive] Failed to connect to {config.device.name} '
                    f'({config.device.ip_address}), maybe it is offline?')
      if status is not None:
        config.has_session = False
        if method == 'PUT':
          config.rejected_puts += 1
      self._count_failure(config, repr(e))
      return status

    if method == 'POST':
      config.registered = True
      self._start_session_if_ready(config)
    elif config.has_session:  # Not if it broke in the meantime.
      config.failures = 0
      config.rejected_puts = 0
      config.retried = False
      if not self._on_probation(config):
        self._set_available(config)
      elif not waiting:
        # The AC fetched the questions since the last attempt, and answered none of them. A new
        # session asks again, after a longer wait each time.
        config.has_session = False
        config.broken_sessions += 1
    return status
