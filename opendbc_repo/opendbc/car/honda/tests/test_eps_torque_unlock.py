"""EPS torque unlock (meps/torque_unlock.py): one level-triggered bit, off by default, cleared on every frame that is not a
DRIVE frame of an engaged, fault-free, latched T2F Accord with the operator flag on; the effort scale only while it is set.

Runs the whole Accord angle-mode path (CarInterface, CarController, packer) with the EPS side of the bus scripted, and checks
frames against panda's own safety code (libsafety)."""
import math
import random
from types import SimpleNamespace

import pytest

from opendbc.car import structs
from opendbc.car.honda.meps import torque_unlock as U
from opendbc.car.honda.meps.torque_unlock import BitLocation, TorqueUnlock, parse_lat_scale, scale_effort, set_bit
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_clarity_mode_switch import honda_checksum_ok
from opendbc.car.honda.tests.test_rdx_angle_mode import SAFETY, Car, rdx
from opendbc.safety.tests.libsafety import libsafety_py

LOC = BitLocation(addr=0xE4, byte=3, bit=0, bus="lkas")   # a test location (byte 3 is all-zero today)


class UnlockCar(Car):
  """The Accord harness with carState faults scriptable and the 0xE4 frame returned raw."""
  def __init__(self, ci, flag=True, scale=1.0, **kw):
    super().__init__(ci, **kw)
    self.fault_temp = self.fault_perm = False
    self.set(flag, scale)

  def set(self, flag, scale, dwell=True):
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_unlock=flag, unlock_lat_scale=scale))

  def step(self, lat, desired):
    self.k += 1
    self.t += 10_000_000
    SAFETY.set_timer((self.t // 1000) & 0xFFFFFFFF)
    frames = self.frames()
    for addr, dat, bus in frames:
      SAFETY.safety_rx_hook(libsafety_py.make_CANPacket(addr, bus, dat))
    cs = self.ci.update([(self.t, frames)])
    self.ci.CS.out = structs.CarState(vEgo=self.v, steeringAngleDeg=cs.steeringAngleDeg, steeringRateDeg=0.0,
                                      steerFaultTemporary=self.fault_temp, steerFaultPermanent=self.fault_perm).as_reader()
    cc = structs.CarControl(latActive=lat)
    cc.actuators.steeringAngleDeg = float(desired)
    _, sends = self.ci.apply(cc.as_reader(), self.t)
    e4 = [(bytes(d), b) for a, d, b in sends if a == 0xE4]
    assert len(e4) == 1
    dat, bus = e4[0]
    ok = SAFETY.safety_tx_hook(libsafety_py.make_CANPacket(0xE4, bus, dat))
    return dat, ok

  @property
  def unlock(self):
    return self.ci.CC.torque_unlock


def bit(dat, loc=LOC):
  return bool(dat[loc.byte] >> loc.bit & 1)


def drive(dat):
  return dat[2] == 0x4C


def with_location(car, panda_allows=True):
  car.ci.CC.torque_unlock = TorqueUnlock(LOC, panda_allows=panda_allows)
  return car


# --- defaults: nothing written ---

def test_default_has_no_location_and_panda_gate_closed():
  assert U.UNLOCK_BIT is None and U.PANDA_ALLOWS_UNLOCK is False
  assert U.UNLOCK_FLAG == "/data/HondaEpsTorqueUnlock" and U.UNLOCK_LAT_SCALE_FLAG == "/data/HondaEpsUnlockLatScale"
  assert ModifiedEpsSettings().torque_unlock is False and ModifiedEpsSettings().unlock_lat_scale == 1.0


@pytest.mark.parametrize("flag,scale", [(False, 1.0), (True, 1.0), (True, 0.3)])
def test_default_frames_are_byte_identical_to_no_unlock(flag, scale):
  """No location: whatever the flag files say, every 0xE4 frame equals the build without the unlock (controller None)."""
  def run(has_unlock):
    car = UnlockCar(accord(), flag=flag, scale=scale, v=8.0, wheel=0.0)
    if not has_unlock:
      car.ci.CC.torque_unlock = None
    out = []
    for i in range(300):
      dat, ok = car.step(30 <= i < 250, 25.0 if i < 150 else -10.0)
      assert ok
      car.wheel = int.from_bytes(dat[0:2], "big", signed=True) / -10. if drive(dat) else car.wheel
      out.append(dat)
    if has_unlock:
      assert not car.unlock.active and car.unlock.reason == U.NO_LOCATION and car.unlock.active_s == 0.0
    return out
  assert run(True) == run(False)


def test_location_without_panda_gate_writes_nothing():
  car = with_location(UnlockCar(accord(), v=8.0), panda_allows=False)
  for _ in range(100):
    dat, ok = car.step(True, 5.0)
    assert ok and not bit(dat)
  assert not car.unlock.active and car.unlock.reason == U.PANDA_BLOCKS


def test_only_the_declared_t2f_accord_has_it():
  assert accord().CC.torque_unlock is not None
  assert accord(angle=False).CC.torque_unlock is None and rdx().CC.torque_unlock is None


# --- asserted only on engaged DRIVE frames, level-triggered ---

def test_set_on_every_drive_frame_and_checksum_valid():
  car = with_location(UnlockCar(accord(), v=8.0))
  frames = [car.step(True, 3.0)[0] for _ in range(120)]
  assert all(honda_checksum_ok(f) for f in frames)
  assert all(bit(f) == drive(f) for f in frames)       # level: every DRIVE frame carries it, no other frame does
  assert sum(bit(f) for f in frames) >= 110 and car.unlock.active and car.unlock.reason == ""


def test_never_while_disengaged_and_cleared_on_the_disengage_frame():
  car = with_location(UnlockCar(accord(), v=8.0))
  for _ in range(50):
    dat, _ = car.step(False, 3.0)
    assert not bit(dat) and car.unlock.reason == U.NOT_STEERING
  for _ in range(50):
    dat, _ = car.step(True, 3.0)
  assert bit(dat)
  dat, _ = car.step(False, 3.0)                          # disengage: the same tick
  assert not bit(dat) and not drive(dat) and car.unlock.reason == U.NOT_STEERING


@pytest.mark.parametrize("which", ["fault_temp", "fault_perm"])
def test_cleared_on_any_steer_fault(which):
  car = with_location(UnlockCar(accord(), v=8.0))
  for _ in range(50):
    dat, _ = car.step(True, 3.0)
  assert bit(dat)
  setattr(car, which, True)
  dat, _ = car.step(True, 3.0)
  assert not bit(dat) and car.unlock.reason == U.STEER_FAULT and car.unlock.scale == 1.0
  setattr(car, which, False)
  dat, _ = car.step(True, 3.0)
  assert bit(dat)


def test_cleared_while_ref_unlatched():
  car = with_location(UnlockCar(accord(), v=8.0))
  for _ in range(50):
    dat, _ = car.step(True, 3.0)
  assert bit(dat)
  car.ref_latched = 0
  seen = [car.step(True, 3.0)[0] for _ in range(30)]
  assert not any(bit(f) for f in seen)
  assert car.ci.CS.eps_reset_watch.ref_latched is False


@pytest.mark.parametrize("flag,scale,reason", [(False, 0.5, U.FLAG_OFF), (True, None, U.SCALE_INVALID)])
def test_cleared_by_the_operator_files_within_a_frame(flag, scale, reason):
  car = with_location(UnlockCar(accord(), v=8.0))
  for _ in range(50):
    dat, _ = car.step(True, 3.0)
  assert bit(dat)
  car.set(flag, scale)
  dat, ok = car.step(True, 3.0)
  assert ok and not bit(dat) and car.unlock.reason == reason


def test_unlock_decision_matrix():
  u = TorqueUnlock(LOC, panda_allows=True)
  base = dict(flag_on=True, lat_scale=0.5, lat_active=True, steer_fault=False, ref_latched=True)
  assert u.decide(**base) == 0.5 and u.commit(True) and u.scale == 0.5
  for k, v, reason in (("flag_on", False, U.FLAG_OFF), ("lat_scale", None, U.SCALE_INVALID),
                       ("lat_active", False, U.NOT_STEERING), ("steer_fault", True, U.STEER_FAULT),
                       ("ref_latched", False, U.REF_UNLATCHED), ("ref_latched", None, U.REF_UNLATCHED)):
    assert u.decide(**{**base, k: v}) == 1.0
    assert not u.commit(True) and u.reason == reason and u.scale == 1.0
  u.decide(**base)
  assert not u.commit(False) and u.reason == U.NOT_STEERING and u.scale == 1.0   # sender did not send DRIVE
  assert TorqueUnlock(None).decide(**base) == 1.0


# --- the effort scale ---

def test_scale_clamp_and_parse():
  assert parse_lat_scale(None) == 1.0
  for text, expected in (("0.5", 0.5), ("3", 1.0), ("1.0", 1.0), ("0.05", U.LAT_SCALE_MIN), ("0", None), ("-1", None),
                         ("nan", None), ("inf", None), ("-inf", None), ("x", None), ("", None)):
    assert parse_lat_scale(text) == expected, text
  u = TorqueUnlock(LOC, panda_allows=True)
  for s in (7.0, 1.5):
    assert u.decide(True, s, True, False, True) == 1.0     # never raises authority
  assert u.decide(True, 0.01, True, False, True) == U.LAT_SCALE_MIN


def test_scale_never_raises_and_keeps_the_sign():
  rng = random.Random(11)
  for _ in range(5000):
    wheel = rng.uniform(-200, 200)
    target = wheel + rng.uniform(-60, 60)
    s = rng.choice((rng.uniform(-1, 3), rng.uniform(0, 1)))
    e_in, e_out = target - wheel, scale_effort(target, wheel, s) - wheel
    assert abs(e_out) <= abs(e_in) + 1e-9
    assert e_out == 0.0 or math.copysign(1, e_out) == math.copysign(1, e_in)
    assert abs(e_out) >= U.LAT_SCALE_MIN * abs(e_in) - 1e-9


def efforts(car, plan, frames, wheel):
  out = []
  for _ in range(frames):
    car.wheel = wheel
    dat, ok = car.step(True, plan)
    assert ok
    out.append(int.from_bytes(dat[0:2], "big", signed=True) / -10. - wheel if drive(dat) else 0.0)
  return out


def test_scale_applies_only_while_unlocked():
  """A held wheel at 2 deg, the plan at 8 deg (effort below the dwell trigger): scale 0.5 halves the effort once settled;
  with the unlock cleared (flag off) the same scale file changes nothing."""
  def run(flag, scale, loc=True, panda_allows=False):
    car = UnlockCar(accord(), flag=flag, scale=scale, v=8.0, wheel=2.0)
    if loc:
      with_location(car, panda_allows)
    return efforts(car, 8.0, 300, 2.0)
  base = run(False, 1.0, loc=False)
  assert run(False, 0.5, panda_allows=False) == base            # flag off: identical
  assert base[-1] == pytest.approx(6.0, abs=0.15)
  # panda_allows=True with today's panda blocks the frames (see test below), so check the scale on the controller alone
  car = UnlockCar(accord(), flag=True, scale=0.5, v=8.0, wheel=2.0)
  with_location(car, panda_allows=True)
  for _ in range(300):
    car.wheel = 2.0
    car.step(True, 8.0)
  assert car.unlock.active and car.unlock.scale == 0.5
  assert car.ci.CC.angle_sender.out_angle - 2.0 == pytest.approx(3.0, abs=0.15)
  assert car.ci.CC.angle_sender.out_angle - 2.0 > 0                                  # sign kept


def test_scale_switch_in_and_out_moves_at_most_one_step():
  car = with_location(UnlockCar(accord(), flag=True, scale=1.0, v=8.0, wheel=2.0))
  outs = []
  for i in range(400):
    car.wheel = 2.0
    car.set(True, 0.2 if 150 <= i < 250 else 1.0)
    car.step(True, 20.0)
    outs.append(car.ci.CC.angle_sender.out_angle)
  steps = [abs(b - a) for a, b in zip(outs, outs[1:], strict=False)]
  assert max(steps) <= 4.0 * 0.6 + 1e-6                     # the sender's per-frame step bound at 8 m/s
  assert outs[240] - 2.0 == pytest.approx(0.2 * (outs[140] - 2.0), rel=0.1)


# --- panda ---

def test_todays_panda_blocks_an_e4_unlock_bit():
  """Documents the panda change the bit needs: today's angle-mode rule (byte 3 == 0, byte 2 == 0x4C) drops the frame."""
  car = with_location(UnlockCar(accord(), v=8.0), panda_allows=True)
  blocked = 0
  for _ in range(50):
    dat, ok = car.step(True, 3.0)
    blocked += bit(dat) and not ok
  assert blocked > 30


def test_set_bit_redoes_the_checksum_and_clears_cleanly():
  car = UnlockCar(accord(), flag=False, v=8.0)
  for _ in range(40):
    dat, ok = car.step(True, 3.0)
  assert ok and drive(dat)
  on = set_bit(dat, LOC, True)
  assert bit(on) and honda_checksum_ok(on) and on[:3] == dat[:3] and on[4] >> 4 == dat[4] >> 4
  assert set_bit(on, LOC, False) == dat and set_bit(dat, LOC, False) == dat


# --- logging ---

def test_carlog_lines_config_on_periodic_off_with_reason():
  import logging
  from opendbc.car.carlog import carlog
  lines = []

  class Grab(logging.Handler):
    def emit(self, record):
      lines.append(record.getMessage())
  h = Grab()
  carlog.addHandler(h)
  try:
    car = with_location(UnlockCar(accord(), flag=True, scale=0.5, v=8.0))
    for _ in range(250):
      car.step(True, 3.0)
    car.fault_temp = True
    car.step(True, 3.0)
  finally:
    carlog.removeHandler(h)
  ul = [x for x in lines if x.startswith("EPS torque unlock")]
  assert ul[0].startswith("EPS torque unlock config: flag 1, lat scale 0.5")
  assert sum(x.startswith("EPS torque unlock on: scale 0.500") for x in ul) == 1
  assert sum(x.startswith("EPS torque unlock: scale 0.500") for x in ul) >= 1      # periodic while on
  assert ul[-1].startswith("EPS torque unlock off: reason steer_fault")
