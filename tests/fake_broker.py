import asyncio
import functools
import itertools
import socket
import threading
from typing import Dict, List, Set, Tuple


@functools.lru_cache(maxsize=None)
def _background_loop() -> asyncio.AbstractEventLoop:
  loop = asyncio.new_event_loop()
  threading.Thread(target=loop.run_forever, name='fakes', daemon=True).start()
  return loop


def in_background(method):
  """Runs an async method on the event loop shared by all fakes, in its own thread.

  The real ACs and broker are separate machines: they go on when the bridge blocks its event loop.
  """

  @functools.wraps(method)
  async def wrapper(*args, **kwargs):
    return await asyncio.wrap_future(
        asyncio.run_coroutine_threadsafe(method(*args, **kwargs), _background_loop()))

  return wrapper


# Below the ports the system gives to outgoing connections (from 32768), which could otherwise take
# a port before its server starts to listen. Each port is handed out once.
_ports = itertools.count(20000)


def free_port() -> int:
  for port in _ports:
    with socket.socket() as sock:
      try:
        sock.bind(('', port))
        return port
      except OSError:
        pass  # Taken.


class FakeBroker:
  """A minimal MQTT 3.1.1 broker for one client (the bridge), QoS 0 only.

  It does not publish the client's last will. The port stays the same after a restart.
  """

  _CONNECT = 1
  _CONNACK = 2
  _PUBLISH = 3
  _SUBSCRIBE = 8
  _SUBACK = 9
  _PINGREQ = 12
  _PINGRESP = 13
  _DISCONNECT = 14
  _NOT_AUTHORIZED = 5

  def __init__(self):
    self.port = free_port()
    self.published: List[Tuple[str, bytes, bool]] = []  # topic, payload, retain
    self.retained: Dict[str, bytes] = {}
    self.subscriptions: Set[str] = set()  # Of the current connection. Replaced, never changed.
    self.connects = 0  # Login attempts, rejected ones included.
    self.reject_login = False
    self._server = None
    self._connections: Dict[asyncio.Task, asyncio.StreamWriter] = {}
    self._client = None  # Writer of the logged in client.

  @in_background
  async def start(self) -> None:
    self._server = await asyncio.start_server(self._serve, '127.0.0.1', self.port)

  @in_background
  async def stop(self) -> None:
    """Closes the client connection too."""
    if self._server:
      self._server.close()
      await self._server.wait_closed()
      self._server = None
    connections = dict(self._connections)
    for writer in connections.values():
      writer.close()
    await asyncio.gather(*connections)
    self.subscriptions = set()

  @in_background
  async def send(self, topic: str, payload: str) -> None:
    """Delivers a message to the bridge, whether it subscribed to the topic or not."""
    if not self._client:
      raise ConnectionError('The bridge is not connected to the broker.')
    await self._write(self._client, self._PUBLISH, self._string(topic) + payload.encode('utf-8'))

  async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    self._connections[asyncio.current_task()] = writer
    try:
      while await self._handle_packet(writer, *await self._read_packet(reader)):
        pass
    except (asyncio.IncompleteReadError, ConnectionError):
      pass  # The connection was closed.
    finally:
      if self._client is writer:
        self._client = None
      writer.close()
      del self._connections[asyncio.current_task()]

  async def _handle_packet(self, writer: asyncio.StreamWriter, header: int, body: bytes) -> bool:
    """Returns whether the connection stays open."""
    packet_type = header >> 4
    if packet_type == self._CONNECT:
      self.connects += 1
      if self.reject_login:
        await self._write(writer, self._CONNACK, bytes([0, self._NOT_AUTHORIZED]))
        return False
      self._client = writer
      self.subscriptions = set()
      await self._write(writer, self._CONNACK, bytes([0, 0]))
    elif packet_type == self._PUBLISH:
      if header & 0b110:
        raise NotImplementedError('Only QoS 0 is supported.')
      topic, payload = self._split_string(body)
      retain = bool(header & 1)
      if retain and payload:
        self.retained[topic] = payload
      elif retain:
        self.retained.pop(topic, None)
      self.published.append((topic, payload, retain))
    elif packet_type == self._SUBSCRIBE:
      packet_id, rest = body[:2], body[2:]
      topics = []
      while rest:
        topic, rest = self._split_string(rest)
        topics.append(topic)
        rest = rest[1:]  # Requested QoS.
      self.subscriptions = self.subscriptions.union(topics)
      await self._write(writer, self._SUBACK, packet_id + bytes(len(topics)))
    elif packet_type == self._PINGREQ:
      await self._write(writer, self._PINGRESP, b'')
    elif packet_type == self._DISCONNECT:
      return False
    else:
      raise NotImplementedError(f'Unsupported MQTT packet type {packet_type}.')
    return True

  @staticmethod
  async def _read_packet(reader: asyncio.StreamReader) -> Tuple[int, bytes]:
    header = (await reader.readexactly(1))[0]
    length = shift = 0
    while True:
      byte = (await reader.readexactly(1))[0]
      length |= (byte & 127) << shift
      shift += 7
      if byte < 128:
        return header, await reader.readexactly(length)

  @staticmethod
  async def _write(writer: asyncio.StreamWriter, packet_type: int, body: bytes) -> None:
    length = len(body)
    encoded_length = bytearray()
    while True:
      length, byte = divmod(length, 128)
      encoded_length.append(byte | (128 if length else 0))
      if not length:
        break
    writer.write(bytes([packet_type << 4]) + encoded_length + body)
    await writer.drain()

  @staticmethod
  def _string(text: str) -> bytes:
    data = text.encode('utf-8')
    return len(data).to_bytes(2, 'big') + data

  @staticmethod
  def _split_string(data: bytes) -> Tuple[str, bytes]:
    end = 2 + int.from_bytes(data[:2], 'big')
    return data[2:end].decode('utf-8'), data[end:]
