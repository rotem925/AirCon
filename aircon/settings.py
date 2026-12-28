import argparse
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Settings:
  status_interval: float = 600.0  # seconds between routine value questions
  command_lifetime: float = 30.0  # seconds before an unconfirmed command is dropped
  offline_after_failures: int = 3  # keep-alive failures in a row before "unavailable"
  retry_cap: float = 300.0  # longest gap between attempts on an unavailable AC

  @classmethod
  def from_args(cls, parsed_args: argparse.Namespace) -> 'Settings':
    """Takes the default for every setting that is missing or None."""
    given = {field.name: getattr(parsed_args, field.name, None) for field in fields(cls)}
    return cls(**{name: value for name, value in given.items() if value is not None})
