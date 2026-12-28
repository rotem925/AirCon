from conftest import status_topic, wait_for

# Generous, because the bridge can block its event loop for a second at a time.
_TIMEOUT = 15


async def test_values_are_retained(bridge_one_ac, ac, broker, broker_last):
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'24', _TIMEOUT)
  value_publishes = [(t, r) for t, _, r in broker.published
                     if t.startswith(f'hisense_ac/{ac.mac}/') and t.endswith('/status')]
  assert value_publishes and all(r for _, r in value_publishes)
  assert broker.retained[status_topic(ac, 't_temp')] == b'24'


async def test_new_subscriber_gets_every_last_value(bridge_one_ac, ac, broker, broker_last):
  """A restarted Home Assistant is handed the retained payloads, and nothing else."""
  expected = [status_topic(ac, name)
              for name in ('f_temp_in', 't_fan_speed', 't_power', 't_temp', 't_work_mode')]
  await wait_for(lambda: all(broker_last(topic) for topic in expected), _TIMEOUT)
  # A new value replaces the retained one.
  await ac.report('t_temp', 22)
  await wait_for(lambda: broker_last(status_topic(ac, 't_temp')) == b'22')
  last = {t: payload for t, payload, _ in broker.published if t.endswith('/status')}
  assert {t: broker.retained.get(t) for t in last} == last
