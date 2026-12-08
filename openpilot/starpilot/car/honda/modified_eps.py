"""Saved angle-mode settings (Min Steer Speed, Steering Angle Rate Limit) for opendbc's Honda angle mode (opendbc/car/honda/modified_eps.py), refreshed
once a second."""
import math
import time

from opendbc.car.honda.meps.dwell_limit import DWELL_LIMIT_FLAG
from opendbc.car.honda.modified_eps import ANGLE_RATE_LIMIT_MAX_DEG_S, DEFAULT_SETTINGS, ModifiedEpsSettings

REFRESH_NS = 1_000_000_000


def _number(params, key, fallback, lo, hi):
  try:
    value = float(params.get(key, return_default=True))
  except (TypeError, ValueError, OverflowError, RuntimeError):
    return fallback
  return min(max(value, lo), hi) if math.isfinite(value) else fallback


def dwell_limit_on(path: str = DWELL_LIMIT_FLAG) -> bool:
  """The T2F Accord's EPS dwell limit (opendbc meps/dwell_limit.py): on unless the flag file holds "0". A file, not a Params
  key, so the experiment needed no rebuild of the prebuilt libparams; ssh `echo 0 > /data/HondaEpsDwellLimit` turns it off
  within a second, `rm` it to turn it back on."""
  try:
    with open(path) as f:
      return f.read().strip() != "0"
  except OSError:
    return True


def read_settings(params, dwell_flag: str = DWELL_LIMIT_FLAG) -> ModifiedEpsSettings:
  d = DEFAULT_SETTINGS
  return ModifiedEpsSettings(
    min_steer_speed_mph=int(_number(params, "HondaMinSteerSpeed", d.min_steer_speed_mph, 0, 45)),
    angle_rate_limit_deg_s=min(_number(params, "HondaEpsAngleRateLimit", d.angle_rate_limit_deg_s, 0.0, ANGLE_RATE_LIMIT_MAX_DEG_S),
                               ANGLE_RATE_LIMIT_MAX_DEG_S),
    dwell_limit=dwell_limit_on(dwell_flag),
  )


class ModifiedEpsPreferences:
  def __init__(self, params, clock=time.monotonic_ns):
    self.params = params
    self.clock = clock
    self.value = read_settings(params)
    self.read_ns = clock()

  def current(self) -> ModifiedEpsSettings:
    now = self.clock()
    if now - self.read_ns >= REFRESH_NS:
      self.value = read_settings(self.params)
      self.read_ns = now
    return self.value
