"""EPS torque multiplier (meps/torque_mult.py): the decision / trim / speed-gate logic, unit level. On the car path the
V13-BOOST fork interface (2026-12-13) never sends the raw multiplier 0xA0-0xA7 (it bypasses every boost interlock; panda
blocks it): the multiplier file is ignored, byte 3 stays 0x00 and the effort is not trimmed. Absent flag file = byte 3 0x00
(today's frame, byte-identical). The requested code goes out only on DRIVE frames of an engaged, fault-free, latched car;
every other frame carries 0x00 (1x: EPS V12's release; it is also the only byte 3 the SSV3 board latches on). The effort
trim only while the code is above 1x. The V12 telemetry burst and the SSV3 latch wait are off in this harness (MultCar
tele=False, latch pre-confirmed); test_eps_v12_telemetry.py covers them.

Runs the whole Accord angle-mode path (CarInterface, CarController, packer) with the EPS side of the bus scripted, and checks
every frame against panda's own safety code (libsafety, profile 9)."""
import logging
import math
import random
from types import SimpleNamespace

import pytest

from opendbc.car import structs
from opendbc.car.carlog import carlog
from opendbc.car.honda.meps import torque_mult as M
from opendbc.car.honda.meps import ssv3_latch as M_LATCH
from opendbc.car.honda.meps.torque_mult import CODE_FACTOR, TorqueMult, parse_code, parse_lat_scale, scale_effort
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_clarity_mode_switch import honda_checksum_ok
from opendbc.car.honda.tests.test_rdx_angle_mode import SAFETY, Car, rdx
from opendbc.safety.tests.libsafety import libsafety_py


class MultCar(Car):
  """The Accord harness with the operator files and carState faults scriptable and the 0xE4 frame returned raw."""
  def __init__(self, ci, code=None, scale=1.0, min_speed=0.0, tele=False, ssv3_ready=True, **kw):
    super().__init__(ci, **kw)
    self.fault_temp = self.fault_perm = False
    self.set(code, scale, min_speed=min_speed)
    if not tele:
      self.ci.CC.tele = None
    if ssv3_ready and self.ci.CS.ssv3_latch is not None:
      # no board on this bus (no SS_STATUS): the latch counts as confirmed once its 0x00 hold has passed; start past it
      self.ci.CS.ssv3_latch.zero_drive_s = M_LATCH.HOLD_S
      self.ci.CS.ssv3_latch.ready = True

  def set(self, code, scale, dwell=True, min_speed=0.0):
    # min_speed 0 = no speed gate (the tests below the speed gate section check the code logic on its own)
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed))

  def step(self, lat, desired):
    self.k += 1
    self.t += 10_000_000
    SAFETY.set_timer((self.t // 1000) & 0xFFFFFFFF)
    frames = self.frames()
    for addr, dat, bus in frames:
      SAFETY.safety_rx_hook(libsafety_py.make_CANPacket(addr, bus, dat))
    cs = self.ci.update([(self.t, frames)])
    self.ci.CS.out = structs.CarState(vEgo=self.v, steeringAngleDeg=cs.steeringAngleDeg,
                                      steeringRateDeg=float(getattr(self, "rate", 0.0)),
                                      steerFaultTemporary=self.fault_temp, steerFaultPermanent=self.fault_perm,
                                      steeringPressed=bool(getattr(self, "pressed", False)),
                                      steeringTorque=float(getattr(self, "tq", 0.0))).as_reader()
    cc = structs.CarControl(latActive=lat)
    cc.actuators.steeringAngleDeg = float(desired)
    _, sends = self.ci.apply(cc.as_reader(), self.t)
    e4 = [(bytes(d), b) for a, d, b in sends if a == 0xE4]
    assert len(e4) == 1
    dat, bus = e4[0]
    ok = SAFETY.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, bus, dat))
    return dat, ok

  @property
  def mult(self):
    return self.ci.CC.torque_mult


def drive(dat):
  return dat[2] == 0x4C


def target_deg(dat):
  return int.from_bytes(dat[0:2], "big", signed=True) / -10.


def seeded_checksum(dat):
  """The EPS firmware's form (V11 brief): -(0x1A + nibble sum of bytes 0-4 without the checksum nibble) & 0xF."""
  s = sum((x >> 4) + (x & 0xF) for x in dat[:4]) + (dat[4] >> 4)
  return (-(0x1A + s)) & 0xF


# --- defaults ---

def test_defaults():
  assert M.MULT_FLAG == "/data/HondaEpsTorqueMult" and M.MULT_LAT_SCALE_FLAG == "/data/HondaEpsMultLatScale"
  assert ModifiedEpsSettings().torque_mult_code is None and ModifiedEpsSettings().mult_lat_scale == 1.0
  assert CODE_FACTOR == {0: 1.0, 1: 0.25, 2: 0.5, 3: 2.0, 4: 3.0, 5: 4.0, 6: 5.0, 7: 6.0}


@pytest.mark.parametrize("scale", [1.0, 0.3, None])
def test_flag_absent_frames_are_byte_identical_to_no_mult(scale):
  """No flag file: byte 3 stays 0x00 and every 0xE4 equals the build without the multiplier (controller None)."""
  def run(has_mult):
    car = MultCar(accord(), code=None, scale=scale, v=8.0, wheel=0.0)
    if not has_mult:
      car.ci.CC.torque_mult = None
    out = []
    for i in range(300):
      dat, ok = car.step(30 <= i < 250, 25.0 if i < 150 else -10.0)
      assert ok
      car.wheel = target_deg(dat) if drive(dat) else car.wheel
      out.append(dat)
    if has_mult:
      assert car.mult.code == 0 and car.mult.reason == M.FLAG_ABSENT and car.mult.active_s == 0.0
    return out
  frames = run(True)
  assert frames == run(False) and all(f[3] == 0 for f in frames)


def test_only_the_declared_t2f_accord_has_it():
  assert accord().CC.torque_mult is not None
  assert accord(angle=False).CC.torque_mult is None and rdx().CC.torque_mult is None


# --- V13-BOOST interface: the raw multiplier is never sent ---

@pytest.mark.parametrize("code", range(8))
def test_multiplier_file_is_ignored_on_the_car(code):
  """Any multiplier file: no 0xA0-0xA7 byte ever, no effort trim (2 deg wheel, 8 deg plan: the full 6 deg), one carlog line."""
  lines = []

  class Grab(logging.Handler):
    def emit(self, record):
      lines.append(record.getMessage())
  h = Grab()
  carlog.addHandler(h)
  try:
    car = MultCar(accord(), code=code, scale=0.5, v=8.0, wheel=2.0)
    frames = []
    for i in range(300):
      car.wheel = 2.0
      dat, ok = car.step(i >= 20, 8.0)
      assert ok, dat.hex()
      frames.append(dat)
  finally:
    carlog.removeHandler(h)
  assert all(f[3] == 0x00 for f in frames) and all(honda_checksum_ok(f) for f in frames)
  assert car.mult.code == 0 and car.mult.scale == 1.0 and car.mult.reason == M.FLAG_ABSENT
  assert target_deg(frames[-1]) - 2.0 == pytest.approx(6.0, abs=0.15)
  assert sum(x.startswith(f"EPS torque mult file ignored (code {code})") for x in lines) == 1


# --- the code byte (unit level) ---

def test_invalid_file_content_is_1x_not_absent():
  assert parse_code(None) is None
  for text, code in (("0", 0), ("3", 3), ("7\n", 7), ("8", 0), ("", 0), ("x", 0), ("-1", 0), ("33", 0)):
    assert parse_code(text) == code, text


def test_decision_matrix():
  u = TorqueMult()
  base = dict(requested=7, lat_scale=0.5, lat_active=True, steer_fault=False, ref_latched=True)
  assert u.decide(**base) == 0.5 and u.commit(True) == 7 and u.byte3 == 0xA7 and u.scale == 0.5 and u.reason == ""
  for k, v, reason in (("requested", None, M.FLAG_ABSENT), ("requested", 0, M.REQUESTED_1X),
                       ("lat_scale", None, M.SCALE_INVALID), ("lat_active", False, M.NOT_STEERING),
                       ("steer_fault", True, M.STEER_FAULT), ("ref_latched", False, M.REF_UNLATCHED),
                       ("ref_latched", None, M.REF_UNLATCHED)):
    assert u.decide(**{**base, k: v}) == 1.0
    assert u.commit(True) == 0 and u.reason == reason and u.scale == 1.0
    assert u.byte3 == 0x00                                                      # 1x is always the V12 release byte
  assert u.decide(**base, ssv3_ready=False) == 1.0
  assert u.commit(True) == 0 and u.reason == M.SSV3_UNLATCHED and u.byte3 == 0x00
  u.decide(**base)
  assert u.commit(False) == 0 and u.reason == M.NOT_STEERING and u.byte3 == 0x00   # the sender did not send DRIVE


# --- the effort trim ---

def test_trim_only_above_1x():
  u = TorqueMult()
  for code in range(8):
    s = u.decide(code, 0.4, True, False, True)
    assert s == (0.4 if CODE_FACTOR[code] > 1.0 else 1.0), code


def test_scale_clamp_and_parse():
  assert parse_lat_scale(None) == 1.0
  for text, expected in (("0.5", 0.5), ("3", 1.0), ("1.0", 1.0), ("0.05", M.LAT_SCALE_MIN), ("0", None), ("-1", None),
                         ("nan", None), ("inf", None), ("-inf", None), ("x", None), ("", None)):
    assert parse_lat_scale(text) == expected, text
  u = TorqueMult()
  for s in (7.0, 1.5):
    assert u.decide(7, s, True, False, True) == 1.0     # never raises authority
  assert u.decide(7, 0.01, True, False, True) == M.LAT_SCALE_MIN


def test_scale_never_raises_and_keeps_the_sign():
  rng = random.Random(11)
  for _ in range(5000):
    wheel = rng.uniform(-200, 200)
    target = wheel + rng.uniform(-60, 60)
    s = rng.choice((rng.uniform(-1, 3), rng.uniform(0, 1)))
    e_in, e_out = target - wheel, scale_effort(target, wheel, s) - wheel
    assert abs(e_out) <= abs(e_in) + 1e-9
    assert e_out == 0.0 or math.copysign(1, e_out) == math.copysign(1, e_in)
    assert abs(e_out) >= M.LAT_SCALE_MIN * abs(e_in) - 1e-9


def held_efforts(car, plan, frames, wheel):
  out = []
  for _ in range(frames):
    car.wheel = wheel
    dat, ok = car.step(True, plan)
    assert ok
    out.append(target_deg(dat) - wheel if drive(dat) else 0.0)
  return out

def test_speed_gate_defaults_and_parse():
  assert M.MIN_SPEED_FLAG == "/data/HondaEpsMultMinSpeed" and M.DEFAULT_MIN_SPEED == 6.0
  assert ModifiedEpsSettings().mult_min_speed == M.DEFAULT_MIN_SPEED
  assert M.parse_min_speed(None) == M.DEFAULT_MIN_SPEED
  for text, v in (("7", 7.0), ("5.5\n", 5.5), ("0", 0.0), ("99", M.MIN_SPEED_MAX), ("-1", M.DEFAULT_MIN_SPEED),
                  ("nan", M.DEFAULT_MIN_SPEED), ("inf", M.DEFAULT_MIN_SPEED), ("x", M.DEFAULT_MIN_SPEED), ("", M.DEFAULT_MIN_SPEED)):
    assert M.parse_min_speed(text) == v, text


def test_speed_gate_hysteresis_hold_and_ramp():
  g = M.SpeedGate()
  assert g.update(10.0, 6.0) == pytest.approx(0.0) and not g.open   # the hold has to pass first, even when fast at start
  for _ in range(48):
    g.update(10.0, 6.0)
  assert not g.open
  g.update(10.0, 6.0)
  assert g.open                                                        # 50 frames = 0.5 s at >= 6.5
  lv = [g.update(10.0, 6.0) for _ in range(60)]
  assert lv[-1] == 1.0 and all(b >= a for a, b in zip(lv, lv[1:], strict=False))
  assert max(b - a for a, b in zip(lv, lv[1:], strict=False)) <= M.DT_CTRL / M.RAMP_UP_S + 1e-9
  for v in (6.0, 5.6, 5.5):                                            # inside the band: stays open
    assert g.update(v, 6.0) == 1.0 and g.open
  g.update(5.49, 6.0)
  assert not g.open                                                    # closes at once below 5.5
  n = 0
  while g.update(5.0, 6.0) > 0.0:
    n += 1
  assert n <= M.RAMP_DOWN_S / M.DT_CTRL
  # dips back above 6.5 shorter than the hold do not reopen it
  for _ in range(5):
    for _ in range(40):
      assert g.update(7.0, 6.0) == 0.0
    g.update(6.2, 6.0)
  assert not g.open


def test_speed_gate_off_at_zero():
  g = M.SpeedGate()
  assert g.update(0.0, 0.0) == 1.0 and g.open


def test_low_speed_holds_1x_with_reason():
  u = TorqueMult()
  for _ in range(200):
    assert u.decide(3, 1.0, True, False, True, v_ego=4.3, min_speed=6.0) == 1.0
    assert u.commit(True) == 0 and u.reason == M.LOW_SPEED and u.byte3 == 0x00


def test_low_speed_reason_priority():
  u = TorqueMult()
  u.decide(3, 1.0, False, True, False, v_ego=1.0, min_speed=6.0)
  assert u.pending_reason == M.NOT_STEERING                            # disengaged reads as lat_inactive, not low_speed
  u.decide(3, 1.0, True, True, False, v_ego=1.0, min_speed=6.0)
  assert u.pending_reason == M.LOW_SPEED


def test_codes_below_1x_are_not_gated():
  for code in (1, 2):
    u = TorqueMult()
    u.decide(code, 1.0, True, False, True, v_ego=1.0, min_speed=6.0)
    assert u.commit(True) == code


@pytest.mark.parametrize("code,scale", [(3, 1.0), (3, 0.6), (7, 1.0), (4, 0.5)])
def test_net_gain_is_continuous_through_the_gate(code, scale):
  """factor * trim goes 1x -> factor * scale over the ramp, and back, with no step above one ramp increment."""
  u = TorqueMult()
  f = CODE_FACTOR[code]
  speeds = [4.0] * 50 + [8.0] * 150 + [5.0] * 60 + [8.0] * 150
  gains = []
  for v in speeds:
    s = u.decide(code, scale, True, False, True, v_ego=v, min_speed=6.0)
    u.commit(True)
    gains.append(CODE_FACTOR[u.code] * (s if u.code else 1.0))
    assert s <= 1.0 and s >= M.LAT_SCALE_MIN
  full = f * scale
  assert gains[0] == 1.0 and gains[199] == pytest.approx(full) and gains[-1] == pytest.approx(full)
  assert min(gains[200:260]) == 1.0
  up = abs(full - 1.0) * M.DT_CTRL / M.RAMP_UP_S
  down = abs(full - 1.0) * M.DT_CTRL / M.RAMP_DOWN_S
  steps = [abs(b - a) for a, b in zip(gains, gains[1:], strict=False)]
  assert max(steps) <= max(up, down) + 1e-9
