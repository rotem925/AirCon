import aiohttp
from aiohttp import web
from aiohttp.web import AppRunner  # conftest.py replaces web.AppRunner, for the bridge only.
import asyncio
import base64
from Crypto.Cipher import AES
from dataclasses import fields
import hmac
from http import HTTPStatus
import json
import random
import secrets
import string
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

from aircon.properties import AcProperties
from fake_broker import in_background

# Where each property lives in t_control_value: (change flag bit, lowest value bit, value mask).
# Written out here, not taken from aircon/control_value.py, so that a mistake there is noticed.
_CONTROL_FIELDS = {
    't_fan_speed': (0, 1, 15),
    't_power': (5, 6, 1),
    't_work_mode': (8, 9, 7),
    't_temp_heatcold': (12, 13, 1),
    't_eco': (14, 15, 1),
    't_temp': (16, 17, 63),
    't_fan_power': (24, 25, 1),
    't_fan_leftright': (26, 27, 1),
    't_fan_mute': (28, 29, 1),
    't_temptype': (30, 31, 1),
}


class _Stream:
  """One direction of a session: a single AES-CBC stream over all its messages."""

  def __init__(self, lanip_key: bytes, seed: bytes):

    def build_key(suffix: bytes) -> bytes:
      msg = seed + suffix
      return hmac.digest(lanip_key, hmac.digest(lanip_key, msg, 'sha256') + msg, 'sha256')

    self._sign_key = build_key(b'0')
    self._cipher = AES.new(build_key(b'1'), AES.MODE_CBC, build_key(b'2')[:AES.block_size])

  def _sign(self, text: bytes) -> str:
    return base64.b64encode(hmac.digest(self._sign_key, text, 'sha256')).decode('utf-8')

  def encrypt(self, message: dict) -> dict:
    text = json.dumps(message).encode('utf-8')
    padded = text + bytes(-len(text) % AES.block_size)
    return {
        'enc': base64.b64encode(self._cipher.encrypt(padded)).decode('utf-8'),
        'sign': self._sign(text)
    }

  def decrypt(self, message: dict) -> dict:
    text = self._cipher.decrypt(base64.b64decode(message['enc'])).rstrip(b'\0')
    if self._sign(text) != message['sign']:
      raise ValueError('The bridge sent a message with a wrong signature.')
    return json.loads(text)


class FakeAc:
  """The AC's side of the protocol, for an AC of type AcDevice.

  mode 'control_value': the AC also has t_control_value, always built from `values` (it is not a
  key in `values`). mode 'separate': the AC has no t_control_value and answers for it only if
  `report_instead` has a value for it.
  """

  _SESSION_TIMEOUT = 15.0

  def __init__(self, ip: str, mac: str, bridge_port: int, mode: str = 'control_value'):
    if mode not in ('control_value', 'separate'):
      raise ValueError(f'Unknown mode {mode}')
    self.ip = ip
    self.mac = mac
    self.bridge_port = bridge_port
    self.mode = mode
    self.name = f'Test AC {ip.rsplit(".", 1)[-1]}'
    self.config = {
        'name': self.name,
        'app': 'tornado-us',
        'model': 'AEH-W4A1',
        'sw_version': 'test 1.0',
        'dsn': 'TESTDSN',
        'temp_type': 'C',
        'mac_address': mac,
        'ip_address': ip,
        'lanip_key': 'made-up-key-for-tests-' + mac,
        'lanip_key_id': 1234,
    }
    self.values: Dict[str, Any] = {data_field.name: 0 for data_field in fields(AcProperties)}
    del self.values['t_control_value']
    self.values.update(t_power=1, t_work_mode=2, t_temp=24, f_temp_in=77.0, f_humidity=50)
    self.ignore_commands = False
    self.power_on_temp: Optional[int] = None  # The target this AC goes to by itself when turned on.
    self.apply_delay = 0.0  # Seconds from fetching a write until the AC reports the new value.
    self.report_instead: Dict[str, Any] = {}  # Also changes t_control_value, for its fields.
    self.silent_properties: Set[str] = set()
    self.delay = 0.0
    self.reject = False  # Answers every registration with an error.
    self.reject_puts = False  # Accepts new sessions, but answers every PUT with an error.
    self.never_fetch = False  # Ignores that commands are waiting.
    self.key_exchange_delay = 0.0
    self.lose_key_exchanges = False  # Accepts a registration, but its key exchange gets lost.
    self.corrupt_sessions = False  # Every new session is like after corrupt_session().
    self.requests: List[Tuple[float, str, str]] = []  # time.monotonic(), method, path
    self.fetched: List[dict] = []  # Empty answers (nothing was waiting) are left out.
    self.fetch_times: List[float] = []  # time.monotonic() of each one in `fetched`.
    self.key_exchanges = 0
    self.errors: List[str] = []  # What went wrong in the AC's own requests to the bridge.

    self._runner = None
    self._client = None
    self._bridge_url = None
    self._registered = False
    self._from_bridge = None  # type: _Stream
    self._to_bridge = None  # type: _Stream
    self._seq_no = 0
    self._tasks = set()
    # One exchange with the bridge at a time: the order of the messages is part of the encryption.
    self._exchange = None  # type: asyncio.Lock

  @in_background
  async def start(self) -> None:
    self._exchange = asyncio.Lock()
    # The bridge knows an AC by the address its requests come from.
    self._client = aiohttp.ClientSession(connector=aiohttp.TCPConnector(local_addr=(self.ip, 0)),
                                         timeout=aiohttp.ClientTimeout(total=5.0))
    app = web.Application()
    app.add_routes([
        web.post('/local_reg.json', self._registration_handler),
        web.put('/local_reg.json', self._registration_handler)
    ])
    self._runner = AppRunner(app, access_log=None, shutdown_timeout=0.1)
    await self._runner.setup()
    await web.TCPSite(self._runner, self.ip, 80).start()

  @in_background
  async def stop(self) -> None:
    """Refuses connections and stops talking, like a frozen AC. The session is still known after
    start(); call forget_session() too for an AC that was powered off."""
    if not self._runner:
      return
    runner, self._runner = self._runner, None
    await runner.cleanup()
    # Lets a running exchange end, so both sides of the encryption stay in step.
    async with self._exchange:
      await self._client.close()

  def forget_session(self) -> None:
    self._registered = False
    self._from_bridge = self._to_bridge = None

  def corrupt_session(self) -> None:
    """The bridge can't read anything the AC posts, until the next key exchange."""
    self._to_bridge = _Stream(secrets.token_bytes(16), b'')

  def press_remote(self, name: str, value) -> None:
    if name not in self.values:
      raise KeyError(name)
    self.values[name] = value

  @in_background
  async def report(self, name: str, value) -> None:
    """Posts a value unasked, and has that value from now on. Waits for a session if needed."""
    deadline = time.monotonic() + self._SESSION_TIMEOUT
    while not self._to_bridge:
      if time.monotonic() > deadline:
        raise TimeoutError('The bridge did not start a session.')
      await asyncio.sleep(0.01)
    async with self._exchange:
      if not self._runner:
        raise RuntimeError('The AC is stopped.')
      if name in self.values:
        self.values[name] = value
      elif name == 't_control_value' and self.mode == 'control_value':
        self._apply_control_value(value, only_flagged=False)
      await self._post_value('/local_lan/property/datapoint.json', name, value)

  async def _registration_handler(self, request: web.Request) -> web.Response:
    self.requests.append((time.monotonic(), request.method, request.path))
    registration = (await request.json())['local_reg']
    if self.delay:
      await asyncio.sleep(self.delay)
    if self.reject or self.reject_puts and request.method == 'PUT':
      return web.Response(status=HTTPStatus.INTERNAL_SERVER_ERROR.value)
    new_session = request.method == 'POST'
    if new_session:
      self._registered = True
    elif not self._registered:
      return web.Response(status=HTTPStatus.NOT_FOUND.value)
    response = web.Response(status=HTTPStatus.ACCEPTED.value)
    try:
      await response.prepare(request)
      await response.write_eof()
    except ConnectionError:
      pass  # The bridge stopped waiting for the answer. The AC does its part anyway.
    task = asyncio.create_task(self._follow_up(registration, new_session))
    self._tasks.add(task)
    task.add_done_callback(self._tasks.discard)
    return response

  async def _follow_up(self, registration: dict, new_session: bool) -> None:
    """What the AC does after it answered a registration."""
    async with self._exchange:
      if not self._runner:
        return
      self._bridge_url = f'http://{registration["ip"]}:{registration["port"]}'
      try:
        if new_session:
          try:
            await self._exchange_keys(registration['uri'])
          except Exception:
            self.forget_session()
            raise
        if registration['notify'] and self._from_bridge and not self.never_fetch:
          await self._fetch_command(registration['uri'])
      except Exception as ex:
        self.errors.append(repr(ex))

  async def _exchange_keys(self, uri: str) -> None:
    await asyncio.sleep(self.key_exchange_delay)
    if self.lose_key_exchanges:
      raise ConnectionError('The key exchange got lost.')
    random_1 = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
    time_1 = time.monotonic_ns() % 2**40
    key = {
        'ver': 1,
        'proto': 1,
        'random_1': random_1,
        'time_1': time_1,
        'key_id': self.config['lanip_key_id']
    }
    async with self._client.post(f'{self._bridge_url}{uri}/key_exchange.json',
                                 json={'key_exchange': key}) as resp:
      resp.raise_for_status()
      answer = await resp.json()
    lanip_key = self.config['lanip_key'].encode('utf-8')
    random_2, time_2 = answer['random_2'], answer['time_2']
    self._from_bridge = _Stream(lanip_key, f'{random_1}{random_2}{time_1}{time_2}'.encode('utf-8'))
    self._to_bridge = _Stream(lanip_key, f'{random_2}{random_1}{time_2}{time_1}'.encode('utf-8'))
    self.key_exchanges += 1
    if self.corrupt_sessions:
      self.corrupt_session()

  async def _fetch_command(self, uri: str) -> None:
    from_bridge = self._from_bridge
    async with self._client.get(f'{self._bridge_url}{uri}/commands.json') as resp:
      resp.raise_for_status()
      data = from_bridge.decrypt(await resp.json())['data']
    if not data:
      return
    self.fetch_times.append(time.monotonic())
    self.fetched.append(data)
    for entry in data.get('properties', []):
      if self.ignore_commands:
        continue
      name, value = entry['property']['name'], entry['property']['value']
      turned_on = name == 't_power' and value == 1 and self.values.get('t_power') == 0
      if self.apply_delay:
        asyncio.get_running_loop().call_later(self.apply_delay, self._apply, name, value)
      else:
        self._apply(name, value)
      if turned_on and self.power_on_temp is not None:
        self.values['t_temp'] = self.power_on_temp
        await self._post_value('/local_lan/property/datapoint.json', 't_temp', self.power_on_temp)
    for entry in data.get('cmds', []):
      name = parse_qs(urlparse(entry['cmd']['resource']).query)['name'][0]
      value = self._current_value(name)
      if value is not None and name not in self.silent_properties:
        await self._post_value(entry['cmd']['uri'], name, value)

  async def _post_value(self, uri: str, name: str, value) -> None:
    if not self._to_bridge:
      return  # The session was forgotten in the meantime.
    update = {'seq_no': self._seq_no, 'data': {'name': name, 'value': value}}
    message = self._to_bridge.encrypt(update)
    self._seq_no += 1
    async with self._client.post(f'{self._bridge_url}{uri}', json=message) as resp:
      if resp.status != HTTPStatus.OK.value:
        self.errors.append(f'The bridge answered {resp.status} to the value of {name}.')

  def _current_value(self, name: str):
    """What the AC answers when asked, None for a property it doesn't have."""
    if name in self.report_instead:
      return self.report_instead[name]
    if name == 't_control_value' and self.mode == 'control_value':
      return sum((self._current_value(field_name) & mask) << shift
                 for field_name, (_, shift, mask) in _CONTROL_FIELDS.items())
    return self.values.get(name)

  def _apply(self, name: str, value) -> None:
    if name == 't_control_value' and self.mode == 'control_value':
      self._apply_control_value(value, only_flagged=True)
    elif name in self.values:
      self.values[name] = value
    else:
      self.errors.append(f'The bridge wrote {name}, which this AC does not have.')

  def _apply_control_value(self, control: int, only_flagged: bool) -> None:
    for name, (flag, shift, mask) in _CONTROL_FIELDS.items():
      if not only_flagged or control >> flag & 1:
        self.values[name] = control >> shift & mask
