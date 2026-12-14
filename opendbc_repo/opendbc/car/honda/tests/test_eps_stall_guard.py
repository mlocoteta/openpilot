"""Low-speed authority + reset guard (T2F Accord, angle mode, 2026-12-12): the stall-aware dwell rule (meps/dwell_limit.py) and the
anti-stall arm guard (meps/stall_guard.py), the 0x6A5 arm decode (meps/limit_diag.py) and the operator files. The car-level
tests run the whole Accord angle-mode path and check every 0xE4 against panda's own safety code (libsafety, profile 9)."""
import math
import os
import tempfile
from types import SimpleNamespace

import pytest

from opendbc.car.honda.meps import dwell_limit as DL
from opendbc.car.honda.meps import stall_guard as SG
from opendbc.car.honda.meps.dwell_limit import DwellLimiter
from opendbc.car.honda.meps.limit_diag import ARM_MIN_FRAMES, ARM_STALE_UPDATES, EpsLimitDiag
from opendbc.car.honda.meps.stall_guard import StallGuard
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import drive, target_deg
from opendbc.car.honda.tests.test_eps_v12_telemetry import V12Car

DT = 0.01


# --- stall guard (unit) ---

def run_guard(g, arms, effort=8.0, steering=True, **kw):
  return [g.step(a, steering, effort, **kw) for a in arms]


def test_guard_needs_fire_s_of_arm():
  g = StallGuard()
  n = round(SG.FIRE_S / DT)
  c = run_guard(g, [True] * (n - 1))
  assert all(math.isinf(x) for x in c) and not g.active
  c = run_guard(g, [True])
  assert g.active and g.fires == 1 and c[0] < 8.0
  assert g.logs and g.logs[0].startswith("EPS stall guard on #1")


def test_guard_arm_flicker_below_threshold_never_fires():
  g = StallGuard()
  # 1 frame of arm in 4: the accumulator gains 0.01 and loses 3 x 0.005 per cycle, so it stays near 0
  run_guard(g, [True, False, False, False] * 500)
  assert not g.active and g.fires == 0


def test_guard_ramps_holds_releases():
  g = StallGuard()
  c = run_guard(g, [True] * 20, effort=10.0)            # fires at 8 frames, then arm keeps it held
  assert g.active
  c += run_guard(g, [False] * round(SG.HOLD_S / DT - 1), effort=10.0)
  assert c[-1] == pytest.approx(SG.GUARD_EFFORT_DEG)       # ramp done, still holding
  assert min(c) >= SG.GUARD_EFFORT_DEG - 1e-9
  # release: the ceiling rises at RELEASE_DEG_S and the guard lets go at RELEASE_DONE_DEG
  rel = run_guard(g, [False] * 400, effort=10.0)
  finite = [x for x in rel if math.isfinite(x)]
  assert all(b >= a for a, b in zip(finite, finite[1:], strict=False))
  assert not g.active and math.isinf(rel[-1])
  assert len(finite) == pytest.approx((SG.RELEASE_DONE_DEG - SG.GUARD_EFFORT_DEG) / (SG.RELEASE_DEG_S * DT), abs=3)
  assert any(x.startswith("EPS stall guard off: released") for x in g.logs)


def test_guard_rearm_during_release_walks_down_from_there():
  g = StallGuard()
  run_guard(g, [True] * 10 + [False] * round(SG.HOLD_S / DT + 50))
  assert g.active and g.releasing
  c0 = g.ceiling
  c = run_guard(g, [True] * 30, effort=40.0)
  assert c[0] <= c0 + 1e-9 and c[-1] == pytest.approx(SG.GUARD_EFFORT_DEG) and not g.releasing


@pytest.mark.parametrize("arm", [None])
def test_guard_unknown_arm_or_not_steering_resets(arm):
  g = StallGuard()
  run_guard(g, [True] * 20)
  assert g.active
  assert math.isinf(g.step(arm, True, 8.0)) and not g.active
  run_guard(g, [True] * 20)
  assert math.isinf(g.step(True, False, 8.0)) and not g.active and g.fires == 2


def test_guard_fire_s_tune():
  g = StallGuard()
  run_guard(g, [True] * 5, fire_s=0.05)
  assert g.active


def test_guard_apply_only_shrinks_and_keeps_sign():
  g = StallGuard()
  assert g.apply(50.0, 40.0, math.inf) == 50.0
  assert g.apply(50.0, 40.0, 3.0) == 43.0 and g.limited
  assert g.apply(30.0, 40.0, 3.0) == 37.0
  assert g.apply(41.0, 40.0, 3.0) == 41.0 and not g.limited


def test_parse_seconds():
  assert SG.parse_seconds(None, 0.08, 0.02, 0.5) == 0.08
  assert SG.parse_seconds("x", 0.08, 0.02, 0.5) == 0.08
  assert SG.parse_seconds("nan", 0.08, 0.02, 0.5) == 0.08
  assert SG.parse_seconds(" 0.2\n", 0.08, 0.02, 0.5) == 0.2
  assert SG.parse_seconds("9", 0.08, 0.02, 0.5) == 0.5 and SG.parse_seconds("0", 0.08, 0.02, 0.5) == 0.02


# --- stall-aware dwell (unit) ---

def dwell_run(d, n, effort=20.0, wheel=60.0, rate=0.0, v=4.0, aware=True):
  return [d.step(effort, wheel, DT, rate, v, aware) for _ in range(n)]


def test_dwell_stalled_wheel_is_capped_as_before():
  for aware in (True, False):
    d = DwellLimiter()
    c = dwell_run(d, 100, rate=0.0, aware=aware)
    assert c[-1] == pytest.approx(DL.CEILING_DEG)


def test_dwell_following_wheel_keeps_full_effort_at_low_speed():
  d = DwellLimiter()
  c = dwell_run(d, 300, rate=30.0)
  assert all(math.isinf(x) for x in c) and d.following and d.acc_s == 0.0
  # turning AWAY from the target does not count as following
  d = DwellLimiter()
  assert dwell_run(d, 100, rate=-30.0)[-1] == pytest.approx(DL.CEILING_DEG)
  # just under the threshold is a stall
  d = DwellLimiter()
  assert dwell_run(d, 100, rate=DL.STALL_RATE_DEG_S - 0.5)[-1] == pytest.approx(DL.CEILING_DEG)
  # the tune moves the threshold
  d = DwellLimiter()
  assert math.isinf(dwell_run(d, 100, rate=8.0)[-1]) is False
  d = DwellLimiter()
  assert all(math.isinf(d.step(20.0, 60.0, DT, 8.0, 4.0, True, stall_rate=5.0)) for _ in range(100))


def test_dwell_rule_unchanged_above_the_speed_and_when_off():
  d = DwellLimiter()
  assert dwell_run(d, 100, rate=30.0, v=DL.STALL_AWARE_MAX_V + 0.1)[-1] == pytest.approx(DL.CEILING_DEG)
  d = DwellLimiter()
  assert dwell_run(d, 100, rate=30.0, aware=False)[-1] == pytest.approx(DL.CEILING_DEG)


def test_dwell_cap_lifts_once_the_capped_wheel_follows_and_returns_on_a_stall():
  d = DwellLimiter()
  dwell_run(d, 100, rate=0.0)
  assert d.ceiling == pytest.approx(DL.CEILING_DEG)
  c = dwell_run(d, 100, rate=20.0)            # the wheel follows under the cap: the accumulator decays at once
  assert math.isinf(c[-1])
  c = dwell_run(d, 100, rate=0.0)
  assert c[-1] == pytest.approx(DL.CEILING_DEG)


# --- 0x6A5 arm decode ---

class DiagCp:
  """A CANParser stand-in for 0x6A5 EPS_TELEMETRY (8 raw bytes; only B7 varies here)."""
  def __init__(self):
    self.t = 0
    self.ts_nanos = {"EPS_TELEMETRY": {"B7": 0}}
    self.vl = {"EPS_TELEMETRY": {f"B{i}": 0 for i in range(8)}}
    self.vl_all = {"EPS_TELEMETRY": {f"B{i}": [] for i in range(8)}}

  def push(self, b7s):
    if b7s:
      self.t += 10_000_000
      self.ts_nanos["EPS_TELEMETRY"]["B7"] = self.t
      self.vl["EPS_TELEMETRY"]["B7"] = b7s[-1]
    for i in range(7):
      self.vl_all["EPS_TELEMETRY"][f"B{i}"] = [0] * len(b7s)
    self.vl_all["EPS_TELEMETRY"]["B7"] = list(b7s)


def test_arm_from_a_v12_tag_stream():
  diag, cp = EpsLimitDiag(True), DiagCp()
  for _ in range(ARM_MIN_FRAMES // 2):
    cp.push([0x15, 0x15]); diag.update(cp)
  assert diag.arm() is False
  cp.push([0x15, 0x1D]); diag.update(cp)
  assert diag.arm() is True
  cp.push([0x15, 0x15, 0x15]); diag.update(cp)
  assert diag.arm() is False
  for _ in range(ARM_STALE_UPDATES + 1):
    cp.push([]); diag.update(cp)
  assert diag.arm() is None               # stale


def test_arm_is_unknown_on_a_rolling_counter_stream():
  diag, cp = EpsLimitDiag(True), DiagCp()
  c = 0
  for _ in range(200):
    cp.push([c & 0xFF]); diag.update(cp); c += 1
    assert diag.arm() is None            # the DIAG build's FRAME_COUNTER: bit 3 is not an arm flag


def test_arm_unknown_before_enough_frames_and_when_disabled():
  diag, cp = EpsLimitDiag(True), DiagCp()
  cp.push([0x1D]); diag.update(cp)
  assert diag.arm() is None
  off = EpsLimitDiag(False)
  off.update(cp)
  assert off.arm() is None


# --- operator files ---

def test_settings_defaults_and_files():
  from openpilot.starpilot.car.honda.modified_eps import flag_number, flag_on, read_settings
  s = ModifiedEpsSettings()
  assert s.dwell_stall_aware and s.stall_guard and s.dwell_stall_rate == DL.STALL_RATE_DEG_S and s.stall_guard_fire_s == SG.FIRE_S
  assert DL.STALL_AWARE_FLAG == "/data/HondaEpsDwellStallAware" and SG.GUARD_FLAG == "/data/HondaEpsStallGuard"
  assert DL.STALL_RATE_FLAG == "/data/HondaEpsDwellStallRate" and SG.FIRE_S_FLAG == "/data/HondaEpsStallGuardFireS"
  with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "f")
    assert flag_on(p)
    for text, on in (("0", False), ("0\n", False), ("1", True), ("", True), ("off", True)):
      with open(p, "w") as f:
        f.write(text)
      assert flag_on(p) is on
    assert flag_number(os.path.join(d, "none"), 12.0, 3.0, 60.0) == 12.0
    with open(p, "w") as f:
      f.write("25")
    assert flag_number(p, 12.0, 3.0, 60.0) == 25.0

    class P:
      def get(self, k, return_default=True):
        return None
    files = {k: os.path.join(d, k) for k in ("aware", "guard", "rate", "fire")}
    for k, v in (("aware", "0"), ("guard", "0"), ("rate", "20"), ("fire", "0.15")):
      with open(files[k], "w") as f:
        f.write(v)
    s = read_settings(P(), dwell_flag=os.path.join(d, "x"), mult_flag=os.path.join(d, "x"), scale_flag=os.path.join(d, "x"),
                      lowpass_flag=os.path.join(d, "x"), lowpass_hz_flag=os.path.join(d, "x"),
                      min_speed_flag=os.path.join(d, "x"), stall_aware_flag=files["aware"], guard_flag=files["guard"],
                      stall_rate_flag=files["rate"], fire_s_flag=files["fire"])
    assert not s.dwell_stall_aware and not s.stall_guard and s.dwell_stall_rate == 20.0 and s.stall_guard_fire_s == 0.15


# --- the car path ---

class ArmCar(V12Car):
  """V12Car with the anti-stall arm bit scriptable in 0x6A5 B7, the wheel held (stalled) at a large angle."""
  def __init__(self, ci, guard=True, aware=True, **kw):
    self.arm = False
    self.guard, self.aware = guard, aware
    super().__init__(ci, **kw)

  def set(self, code, scale, dwell=True, min_speed=0.0):
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed,
      dwell_stall_aware=getattr(self, "aware", True), stall_guard=getattr(self, "guard", True),
      arm_drop=False))   # the guard on its own; the V15 arm drop (meps/v15.py) has its own tests (test_eps_v15_fork.py)

  def frames(self):
    out = super().frames()
    if self.arm:
      out[-1] = (0x6A5, bytes(7) + bytes([0x18 | (self.eps_mode & 7)]), self.bus.pt)
    return out


def efforts(car, n, desired):
  out = []
  for _ in range(n):
    dat, ok = car.step(True, desired)
    assert ok, dat.hex()                  # panda accepts every frame
    if drive(dat):
      out.append(target_deg(dat) - car.wheel)
  return out


@pytest.mark.parametrize("guard", [True, False])
def test_car_guard_backs_the_effort_off_while_the_eps_arms(guard):
  car = ArmCar(accord(), guard=guard, code=None, v=5.0, wheel=60.0)
  e = efforts(car, 300, 90.0)                       # stalled wheel at 60 deg, plan at 90: the dwell rule caps the effort
  assert e[-1] == pytest.approx(DL.CEILING_DEG, abs=0.15)
  car.arm = True
  e = efforts(car, 60, 90.0)
  if guard:
    assert e[-1] == pytest.approx(SG.GUARD_EFFORT_DEG, abs=0.15) and car.ci.CC.stall_guard.fires == 1
  else:
    assert e[-1] == pytest.approx(DL.CEILING_DEG, abs=0.15)
  car.arm = False
  e = efforts(car, round((SG.HOLD_S + 0.5) / DT), 90.0)
  assert e[-1] == pytest.approx(DL.CEILING_DEG, abs=0.15)   # released back to what the dwell rule allows


def test_car_no_arm_info_no_guard():
  car = ArmCar(accord(), code=None, v=5.0, wheel=60.0)
  car.arm = True
  car.eps_mode = 0
  # a rolling counter in byte 7 (the DIAG build) carries no arm flag: the guard never fires
  orig = car.frames

  def counter_frames():
    out = orig()
    out[-1] = (0x6A5, bytes(7) + bytes([car.k & 0xFF]), car.bus.pt)
    return out
  car.frames = counter_frames
  efforts(car, 400, 90.0)
  assert car.ci.CC.stall_guard.fires == 0
