from aiohttp import web
import base64
from Crypto.Cipher import AES
from http import HTTPStatus
import json
import math
import logging
import random
import string
import time
from typing import Callable

from .config import Config, Encryption
from .aircon import Device
from .error import Error, KeyIdReplaced, UnreadableMessage


class QueryHandlers:

  def __init__(self, devices: [Device], key_exchanged: Callable[[Device], None],
               session_broken: Callable[[Device], None],
               session_readable: Callable[[Device], None],
               more_waiting: Callable[[Device], None]):
    self._key_exchanged = key_exchanged
    self._session_broken = session_broken
    self._session_readable = session_readable
    self._more_waiting = more_waiting
    self._devices_map = {}
    for device in devices:
      self._devices_map[device.ip_address] = device
    self._unknown_ips = set()  # Already logged.
    self._failing = set()  # (IP, kind of fault) logged and not over yet.
    self._unused = set()  # (IP, value name) the AC sends and the bridge does not use, logged once.

  def _get_requesting_device(self, request: web.Request) -> Device:
    """The AC that sent the request. Refuses a request from any other address."""
    device = self._devices_map.get(request.remote)
    if not device:
      if request.remote not in self._unknown_ips:
        self._unknown_ips.add(request.remote)
        logging.warning(f'Refused a request from {request.remote}, which is not a configured AC.')
      raise web.HTTPNotFound()
    return device

  def _log_fault(self, device: Device, kind: str, message: str, exc_info: bool = False) -> None:
    """An error the first time, and at DEBUG while the same fault goes on."""
    key = (device.ip_address, kind)
    level = logging.DEBUG if key in self._failing else logging.ERROR
    self._failing.add(key)
    logging.log(level, f'{device.name}: {message}', exc_info=exc_info)

  def _fault_over(self, device: Device, kind: str) -> None:
    self._failing.discard((device.ip_address, kind))

  def _log_unused(self, device: Device, name: str) -> None:
    """Not a fault: information the first time, and at DEBUG after that."""
    key = (device.ip_address, name)
    level = logging.DEBUG if key in self._unused else logging.INFO
    self._unused.add(key)
    logging.log(level, f'{device.name}: sends {name}, which the bridge does not use.')

  async def key_exchange_handler(self, request: web.Request) -> web.Response:
    """Handles a key exchange.
    Accepts the AC's random and time and pass its own.
    Note that a key encryption component is the lanip_key, mapped to the
    lanip_key_id provided by the AC. This secret part is provided by HiSense
    server. Fortunately the lanip_key_id (and lanip_key) are static for a given
    AC.
    """
    device = self._get_requesting_device(request)
    updated_keys = {}
    post_data = await request.text()
    data = json.loads(post_data)
    try:
      key = data['key_exchange']
      if key['ver'] != 1 or key['proto'] != 1 or key.get('sec'):
        self._log_fault(device, 'key exchange', f'Invalid key exchange: {data}')
        raise web.HTTPBadRequest(reason=f'Invalid key exchange: {data}')
      updated_keys = device.update_key(key)
    except KeyIdReplaced as e:
      self._log_fault(device, 'key exchange', f'{e.title} {e.message}')
      return web.Response(status=HTTPStatus.NOT_FOUND.value, reason=f'{e.title}\n{e.message}')
    self._fault_over(device, 'key exchange')
    self._key_exchanged(device)
    return web.json_response(updated_keys)

  async def command_handler(self, request: web.Request) -> web.Response:
    """Handles a command request.
    Request arrives from the AC. takes a command from the queue,
    builds the JSON, encrypts and signs it, and sends it to the AC.
    """
    command = {}
    device = self._get_requesting_device(request)
    command['seq_no'] = device.get_command_seq_no()
    command['data'] = device.next_command() or {}
    if command['data'] and not device.commands_queue.empty():
      self._more_waiting(device)  # The AC takes one at a time, and has to be told of the rest.
    return web.json_response(self._encrypt_and_sign(device, command))

  async def property_update_handler(self, request: web.Request) -> web.Response:
    """Handles a property update request.
    Decrypts, validates, and pushes the value into the local properties store.
    """
    device = self._get_requesting_device(request)
    post_data = await request.text()
    data = json.loads(post_data)
    try:
      update = self._decrypt_and_validate(device, data)
    except UnreadableMessage as e:
      self._log_fault(device, 'unreadable', str(e))
      self._session_broken(device)
      return web.Response(status=HTTPStatus.BAD_REQUEST.value, reason='Failed to parse property.')
    except Error:
      self._log_fault(device, 'decode', 'Failed to parse property.', exc_info=True)
      return web.Response(status=HTTPStatus.BAD_REQUEST.value, reason='Failed to parse property.')
    self._fault_over(device, 'decode')
    response = web.Response()
    if not device.is_update_valid(update['seq_no']):
      return response
    name = None
    try:
      if not update['data']:
        logging.debug('{}: Unsupported update message = {}'.format(device.name, update['seq_no']))
        return response
      name = update['data']['name']
      # Fix A/C typos.
      if name == 'f_votage':
        name = 'f_voltage'
      try:
        data_type = device.get_property_type(name)
      except KeyError:
        self._log_unused(device, name)
        return response
      value = data_type(update['data']['value'])
      device.handle_report(name, value)
      self._fault_over(device, f'report {name}')
    except Exception as ex:
      self._log_fault(device, f'report {name}', f'Failed to handle {update}. Exception = {ex}')
      #TODO: Should return internal error?
    return response

  async def get_status_handler(self, request: web.Request) -> web.Response:
    """Handles get status request (by a smart home hub).
    Returns the current internally stored state of the AC.
    """
    devices = []
    for device in self._devices_map.values():
      if 'device_ip' in request.query.keys() and device.ip_address != request.query['device_ip']:
        continue
      devices.append({'ip': device.ip_address, 'props': device.get_all_properties().to_dict()})
    return web.json_response({'devices': devices})

  async def queue_command_handler(self, request: web.Request) -> web.Response:
    """Handles queue command request (by a smart home hub).
    """
    device = self._devices_map.get(request.query.get('device_ip'))
    if not device:
      if len(self._devices_map) == 1:
        device = list(self._devices_map.values())[0]
      else:
        raise web.HTTPBadRequest(reason=f'Device "{request.query.get("device_ip")}" not found.')
    try:
      device.queue_command(request.query['property'], request.query['value'])
    except Exception as ex:
      logging.exception(f'{device.name}: Failed to queue command.')
      raise web.HTTPBadRequest(f'Failed to queue command:\n{ex!r}')
    return web.json_response({'queued_commands': device.commands_queue.qsize()})

  def _encrypt_and_sign(self, device: Device, data: dict) -> dict:
    text = json.dumps(data)
    logging.debug('Encrypting: {} for {}'.format(text, device.name))
    text = text.encode('utf-8')
    encryption = device.get_app_encryption()
    return {
        "enc": base64.b64encode(encryption.cipher.encrypt(self.pad(text))).decode('utf-8'),
        "sign": base64.b64encode(Encryption.hmac_digest(encryption.sign_key, text)).decode('utf-8')
    }

  def _decrypt_and_validate(self, device: Device, data: dict) -> dict:
    encryption = device.get_dev_encryption()
    try:
      text = self.unpad(encryption.cipher.decrypt(base64.b64decode(data['enc'])))
      received_sign = data['sign']
    except (KeyError, TypeError, ValueError) as ex:
      raise UnreadableMessage(f'Failed to decrypt a message, {ex!r}.')
    sign = base64.b64encode(Encryption.hmac_digest(encryption.sign_key, text)).decode('utf-8')
    if sign != received_sign:
      raise UnreadableMessage('Invalid signature of a message.')
    self._session_readable(device)
    self._fault_over(device, 'unreadable')
    logging.debug('Decrypted: %s from %s', text.decode('utf-8'), device.name)
    try:
      return json.loads(text.decode('utf-8'))
    except Exception as ex:
      raise Error(f'Failed to decode message, {ex!r}:\n{text.decode("utf-8")}')

  @staticmethod
  def pad(data: bytes):
    """Zero padding for AES data encryption (non standard)."""
    new_size = math.ceil(len(data) / AES.block_size) * AES.block_size
    return data.ljust(new_size, bytes([0]))

  @staticmethod
  def unpad(data: bytes):
    """Remove Zero padding for AES data encryption (non standard)."""
    return data.rstrip(bytes([0]))
