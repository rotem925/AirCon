from argparse import Namespace
import json
import os
from pathlib import Path
import subprocess
import sys

from aircon.__main__ import ParseArguments
from aircon.settings import Settings

RUN_SH = Path(__file__).resolve().parent.parent / 'run.sh'


def run_sh(tmp_path, **new_keys):
  """Runs the real run.sh with a fake `python`. Returns what it was asked to run."""
  options = tmp_path / 'options.json'
  options.write_text(
      json.dumps({
          'port': 8888,
          'log_level': 'info',
          'mqtt_host': 'broker.invalid',
          **new_keys
      }))
  cfg = tmp_path / 'config'
  cfg.mkdir()
  (cfg / 'config_a.json').write_text('{}')  # So run.sh skips the discovery.
  fake_python = tmp_path / 'python'
  fake_python.write_text('#!/bin/sh\necho "$@"\n')
  fake_python.chmod(0o755)
  env = dict(os.environ,
             PATH=f'{tmp_path}:{os.environ["PATH"]}',
             OPTIONS_FILE=str(options),
             CONFIG_DIR=str(cfg))
  result = subprocess.run(['bash', str(RUN_SH)],
                          cwd=tmp_path,
                          env=env,
                          capture_output=True,
                          text=True,
                          check=True)
  return result.stdout, cfg


def test_defaults():
  assert Settings() == Settings(600.0, 30.0, 3, 300.0)


def test_from_args_overrides_only_given():
  assert Settings.from_args(Namespace(status_interval=120.0)) == Settings(120.0, 30.0, 3, 300.0)


def test_command_line_flags(monkeypatch):
  run = ['aircon', 'run', '--port', '8888', '--config', 'config_a.json']
  monkeypatch.setattr(sys, 'argv', run)
  assert Settings.from_args(ParseArguments()) == Settings()
  monkeypatch.setattr(
      sys, 'argv', run + [
          '--status_interval', '120', '--command_lifetime', '20', '--offline_after_failures', '5',
          '--retry_cap', '60'
      ])
  assert Settings.from_args(ParseArguments()) == Settings(120.0, 20.0, 5, 60.0)


def test_run_sh_passes_only_present_keys(tmp_path):
  out, _ = run_sh(tmp_path, command_lifetime=20)
  assert '--command_lifetime 20' in out and '--status_interval' not in out and '--retry_cap' not in out
  assert '--offline_after_failures' not in out


def test_run_sh_without_new_keys_is_unchanged(tmp_path):
  out, cfg = run_sh(tmp_path)
  assert out.strip().endswith(f'--config {cfg}/config_a.json --type ac')
