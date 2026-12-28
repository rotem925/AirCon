import asyncio
from dataclasses import fields
import enum
import logging
import paho.mqtt.client as mqtt
from typing import List, Tuple

from .aircon import Device
from .properties import AcWorkMode, FglOperationMode


class MqttClient(mqtt.Client):
  """The network runs in a background thread, which only hands messages over to the event loop."""

  def __init__(self, client_id: str, mqtt_topics: dict, devices: [Device],
               discovery_messages: List[Tuple[str, str]]):
    super().__init__(client_id=client_id, clean_session=True)
    self._mqtt_topics = mqtt_topics
    self._devices = devices
    self._discovery_messages = discovery_messages  # topic, JSON payload
    self._event_loop = None  # type: asyncio.AbstractEventLoop
    self._logged_outage = False

    self.on_connect = self.mqtt_on_connect
    self.on_connect_fail = self.mqtt_on_connect_fail
    self.on_disconnect = self.mqtt_on_disconnect
    self.on_message = self.mqtt_on_message

  def start(self, loop: asyncio.AbstractEventLoop, host: str, port: int) -> None:
    """Connects in the background, and keeps trying while the broker is down."""
    self._event_loop = loop
    self.reconnect_delay_set(min_delay=1, max_delay=60)
    self.connect_async(host, port)
    self.loop_start()

  def mqtt_on_connect(self, client: mqtt.Client, userdata, flags, rc):
    if rc != mqtt.CONNACK_ACCEPTED:
      logging.error('MQTT broker refused the connection. {}'.format(mqtt.connack_string(rc)))
      return
    self._logged_outage = False
    logging.info('Connected to the MQTT broker.')
    self._event_loop.call_soon_threadsafe(self._on_connected)

  def mqtt_on_connect_fail(self, client: mqtt.Client, userdata):
    self._log_outage('Cannot connect to the MQTT broker.')

  def mqtt_on_disconnect(self, client: mqtt.Client, userdata, rc):
    if rc != mqtt.MQTT_ERR_SUCCESS:
      self._log_outage('Disconnected from the MQTT broker. {}'.format(mqtt.error_string(rc)))

  def _log_outage(self, message: str) -> None:
    """A warning once, and at DEBUG until the broker accepts a connection again."""
    level = logging.DEBUG if self._logged_outage else logging.WARNING
    self._logged_outage = True
    logging.log(level, message)

  def mqtt_on_message(self, client: mqtt.Client, userdata, message: mqtt.MQTTMessage):
    self._event_loop.call_soon_threadsafe(self._handle_message, message.topic, message.payload)

  def _on_connected(self) -> None:
    for device in self._devices:
      self.subscribe([(self._mqtt_topics['sub'].format(device.mac_address, data_field.name), 0)
                      for data_field in fields(device.get_all_properties())])
    # Subscribe to subscription updates.
    self.subscribe('$SYS/broker/log/M/subscribe/#')
    self.publish(self._mqtt_topics['lwt'], payload='online', retain=True)
    for topic, payload in self._discovery_messages:
      self.publish(topic, payload=payload, retain=True)
    # What was published while the connection was down is lost.
    for device in self._devices:
      device.republish()

  def _handle_message(self, topic: str, payload: bytes) -> None:
    logging.debug('MQTT message Topic: {}, Payload {}'.format(topic, payload))
    if topic.startswith('$SYS/broker/log/M/subscribe'):
      return self.mqtt_on_subscribe(payload)
    mac_address = topic.rsplit('/', 3)[1]
    prop_name = topic.rsplit('/', 3)[2]
    device = next((d for d in self._devices if d.mac_address == mac_address), None)
    if not device:
      logging.warning(f'Ignored the MQTT command {topic} {payload}: unknown AC.')
      return
    try:
      value = payload.decode('utf-8')
      if prop_name == 't_work_mode' and value == 'fan_only':
        value = 'FAN'
      device.queue_command(prop_name, value.upper())
    except Exception as ex:
      logging.warning(f'{device.name}: Ignored the MQTT command {topic} {payload}: {ex!r}')

  def mqtt_on_subscribe(self, payload: bytes):
    # The last segment in the space delimited string is the topic.
    topic = payload.decode('utf-8').rsplit(' ', 1)[-1]
    if topic not in self._mqtt_topics['pub']:
      return
    mac_address = topic.rsplit('/', 3)[1]
    prop_name = topic.rsplit('/', 3)[2]

    for device in self._devices:
      if device.mac_address != mac_address:
        continue
      chosen_device = device

    self.mqtt_publish_update(chosen_device.mac_address, prop_name,
                             chosen_device.get_property(prop_name),
                             retain=False)

  def mqtt_publish_update(self, mac_address: str, property_name: str, value, retain: bool = False) -> None:
    if isinstance(value, enum.Enum):
      payload = 'fan_only' if (value is AcWorkMode.FAN or
                               value is FglOperationMode.FAN) else value.name.lower()
    else:
      payload = str(value)
    self.publish(self._mqtt_topics['pub'].format(mac_address, property_name),
                 payload=payload.encode('utf-8'), retain=retain)
