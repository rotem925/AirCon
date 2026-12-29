import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, fields
import enum
import heapq
import logging
import random
import re
import string
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import queue
from Crypto.Cipher import AES

from . import control_value
from .config import Config, Encryption
from .error import Error
from .properties import (AcProperties, AirFlow, AirFlowState, Economy, FanSpeed, FastColdHeat,
                         FglProperties, FglBProperties, HumidifierProperties, Properties, Power,
                         AcWorkMode, Quiet, TemperatureUnit)
from .settings import Settings


@dataclass
class PendingCommand:
  """A command that waits for the AC to report the values it asked for."""
  name: str  # The property written to the AC.
  command: Dict  # What the AC fetches.
  expected: Dict[str, Any]  # The values that confirm it, by property.
  attempts: int = 1  # 2 after it was sent once more.
  fetched: bool = False
  timer: Optional[asyncio.TimerHandle] = None  # Drops the command at the end of its lifetime.
  different_answers: int = 0  # To the read-backs since the AC last fetched the command.
  read_back_timer: Optional[asyncio.TimerHandle] = None  # Queues the next read-back.
  read_back_asked: bool = False  # The AC fetched the read-back and has not answered it yet.

  def __str__(self) -> str:
    return ', '.join(f'{name}={value.name if isinstance(value, enum.Enum) else value}'
                     for name, value in self.expected.items())


@dataclass(order=True)
class Command:
  priority: int
  timestamp: int  # Aligns equal priority commands in FIFO.
  command: Dict = field(compare=False)
  pending: Optional[PendingCommand] = field(default=None, compare=False)  # Only for a write.
  question: Optional[str] = field(default=None, compare=False)  # The property a question is about.


class Device(object):

  _FGL_DEVICES = re.compile(r'AP-W[ACDF]\dE')
  _FGLB_DEVICES = re.compile(r'AP-WB\dE')
  _HUMI_DEVICES = re.compile(r'0001-0401-000[12]')
  _WRITE_PRIORITY = 10
  _READ_BACK_PRIORITY = 20  # Behind the writes, ahead of the routine questions.
  # Seconds from the fetch of a write to the first read-back, and from each answer that still has a
  # different value to the next one. An AC can go on reporting the old value for a while.
  _READBACK_DELAYS = (2.0, 5.0, 10.0)

  def __init__(self, config: Dict[str, str], properties: Properties,
               notifier: Callable[['Device'], None], settings: Settings = Settings()):
    self.name = config['name']
    self.app = config['app']
    self.model = config['model']
    self.sw_version = config['sw_version']
    self.mac_address = config['mac_address']
    self.ip_address = config['ip_address']
    self.temp_type = (TemperatureUnit.CELSIUS
                      if config.get('temp_type') == 'C' else TemperatureUnit.FAHRENHEIT)
    self._config = Config(config['lanip_key'], config['lanip_key_id'])
    self._properties = properties
    self._properties_lock = threading.RLock()
    self._reported = set()  # Properties the AC has reported. The others hold built-in defaults.
    self._queue_listener = notifier
    self._settings = settings
    self._available = False
    self.topics = {}
    self.work_modes = []
    self.fan_modes = []

    self._next_command_id = 0

    self.commands_queue = queue.PriorityQueue()
    self.pending: Dict[str, PendingCommand] = {}  # By the property written to the AC.
    self._commands_seq_no = 0
    self._commands_seq_no_lock = threading.Lock()

    self._updates_seq_no = 0
    self._updates_seq_no_lock = threading.Lock()
    self._logged_stale = False

    self._property_change_listeners = []  # type List[Callable[[str, Any], None]]

  @classmethod
  def create(cls, config: Dict[str, str], notifier: Callable[['Device'], None],
             settings: Settings = Settings()):
    model = config['model']
    if cls._FGL_DEVICES.fullmatch(model):
      return FglDevice(config, notifier, settings)
    if cls._FGLB_DEVICES.fullmatch(model):
      return FglBDevice(config, notifier, settings)
    if cls._HUMI_DEVICES.fullmatch(model):
      return HumidifierDevice(config, notifier, settings)
    return AcDevice(config, notifier, settings)

  @property
  def is_fahrenheit(self) -> bool:
    return self.temp_type == TemperatureUnit.FAHRENHEIT

  @property
  def available(self) -> bool:
    return self._available

  @available.setter
  def available(self, value: bool):
    if value != self._available:
      self._available = value
      self._publish_available()

  def _publish_available(self) -> None:
    self._notify_listeners('available', 'online' if self._available else 'offline', retain=True)

  def add_property_change_listener(self, listener: Callable[[str, Any], None]):
    self._property_change_listeners.append(listener)

  def remove_property_change_listener(self, listener: Callable[[str, Any], None]):
    self._property_change_listeners.remove(listener)

  def _notify_listeners(self, prop_name: str, value,retain: bool = True):
    for listener in self._property_change_listeners:
      listener(self.mac_address, prop_name, value, retain)

  def get_all_properties(self) -> Properties:
    with self._properties_lock:
      return deepcopy(self._properties)

  def get_property(self, name: str):
    """Get a stored property (or None if doesn't exist)."""
    with self._properties_lock:
      return getattr(self._properties, name, None)

  def get_property_type(self, name: str):
    return self._properties.get_type(name)

  def update_property(self, name: str, value, notify_value=None) -> None:
    """Update the stored properties, if changed."""
    if notify_value is None:
      notify_value = value
    with self._properties_lock:
      old_value = getattr(self._properties, name)
      if value != old_value:
        setattr(self._properties, name, value)
        # logging.debug('Updated properties: %s' % self._properties)
        if name == 't_control_value':
          self._update_controlled_properties(value)
      self._notify_listeners(name, notify_value)

  def _update_controlled_properties(self, control: int):
    raise NotImplementedError()

  def handle_report(self, name: str, value) -> None:
    """Stores a value that the AC reported, and checks it against the command that waits for it."""
    with self._properties_lock:
      repeated = value == self.get_property(name)
      self.update_property(name, value)
      self._reported.add(name)
      conclusive = self._handle_controlled_properties(name, value, repeated)
    if name in self.pending and conclusive:
      self._check_answer(self.pending[name])

  def _handle_controlled_properties(self, name: str, value, repeated: bool) -> bool:
    """Handles the other values that a report brings with it. Returns whether the report tells if
    the AC did a command."""
    return True

  def _check_answer(self, pending: PendingCommand) -> None:
    if not pending.fetched:
      return  # A late answer to an earlier question says nothing about this command.
    if all(self.get_property(name) == value for name, value in pending.expected.items()):
      logging.info(f'{self.name}: command confirmed: {pending}')
      self._remove_pending(pending)
      return
    if not pending.read_back_asked:
      return  # An old value that no read-back asked for. The next one is still to come.
    pending.read_back_asked = False
    pending.different_answers += 1
    if pending.different_answers < len(self._READBACK_DELAYS):
      self._schedule_read_back(pending)
    elif pending.attempts == 1:
      pending.attempts = 2
      pending.fetched = False
      self._queue_write(pending)
    else:
      self._drop(pending, 'AC reported a different value')

  def _remove_pending(self, pending: PendingCommand) -> None:
    del self.pending[pending.name]
    for timer in (pending.timer, pending.read_back_timer):
      if timer:
        timer.cancel()

  def _start_read_backs(self, pending: PendingCommand) -> None:
    """Asks for the value once the AC had time to do the command, and again if it is different."""
    pending.different_answers = 0
    pending.read_back_asked = False
    self._schedule_read_back(pending)

  def _schedule_read_back(self, pending: PendingCommand) -> None:
    if pending.read_back_timer:
      pending.read_back_timer.cancel()
    delay = self._READBACK_DELAYS[pending.different_answers]
    logging.debug(f'{self.name}: asking for {pending.name} in {delay} seconds.')
    pending.read_back_timer = asyncio.get_running_loop().call_later(delay, self._read_back, pending)

  def _read_back(self, pending: PendingCommand) -> None:
    pending.read_back_timer = None
    self.queue_read(pending.name, self._READ_BACK_PRIORITY)

  def _drop(self, pending: PendingCommand, reason: str) -> None:
    logging.warning(f'{self.name}: command dropped: {pending}. Reason: {reason}.')
    self._remove_pending(pending)
    if pending.fetched:  # The AC may have done it, or a part of it.
      self.queue_read(pending.name, self._READ_BACK_PRIORITY)

  def drop_all(self, reason: str) -> None:
    """Drops every waiting command, and the waiting questions."""
    for pending in list(self.pending.values()):
      self._drop(pending, reason)
    with self.commands_queue.mutex:
      self.commands_queue.queue.clear()

  def _start_lifetime(self, pending: PendingCommand) -> None:
    if pending.timer:
      pending.timer.cancel()
    pending.timer = asyncio.get_running_loop().call_later(self._settings.command_lifetime,
                                                          self._drop, pending,
                                                          'not confirmed in time')

  def republish(self) -> None:
    """Publishes the availability and every value the AC has reported."""
    self._publish_available()
    with self._properties_lock:
      for name in sorted(self._reported):
        self.update_property(name, self.get_property(name))

  def get_command_seq_no(self) -> int:
    with self._commands_seq_no_lock:
      seq_no = self._commands_seq_no
      self._commands_seq_no += 1
      return seq_no

  def is_update_valid(self, cur_update_no: int) -> bool:
    with self._updates_seq_no_lock:
      # Every once in a while the sequence number is zeroed out, so accept it.
      if self._updates_seq_no > cur_update_no and cur_update_no > 0:
        level = logging.DEBUG if self._logged_stale else logging.ERROR
        self._logged_stale = True
        logging.log(level, '%s: Stale update found %d. Last update used is %d.', self.name,
                    cur_update_no, self._updates_seq_no)
        return False  # Old update
      self._logged_stale = False
      self._updates_seq_no = cur_update_no
      return True

  def queue_command(self, name: str, value) -> None:
    if self._properties.get_read_only(name):
      raise Error('Cannot update read-only property "{}".'.format(name))
    data_type = self._properties.get_type(name)

    # Device mode is set using t_control_value
    if issubclass(data_type, enum.Enum):
      data_value = data_type[value]
    elif data_type is int and type(value) is str and '.' in value:
      # Round rather than fail if the input is a float.
      # This is commonly the case for temperatures converted by HA from Celsius.
      data_value = round(float(value))
    else:
      data_value = data_type(value)

    # If device has set t_control_value it is being controlled by this field.
    if name != 't_control_value' and self.get_property('t_control_value'):
      self._convert_to_control_value(name, data_value)
      return

    if issubclass(data_type, enum.Enum):
      data_value = data_value.value

    typed_value = data_type[value] if issubclass(data_type, enum.Enum) else data_value
    self._add_pending(
        PendingCommand(name, self._build_command(name, data_value),
                       self._expected_values(name, typed_value)))

  def _expected_values(self, name: str, value) -> Dict[str, Any]:
    """The values the AC reports once it did the command."""
    return {name: value}

  def _add_pending(self, pending: PendingCommand) -> None:
    logging.info(f'{self.name}: command received: {pending}')
    waiting = self.pending.get(pending.name)
    if self.available and waiting and waiting.expected == pending.expected:
      # The same command again. If the AC already fetched it, its answers tell whether to resend.
      waiting.attempts = 1
      self._start_lifetime(waiting)
      if waiting.fetched:
        self._start_read_backs(waiting)
      return
    for older in list(self.pending.values()):
      # A command that was queued before the AC first reported t_control_value has its own name.
      if older.name == pending.name or (pending.name == 't_control_value' and
                                        older.name in pending.expected):
        self._remove_pending(older)
    self.pending[pending.name] = pending
    if not self.available:
      self._drop(pending, 'AC unavailable')
      return
    self._start_lifetime(pending)
    self._queue_write(pending)

  def _queue_write(self, pending: PendingCommand) -> None:
    self.commands_queue.put_nowait(
        Command(self._WRITE_PRIORITY, time.time_ns(), pending.command, pending))
    self._queue_listener(self)

  def _build_command(self, name: str, data_value: int):
    base_type = self._properties.get_base_type(name)
    return {
        'properties': [{
            'property': {
                'base_type': base_type,
                'name': name,
                'value': data_value,
                'id': ''.join(random.choices(string.ascii_letters + string.digits, k=8)),
            }
        }]
    }

  def _convert_to_control_value(self, name: str, value) -> int:
    raise NotImplementedError()

  def status_properties(self) -> List[str]:
    """The values the routine questions ask for."""
    return [data_field.name for data_field in fields(self._properties)]

  def queue_read(self, name: str, priority: int = 100) -> None:
    """Queues a question for one value. If it is already waiting, it only moves up if needed."""
    resource = 'property.json?name=' + name
    with self.commands_queue.mutex:
      for entry in self.commands_queue.queue:
        if any(cmd['cmd']['resource'] == resource for cmd in entry.command.get('cmds', [])):
          if priority < entry.priority:
            entry.priority = priority
            heapq.heapify(self.commands_queue.queue)
          return
    command = {
        'cmds': [{
            'cmd': {
                'method': 'GET',
                'resource': resource,
                'uri': '/local_lan/property/datapoint.json',
                'data': '',
                'cmd_id': self._next_command_id,
            }
        }]
    }
    self._next_command_id += 1
    # By default a lower priority than a command.
    self.commands_queue.put_nowait(Command(priority, time.time_ns(), command, question=name))
    self._queue_listener(self)

  def queue_status(self) -> None:
    for name in self.status_properties():
      self.queue_read(name)

  def next_command(self) -> Optional[dict]:
    """Takes the next command to send to the AC, None when nothing waits."""
    while True:
      try:
        entry = self.commands_queue.get_nowait()
      except queue.Empty:
        return None
      pending = entry.pending
      if not pending:
        asked = self.pending.get(entry.question)
        # With the timer running, this is a routine question that came before the read-back.
        if asked and asked.fetched and not asked.read_back_timer:
          asked.read_back_asked = True
        return entry.command
      if self.pending.get(pending.name) is pending:  # Not replaced, confirmed or dropped.
        pending.fetched = True
        self._start_read_backs(pending)
        return entry.command

  def update_key(self, key: dict) -> dict:
    return self._config.update(key)

  def get_app_encryption(self) -> Encryption:
    return self._config.app

  def get_dev_encryption(self) -> Encryption:
    return self._config.dev


class AcDevice(Device):

  # What Home Assistant uses, and t_control_value, which commands are built on.
  STATUS_PROPERTIES = ('t_power', 't_work_mode', 't_temp', 't_fan_speed', 't_fan_power',
                       'f_temp_in', 't_control_value')
  # The properties that a t_control_value report brings with it.
  _CONTROLLED_PROPERTIES = ('t_power', 't_fan_speed', 't_work_mode', 't_temp_heatcold', 't_eco',
                            't_temp', 't_fan_power', 't_fan_leftright', 't_fan_mute', 't_temptype')
  # The bit in t_control_value that tells the AC to change the value, and how to read the value.
  _CONTROL_CHANGES = {
      't_fan_speed': (1 << 0, control_value.get_fan_speed),
      't_power': (1 << 5, control_value.get_power),
      't_work_mode': (1 << 8, control_value.get_work_mode),
      't_temp_heatcold': (1 << 12, control_value.get_heat_cold),
      't_eco': (1 << 14, control_value.get_eco),
      't_temp': (1 << 16, control_value.get_temp),
      't_fan_power': (1 << 24, control_value.get_fan_power),
      't_fan_leftright': (1 << 26, control_value.get_fan_lr),
      't_fan_mute': (1 << 28, control_value.get_fan_mute),
      't_temptype': (1 << 30, control_value.get_temptype),
  }

  def __init__(self, config: Dict[str, str], notifier: Callable[['Device'], None],
               settings: Settings = Settings()):
    super().__init__(config, AcProperties(), notifier, settings)
    self._control_derived = False  # Whether all of t_control_value's properties were stored.
    self.topics = {
        'env_temp': 'f_temp_in',
        'fan_speed': 't_fan_speed',
        'work_mode': 't_work_mode',
        'power': 't_power',
        'swing_mode': 't_fan_power',
        'temp': 't_temp'
    }
    self.work_modes = ['off', 'fan_only', 'heat', 'cool', 'dry', 'auto']
    self.fan_modes = ['auto', 'lower', 'low', 'medium', 'high', 'higher']

  # @override to ask only for what is used.
  def status_properties(self) -> List[str]:
    return list(self.STATUS_PROPERTIES)

  # @override to add special support for t_power.
  def update_property(self, name: str, value) -> None:
    with self._properties_lock:
      # HomeAssistant expects an 'off' work mode when the AC is off.
      notify_value = 'off' if name == 't_work_mode' and self.get_power() == Power.OFF else None
      super().update_property(name, value, notify_value)
      # HomeAssistant doesn't listen to changes in t_power, so notify also on a t_work_mode change.
      # While the AC is on, only a work mode it has reported is worth publishing.
      if name == 't_power' and (value == Power.OFF or 't_work_mode' in self._reported):
        work_mode = 'off' if value == Power.OFF else self.get_work_mode()
        self._notify_listeners('t_work_mode', work_mode)

  # @override because t_control_value brings several values.
  def _handle_controlled_properties(self, name: str, value, repeated: bool) -> bool:
    if name != 't_control_value':
      return True
    if self._control_derived:
      if repeated and name in self.pending:
        # Separate reports may have changed the values since this one was decoded.
        self._update_controlled_properties(value)
      self._reported.update(self._CONTROLLED_PROPERTIES)
    return self._control_derived

  # @override to add special support for t_power.
  def queue_command(self, name: str, value) -> None:
    # HomeAssistant doesn't have a designated turn on button in climate.mqtt.
    # Furthermore, turn_on doesn't send the right command...
    keep_temp = None
    if name == 't_work_mode':
      if value == 'OFF':
        # Pass the command to t_power instead of t_work_mode.
        name = 't_power'
      elif self.available and not self.get_property('t_control_value'):
        AcWorkMode[value]  # Raises on an unknown mode, before anything is queued.
        keep_temp = self._temp_to_keep()
        # Also turn on the AC (if it hasn't already). In t_control_value, set_work_mode() does it.
        super().queue_command('t_power', 'ON')

    # Run base.
    super().queue_command(name, value)

    if keep_temp is not None:
      # Some ACs go to a target of their own when turned on. Sent last, after power and mode.
      super().queue_command('t_temp', keep_temp)

    # Handle turning on FastColdHeat
    if name == 't_temp_heatcold' and value == 'ON':
      super().queue_command('t_fan_speed', 'AUTO')
      super().queue_command('t_fan_mute', 'OFF')
      super().queue_command('t_sleep', 'STOP')
      super().queue_command('t_temp_eight', 'OFF')

  def _temp_to_keep(self) -> Optional[int]:
    """The target temperature to send again when turning the AC on, None for nothing to send."""
    if self.get_power() != Power.OFF or 't_power' not in self._reported:
      return None  # Already on, or not known to be off.
    if 't_temp' not in self._reported or 't_temp' in self.pending:
      return None  # No target from the AC yet, or a newer one is on its way.
    return self.get_property('t_temp')

  # @override because t_control_value brings several values.
  def _expected_values(self, name: str, value) -> Dict[str, Any]:
    if name != 't_control_value':
      return super()._expected_values(name, value)
    return {
        changed: read(value)
        for changed, (flag, read) in self._CONTROL_CHANGES.items()
        if value & flag
    }

  def _control_base(self) -> int:
    """The control value that a new change is added to."""
    pending = self.pending.get('t_control_value')
    if pending:  # Its changes are sent together with the new one.
      return pending.command['properties'][0]['property']['value']
    return control_value.clear_up_change_flags(self.get_property('t_control_value'))

  def get_env_temp(self) -> int:
    return self.get_property('f_temp_in')

  def set_power(self, setting: Power) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_power(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_power', setting)

  def get_power(self) -> Power:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_power(control)
    else:
      return self.get_property('t_power')

  def set_temperature(self, setting: int) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_temp(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_temp', setting)

  def get_temperature(self) -> int:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_temp(control)
    else:
      return self.get_property('t_temp')

  def set_work_mode(self, setting: AcWorkMode) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_power(control, Power.ON)
      control = control_value.set_work_mode(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_work_mode', setting)

  def get_work_mode(self) -> AcWorkMode:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_work_mode(control)
    else:
      return self.get_property('t_work_mode')

  def set_fan_speed(self, setting: FanSpeed) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_fan_speed(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_fan_speed', setting)

  def get_fan_speed(self) -> FanSpeed:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_fan_speed(control)
    else:
      return self.get_property('t_fan_speed')

  def set_fan_vertical(self, setting: AirFlow) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_fan_power(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_fan_power', setting)

  def get_fan_vertical(self) -> AirFlow:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_fan_power(control)
    else:
      return self.get_property('t_fan_power')

  def set_fan_horizontal(self, setting: AirFlow) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_fan_lr(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_fan_leftright', setting)

  def get_fan_horizontal(self) -> AirFlow:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_fan_lr(control)
    else:
      return self.get_property('t_fan_leftright')

  def set_fan_mute(self, setting: Quiet) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_fan_mute(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_fan_mute', setting)

  def get_fan_mute(self) -> Quiet:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_fan_mute(control)
    else:
      return self.get_property('t_fan_mute')

  def set_fast_heat_cold(self, setting: FastColdHeat):
    control = self._control_base()
    if (control):
      control = control_value.set_heat_cold(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_temp_heatcold', setting)

  def get_fast_heat_cold(self) -> FastColdHeat:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_heat_cold(control)
    else:
      return self.get_property('t_temp_heatcold')

  def set_eco(self, setting: Economy) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_eco(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_eco', setting)

  def get_eco(self) -> Economy:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_eco(control)
    else:
      return self.get_property('t_eco')

  def set_temptype(self, setting: TemperatureUnit) -> None:
    control = self._control_base()
    if (control):
      control = control_value.set_temptype(control, setting)
      self.queue_command('t_control_value', control)
    else:
      self.queue_command('t_temptype', setting)

  def get_temptype(self) -> TemperatureUnit:
    control = self.get_property('t_control_value')
    if (control):
      return control_value.get_temptype(control)
    else:
      return self.get_property('t_temptype')

  def set_swing(self, setting: AirFlowState) -> None:
    control = self._control_base()
    if control:
      if setting == AirFlowState.OFF:
        control = control_value.set_fan_power(control, AirFlow.OFF)
        control = control_value.set_fan_lr(control, AirFlow.OFF)
      elif setting == AirFlowState.VERTICAL_ONLY:
        control = control_value.set_fan_power(control, AirFlow.ON)
        control = control_value.set_fan_lr(control, AirFlow.OFF)
      elif setting == AirFlowState.HORIZONTAL_ONLY:
        control = control_value.set_fan_power(control, AirFlow.OFF)
        control = control_value.set_fan_lr(control, AirFlow.ON)
      elif setting == AirFlowState.VERTICAL_AND_HORIZONTAL:
        control = control_value.set_fan_power(control, AirFlow.ON)
        control = control_value.set_fan_lr(control, AirFlow.ON)
      self.queue_command("t_control_value", control)
    else:
      if setting == AirFlowState.OFF:
        self.queue_command("t_fan_speed", AirFlow.OFF)
        self.queue_command("t_fan_leftright", AirFlow.OFF)
      elif setting == AirFlowState.VERTICAL_ONLY:
        self.queue_command("t_fan_speed", AirFlow.ON)
        self.queue_command("t_fan_leftright", AirFlow.OFF)
      elif setting == AirFlowState.HORIZONTAL_ONLY:
        self.queue_command("t_fan_speed", AirFlow.OFF)
        self.queue_command("t_fan_leftright", AirFlow.ON)
      elif setting == AirFlowState.VERTICAL_AND_HORIZONTAL:
        self.queue_command("t_fan_speed", AirFlow.ON)
        self.queue_command("t_fan_leftright", AirFlow.ON)

  def _convert_to_control_value(self, name: str, value) -> int:
    if name == 't_power':
      return self.set_power(value)
    elif name == 't_fan_speed':
      return self.set_fan_speed(value)
    elif name == 't_work_mode':
      return self.set_work_mode(value)
    elif name == 't_temp_heatcold':
      return self.set_fast_heat_cold(value)
    elif name == 't_eco':
      return self.set_eco(value)
    elif name == 't_temp':
      return self.set_temperature(value)
    elif name == 't_fan_power':
      return self.set_fan_vertical(value)
    elif name == 't_fan_leftright':
      return self.set_fan_horizontal(value)
    elif name == 't_fan_mute':
      return self.set_fan_mute(value)
    elif name == 't_temptype':
      return self.set_temptype(value)
    else:
      raise ValueError('Cannot convert to control value property {}'.format(name))

  def _update_controlled_properties(self, control: int):
    self._control_derived = False  # Until the end, as a value the bridge doesn't know raises.
    if not control:
      return  # From an AC that doesn't use it. It says nothing about the others.

    power = control_value.get_power(control)
    self.update_property('t_power', power)

    fan_speed = control_value.get_fan_speed(control)
    self.update_property('t_fan_speed', fan_speed)

    work_mode = control_value.get_work_mode(control)
    self.update_property('t_work_mode', work_mode)

    temp_heatcold = control_value.get_heat_cold(control)
    self.update_property('t_temp_heatcold', temp_heatcold)

    eco = control_value.get_eco(control)
    self.update_property('t_eco', eco)

    temp = control_value.get_temp(control)
    self.update_property('t_temp', temp)

    fan_power = control_value.get_fan_power(control)
    self.update_property('t_fan_power', fan_power)

    fan_horizontal = control_value.get_fan_lr(control)
    self.update_property('t_fan_leftright', fan_horizontal)

    fan_mute = control_value.get_fan_mute(control)
    self.update_property('t_fan_mute', fan_mute)

    temptype = control_value.get_temptype(control)
    self.update_property('t_temptype', temptype)
    self._control_derived = True


class FglDevice(Device):

  def __init__(self, config: Dict[str, str], notifier: Callable[['Device'], None],
               settings: Settings = Settings()):
    super().__init__(config, FglProperties(), notifier, settings)
    self.topics = {
        'fan_speed': 'fan_speed',
        'work_mode': 'operation_mode',
        'swing_mode': 'af_vertical_swing',
        'temp': 'adjust_temperature'
    }
    self.work_modes = ['off', 'fan_only', 'heat', 'cool', 'dry', 'auto']
    self.fan_modes = ['auto', 'quiet', 'low', 'medium', 'high']


class FglBDevice(Device):

  def __init__(self, config: Dict[str, str], notifier: Callable[['Device'], None],
               settings: Settings = Settings()):
    super().__init__(config, FglBProperties(), notifier, settings)
    self.topics = {
        'fan_speed': 'fan_speed',
        'work_mode': 'operation_mode',
        'temp': 'adjust_temperature'
    }
    self.work_modes = ['off', 'fan_only', 'heat', 'cool', 'dry', 'auto']
    self.fan_modes = ['auto', 'quiet', 'low', 'medium', 'high']


class HumidifierDevice(Device):

  def __init__(self, config: Dict[str, str], notifier: Callable[['Device'], None],
               settings: Settings = Settings()):
    super().__init__(config, HumidifierProperties(), notifier, settings)
    self.topics = {'env_temp': 'temp', 'power': 'switch'}
