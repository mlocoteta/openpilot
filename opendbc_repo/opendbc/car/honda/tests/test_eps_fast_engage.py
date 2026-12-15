"""Highway re-engage and VM understeer (T2F Accord, angle mode, 2026-12-12 highway review): the speed-scheduled engage
(honda_meps_angle_mode.engage_times, flag /data/HondaEpsFastEngage) and the Accord 9G tireStiffnessFactor 0.83. The car-level
tests check every 0xE4 against panda's own safety code (libsafety, profile 9)."""
import os
import tempfile
from types import SimpleNamespace

import pytest

from opendbc.car.honda import honda_meps_angle_mode as cam
from opendbc.car.honda.honda_meps_angle_mode import AngleModeSender, engage_times, fast_engage_weight
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.values import CAR
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import drive, target_deg
from opendbc.car.honda.tests.test_eps_v12_telemetry import V12Car

DT = 0.01


def test_weight_and_times():
  assert fast_engage_weight(0.0) == 0.0 and fast_engage_weight(cam.FAST_ENGAGE_V0) == 0.0
  assert fast_engage_weight(cam.FAST_ENGAGE_V1) == 1.0 and fast_engage_weight(30.0) == 1.0
  ws = [fast_engage_weight(v / 10) for v in range(80, 170)]
  assert all(b >= a for a, b in zip(ws, ws[1:], strict=False))
  assert max(b - a for a, b in zip(ws, ws[1:], strict=False)) < 0.03                     # a smooth blend, not a step
  assert engage_times(cam.ENGAGE_FADE_S, 25.0, False) == (cam.ENGAGE_FADE_S, cam.ENGAGE_FADE_S, cam.ENGAGE_FLOOR)
  assert engage_times(cam.ENGAGE_FADE_S, 5.0, True) == (cam.ENGAGE_FADE_S, cam.ENGAGE_FADE_S, cam.ENGAGE_FLOOR)
  assert engage_times(cam.ENGAGE_FADE_S, 25.0, True) == pytest.approx((0.5, 0.4, 0.5))
  assert engage_times(0.2, 25.0, True)[:2] == (0.2, 0.2)                                  # never slower than asked
  assert engage_times(0.0, 25.0, True) == (0.0, 0.0, cam.ENGAGE_FLOOR)


def sender_run(v, fast, n=200, desired=10.0, wheel=0.0):
  s = AngleModeSender()
  return [s.update(True, desired, wheel, v, True, 0.0, cam.ENGAGE_FADE_S, fast_engage=fast)[0] for _ in range(n)], s


@pytest.mark.parametrize("v", [0.5, 5.0, 8.9])
def test_low_speed_engage_is_unchanged(v):
  assert sender_run(v, True)[0] == sender_run(v, False)[0]


def test_engage_at_speed_is_faster_and_within_the_step():
  v = 25.0
  slow, _ = sender_run(v, False, desired=8.0)
  fast, _ = sender_run(v, True, desired=8.0)
  step = min(float(__import__("numpy").interp(v, cam._V, cam.ANGLE_STEP_DEG)), cam.std_angle_step(v))
  for raws in (slow, fast):
    assert max(abs(b - a) for a, b in zip(raws, raws[1:], strict=False)) / 10 <= step + 0.1 + 1e-9
  t_half = lambda raws: next(i for i, r in enumerate(raws) if abs(r) >= 40)   # 4 deg
  assert t_half(fast) < 0.7 * t_half(slow)


def test_progress_never_goes_back_when_speed_drops():
  s = AngleModeSender()
  for _ in range(20):
    s.update(True, 10.0, 0.0, 25.0, True, 0.0, cam.ENGAGE_FADE_S, fast_engage=True)
  r, f = s.ramp_x, s.fade_x
  s.update(True, 10.0, 0.0, 3.0, True, 0.0, cam.ENGAGE_FADE_S, fast_engage=True)
  assert s.ramp_x >= r and s.fade_x >= f
  s.update(False, 10.0, 0.0, 3.0, True, 0.0, cam.ENGAGE_FADE_S, fast_engage=True)
  assert s.ramp_x == 0.0 and s.fade_x == 0.0


def test_flag_file():
  from openpilot.starpilot.car.honda.modified_eps import flag_on
  assert cam.FAST_ENGAGE_FLAG == "/data/HondaEpsFastEngage" and ModifiedEpsSettings().fast_engage
  with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "f")
    assert flag_on(p)
    with open(p, "w") as f:
      f.write("0")
    assert not flag_on(p)


class FastCar(V12Car):
  def __init__(self, ci, fast=True, **kw):
    self.fast = fast
    super().__init__(ci, **kw)

  def set(self, code, scale, dwell=True, min_speed=0.0):
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, mult_min_speed=min_speed,
      fast_engage=getattr(self, "fast", True)))


def resume(fast, v=25.0):
  car = FastCar(accord(), fast=fast, code=None, v=v, wheel=2.0)
  for _ in range(50):
    car.step(False, 2.0)
  out = []
  for _ in range(150):
    dat, ok = car.step(True, 8.0)
    assert ok, dat.hex()                 # panda accepts every frame of the faster engage
    if drive(dat):
      out.append(target_deg(dat))
  return out


def test_car_resume_at_speed_is_faster_and_panda_accepts_it():
  slow, fast = resume(False), resume(True)
  reach = lambda xs: next(i for i, x in enumerate(xs) if x >= 5.0)
  assert reach(fast) < 0.7 * reach(slow)
  assert resume(True, v=5.0) == resume(False, v=5.0)


def test_accord_9g_tire_stiffness():
  # accord-combined: 0.83 in angle mode only; the TI / SSV3 tunes keep the 1.0 they were fit on
  from opendbc.car import scale_tire_stiffness
  from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode, declare_angle_eps
  CP = CarInterface.get_non_essential_params(CAR.HONDA_ACCORD_9G)
  assert CP.tireStiffnessFactor == pytest.approx(1.0)
  CP = apply_angle_mode(declare_angle_eps(CP, True), True)
  assert CP.tireStiffnessFactor == pytest.approx(0.83)
  assert (CP.tireStiffnessFront, CP.tireStiffnessRear) == pytest.approx(
    scale_tire_stiffness(CP.mass, CP.wheelbase, CP.centerToFront, 0.83))
