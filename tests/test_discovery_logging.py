import argparse
import json
import logging

import pytest

import aircon.__main__ as bridge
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


async def test_discovery_prints_no_key(tmp_path, capsys, monkeypatch):
  found = {'product_name': 'Made-up AC', 'oem_model': 'AEH-W4A1', 'sw_version': 'test 1.0',
           'dsn': 'TESTDSN', 'temp_type': 'C', 'mac': '0a1b2c3d4e5f', 'lan_ip': '127.0.0.2',
           'lanip_key': _LANIP_KEY, 'lanip_key_id': 987654}

  async def discover(*args):
    return [found]

  monkeypatch.setattr(bridge, 'perform_discovery', discover)
  await bridge.discovery(argparse.Namespace(app='tornado-us', user=_EMAIL, passwd=_PASSWORD,
                                            device=None, properties=False,
                                            prefix=f'{tmp_path}/config_'))
  printed = capsys.readouterr().out
  assert 'Made-up AC' in printed and '127.0.0.2' in printed
  assert 'lanip_key' not in printed and _LANIP_KEY not in printed and '987654' not in printed
  config = json.loads((tmp_path / 'config_madeupac.json').read_text())
  assert config['lanip_key'] == _LANIP_KEY and config['lanip_key_id'] == 987654
