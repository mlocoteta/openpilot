"""Saved angle-mode settings (Min Steer Speed, Steering Angle Rate Limit) for opendbc's Honda angle mode (opendbc/car/honda/modified_eps.py), refreshed
once a second."""
import dataclasses
import math
import os
import time

from opendbc.car.honda.honda_meps_angle_mode import FAST_ENGAGE_FLAG
from opendbc.car.honda.meps.boost import (BOOST_B_ARM_FLAG, BOOST_B_MAX_ANGLE_FLAG, BOOST_FLAG, BOOST_MAX_ANGLE_FLAG,
                                           BOOST_MAX_SPEED_FLAG, parse_armed, parse_b_max_angle, parse_lever, parse_max_angle,
                                           parse_max_speed)
from opendbc.car.honda.meps.cmd_lowpass import LOWPASS_FLAG, LOWPASS_HZ_FLAG, parse_hz, parse_on
from opendbc.car.honda.meps.dwell_limit import (DWELL_LIMIT_FLAG, STALL_AWARE_FLAG, STALL_RATE_DEG_S, STALL_RATE_FLAG, STALL_RATE_MAX,
                                                 STALL_RATE_MIN)
from opendbc.car.honda.meps.stall_guard import FIRE_S, FIRE_S_FLAG, FIRE_S_MAX, FIRE_S_MIN, GUARD_FLAG, parse_seconds
from opendbc.car.honda.meps.torque_mult import (MIN_SPEED_FLAG, MULT_FLAG, MULT_LAT_SCALE_FLAG, parse_code, parse_lat_scale,
                                                 parse_min_speed)
from opendbc.car.honda.meps.telemetry import CYCLE_ORDER, TELE_CYCLE_FLAG, TELE_MODE_FLAG, TELE_NEXT_FILE, pick_drive_mode
from opendbc.car.honda.meps.v15 import ARM_DROP_FLAG, STUCK_FLAG, ZERO_SPEED_FLAG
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


def flag_on(path: str) -> bool:
  """An on-by-default switch file: on unless it holds "0" (absent, unreadable or anything else = on). Used for the T2F
  Accord's dwell stall-aware rule (/data/HondaEpsDwellStallAware) and stall guard (/data/HondaEpsStallGuard):
  ssh `echo 0 > <file>` turns it off within a second, `rm` it to turn it back on."""
  return dwell_limit_on(path)


def flag_set(path: str) -> bool:
  """An off-by-default switch file: on only while it holds "1" (/data/HondaEpsZeroSpeed)."""
  present, text = _read_text(path)
  return present and (text or "").strip() == "1"


def flag_number(path: str, default: float, lo: float, hi: float) -> float:
  """A tune file (/data/HondaEpsDwellStallRate, /data/HondaEpsStallGuardFireS): a number clamped to [lo, hi]; absent or
  invalid = default."""
  present, text = _read_text(path)
  return parse_seconds(text if present else None, default, lo, hi)


def _read_text(path: str) -> tuple[bool, str | None]:
  """(present, text): (False, None) when the file is absent, (True, None) when it exists but cannot be read as text."""
  try:
    with open(path) as f:
      return True, f.read()
  except FileNotFoundError:
    return False, None
  except (OSError, UnicodeDecodeError):
    return True, None


def torque_mult_code(path: str = MULT_FLAG) -> int | None:
  """The T2F Accord's EPS torque multiplier code (opendbc meps/torque_mult.py): None while the flag file is absent (0xE4
  byte 3 stays 0x00, today's frame); "0".."7" = that code; present but unreadable or anything else = 0 (1x).
  ssh `echo 3 > /data/HondaEpsTorqueMult` (2x) takes effect within a second; `echo 0 >` = 1x; `rm` = back to 0x00."""
  present, text = _read_text(path)
  if not present:
    return None
  return parse_code(text if text is not None else "")


def mult_lat_scale(path: str = MULT_LAT_SCALE_FLAG) -> float | None:
  """Effort trim while the code is above 1x: absent = 1.0, a number > 0 = clamped to [0.1, 1], unreadable / not a number /
  <= 0 = None (holds the code at 1x)."""
  present, text = _read_text(path)
  if present and text is None:
    return None
  return parse_lat_scale(text)


def mult_min_speed(path: str = MIN_SPEED_FLAG) -> float:
  """The torque multiplier's speed gate (m/s): codes above 1x go out only above it. Absent / unreadable / invalid = the
  default (6 m/s); a number >= 0 is clamped to [0, 30]; 0 = no gate. ssh `echo 7 > /data/HondaEpsMultMinSpeed` takes effect
  within a second."""
  present, text = _read_text(path)
  return parse_min_speed(text if present else None)


def cmd_lowpass_on(path: str = LOWPASS_FLAG) -> bool:
  """The T2F Accord's steering command low-pass (opendbc meps/cmd_lowpass.py): on unless the file holds "0".
  ssh `echo 0 > /data/HondaEpsCmdLowpass` turns it off within a second; `rm` it (or `echo 1 >`) turns it back on."""
  present, text = _read_text(path)
  return parse_on(text if present else None)


def cmd_lowpass_hz(path: str = LOWPASS_HZ_FLAG) -> float:
  """Its cutoff (Hz): absent / invalid = the default (4 Hz), a number is clamped to [1, 10]."""
  present, text = _read_text(path)
  return parse_hz(text if present else None)


def boost_lever(path: str = BOOST_FLAG) -> int:
  """The T2F Accord's EPS V13 boost lever (opendbc meps/boost.py): absent / "0" / anything else = 0 (off, the default);
  "1" Lever A (hold). "2" / "3" (Lever B) run as Lever A: Lever B is not cleared (V13-BOOST fork interface spec 2026-12-13;
  panda blocks 0xC2 / 0xC3). ssh `echo 1 > /data/HondaEpsBoost` takes effect within a second; `echo 0 >` or `rm` turns it
  off (the fork then sends 0xC0 for 3 frames, then 0x00)."""
  present, text = _read_text(path)
  return parse_lever(text if present else None)


def boost_max_speed(path: str = BOOST_MAX_SPEED_FLAG) -> float:
  """The boost's speed limit (m/s): absent / invalid = 8, a number > 0 is clamped to 12."""
  present, text = _read_text(path)
  return parse_max_speed(text if present else None)


def boost_max_angle(path: str = BOOST_MAX_ANGLE_FLAG) -> float:
  """The boost's angle window (deg, wheel and planned target): absent / invalid = 175, a number > 0 is clamped to 180."""
  present, text = _read_text(path)
  return parse_max_angle(text if present else None)


def boost_b_armed(path: str = BOOST_B_ARM_FLAG) -> bool:
  """Lever B's arm file: armed only while it holds "1". Has no effect while Lever B is not cleared (meps/boost.py
  LEVER_B_CLEARED False, panda HONDA_BOOST_LEVER_B_ALLOWED 0)."""
  present, text = _read_text(path)
  return parse_armed(text if present else None)


def boost_b_max_angle(path: str = BOOST_B_MAX_ANGLE_FLAG) -> float:
  """Lever B's angle limit (deg): absent / invalid = 30, a number > 0 is clamped to 45."""
  present, text = _read_text(path)
  return parse_b_max_angle(text if present else None)


def read_settings(params, dwell_flag: str = DWELL_LIMIT_FLAG, mult_flag: str = MULT_FLAG,
                  scale_flag: str = MULT_LAT_SCALE_FLAG, lowpass_flag: str = LOWPASS_FLAG,
                  lowpass_hz_flag: str = LOWPASS_HZ_FLAG, min_speed_flag: str = MIN_SPEED_FLAG,
                  stall_aware_flag: str = STALL_AWARE_FLAG, guard_flag: str = GUARD_FLAG,
                  stall_rate_flag: str = STALL_RATE_FLAG, fire_s_flag: str = FIRE_S_FLAG,
                  fast_engage_flag: str = FAST_ENGAGE_FLAG, boost_flag: str = BOOST_FLAG,
                  boost_speed_flag: str = BOOST_MAX_SPEED_FLAG, boost_angle_flag: str = BOOST_MAX_ANGLE_FLAG,
                  boost_arm_flag: str = BOOST_B_ARM_FLAG, boost_b_angle_flag: str = BOOST_B_MAX_ANGLE_FLAG,
                  stuck_flag: str = STUCK_FLAG, arm_drop_flag: str = ARM_DROP_FLAG,
                  zero_speed_flag: str = ZERO_SPEED_FLAG) -> ModifiedEpsSettings:
  d = DEFAULT_SETTINGS
  return ModifiedEpsSettings(
    min_steer_speed_mph=int(_number(params, "HondaMinSteerSpeed", d.min_steer_speed_mph, 0, 45)),
    angle_rate_limit_deg_s=min(_number(params, "HondaEpsAngleRateLimit", d.angle_rate_limit_deg_s, 0.0, ANGLE_RATE_LIMIT_MAX_DEG_S),
                               ANGLE_RATE_LIMIT_MAX_DEG_S),
    dwell_limit=dwell_limit_on(dwell_flag),
    dwell_stall_aware=flag_on(stall_aware_flag),
    dwell_stall_rate=flag_number(stall_rate_flag, STALL_RATE_DEG_S, STALL_RATE_MIN, STALL_RATE_MAX),
    stall_guard=flag_on(guard_flag),
    stall_guard_fire_s=flag_number(fire_s_flag, FIRE_S, FIRE_S_MIN, FIRE_S_MAX),
    fast_engage=flag_on(fast_engage_flag),
    torque_mult_code=torque_mult_code(mult_flag),
    mult_lat_scale=mult_lat_scale(scale_flag),
    mult_min_speed=mult_min_speed(min_speed_flag),
    cmd_lowpass=cmd_lowpass_on(lowpass_flag),
    cmd_lowpass_hz=cmd_lowpass_hz(lowpass_hz_flag),
    boost_lever=boost_lever(boost_flag),
    boost_max_speed=boost_max_speed(boost_speed_flag),
    boost_max_angle=boost_max_angle(boost_angle_flag),
    boost_b_armed=boost_b_armed(boost_arm_flag),
    boost_b_max_angle=boost_b_max_angle(boost_b_angle_flag),
    stuck_backoff=flag_on(stuck_flag),
    arm_drop=flag_on(arm_drop_flag),
    zero_speed=flag_set(zero_speed_flag),
  )


def drive_tele_mode(mode_flag: str = TELE_MODE_FLAG, cycle_flag: str = TELE_CYCLE_FLAG,
                    next_file: str = TELE_NEXT_FILE) -> tuple[int, str, int | None]:
  """The EPS V12 telemetry mode for this drive (opendbc meps/telemetry.py), called once per card start (= onroad start):
  (mode, source, the mode the next drive will use or None).
    /data/HondaEpsTeleMode "0".."11": that mode every drive (wins; the cycle counter is left alone); 8 reset cause and
      9 boost view need EPS V13 and are pin-only (not in the cycle)
    /data/HondaEpsTeleCycle present: the next mode of CYCLE_ORDER (1, 0, 6, 7, 3, 5, 2, 4); the position is kept in
      /data/HondaEpsTeleMode.next and advanced here (written atomically), so each onroad start moves one mode on
    neither: mode 0, the V11-layout frame
  ssh `touch /data/HondaEpsTeleCycle` turns the cycle on from the next onroad start; `echo 0 > /data/HondaEpsTeleMode.next`
  restarts it at mode 1."""
  mode_present, mode_text = _read_text(mode_flag)
  cycle_present = os.path.exists(cycle_flag)
  _, next_text = _read_text(next_file)
  mode, source, write_back = pick_drive_mode(mode_text if mode_present else None, cycle_present, next_text)
  nxt = None
  if write_back is not None:
    try:
      tmp = f"{next_file}.tmp"
      with open(tmp, "w") as f:
        f.write(f"{write_back}\n")
      os.replace(tmp, next_file)
      nxt = CYCLE_ORDER[write_back]
    except OSError:
      nxt = None   # could not advance: the next drive repeats this mode
  return mode, source, nxt


class ModifiedEpsPreferences:
  def __init__(self, params, clock=time.monotonic_ns, tele=None):
    self.params = params
    self.clock = clock
    # the telemetry mode is fixed for the whole drive: picked once here (card starts once per onroad start)
    mode, source, nxt = tele if tele is not None else drive_tele_mode()
    self.tele = dict(tele_mode=mode, tele_source=source, tele_next=nxt)
    self.value = self._read()
    self.read_ns = clock()

  def _read(self) -> ModifiedEpsSettings:
    return dataclasses.replace(read_settings(self.params), **self.tele)

  def current(self) -> ModifiedEpsSettings:
    now = self.clock()
    if now - self.read_ns >= REFRESH_NS:
      self.value = self._read()
      self.read_ns = now
    return self.value
