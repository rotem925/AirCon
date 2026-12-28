import json
import logging

import pytest

from aircon.discovery import perform_discovery

_EMAIL = 'someone@made-up.example'
_PASSWORD = 'made-up-password'
_TOKEN = 'made-up-token'
_LANIP_KEY = 'made-up-lanip-key'


class _Response:
  status = 200

  def __init__(self, data):
    self._data = data

  async def __aenter__(self):
    return self

  async def __aexit__(self, *args):
    pass

  async def text(self) -> str:
    return json.dumps(self._data)


class _Server:
  """Stands in for the aiohttp session, and answers like the vendor's servers."""

  def request(self, method, url, **kwargs):
    assert url.endswith('/users/sign_in.json')
    return _Response({'access_token': _TOKEN})

  def get(self, url, **kwargs):
    if url.endswith('/devices.json'):
      # A key in the list itself, as the list goes to the log whole if the server sends one.
      device = {'product_name': 'Made-up AC', 'dsn': 'TESTDSN', 'mac': '0a1b2c3d4e5f',
                'lan_ip': '127.0.0.2', 'lanip_key': _LANIP_KEY}
      return _Response([{'device': device}])
    if url.endswith('/lan.json'):
      return _Response({'lanip': {'lanip_key': _LANIP_KEY, 'lanip_key_id': 1234}})
    assert url.endswith('/properties.json')
    return _Response([])


# discovery.py builds its SSL context in a deprecated way.
@pytest.mark.filterwarnings('ignore:ssl.:DeprecationWarning')
async def test_discovery_logs_no_secret(caplog):
  caplog.set_level(logging.DEBUG)
  result = await perform_discovery(_Server(), 'tornado-us', _EMAIL, _PASSWORD,
                                   properties_filter=True)
  assert result[0]['lanip_key'] == _LANIP_KEY
  for path in ('/users/sign_in.json', '/apiv1/devices.json', '/lan.json', '/properties.json'):
    assert path in caplog.text
  assert 'Made-up AC' in caplog.text
  for secret in (_EMAIL, _PASSWORD, _TOKEN, _LANIP_KEY):
    assert secret not in caplog.text
