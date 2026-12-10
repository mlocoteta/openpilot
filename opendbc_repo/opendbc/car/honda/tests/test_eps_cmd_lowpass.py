"""Steering command low-pass (meps/cmd_lowpass.py) on the T2F Accord angle path: a 2nd-order Butterworth on
actuators.steeringAngleDeg before AngleModeSender, reset to the wheel on each engage, live kill switch and cutoff files.

The CarController cases run the whole Accord angle-mode path (CarInterface, CarController, packer) and check every 0xE4
against panda's own safety code (libsafety, profile 9)."""
import logging
import math
import random
from types import SimpleNamespace

import numpy as np
import pytest

from opendbc.car import DT_CTRL
from opendbc.car.carlog import carlog
from opendbc.car.honda.meps import cmd_lowpass as L
from opendbc.car.honda.meps.cmd_lowpass import CmdLowpass, butter2, parse_hz, parse_on
from opendbc.car.honda.modified_eps import DEFAULT_SETTINGS, ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import MultCar, drive, target_deg
from opendbc.car.honda.tests.test_rdx_angle_mode import rdx


def response(lp, f_hz, hz=L.DEFAULT_HZ, n=3000):
  """Steady-state gain and lag (s) of the filter for a sine at f_hz, by simulation."""
  t = np.arange(n) * DT_CTRL
  x = np.sin(2 * math.pi * f_hz * t)
  lp.reset(0.0)
  y = np.array([lp.update(v, 0.0, True, True, hz) for v in x])
  k = n // 2
  ref = np.exp(-2j * math.pi * f_hz * t[k:])
  hx, hy = np.dot(x[k:], ref), np.dot(y[k:], ref)
  ratio = hy / hx
  return abs(ratio), -np.angle(ratio) / (2 * math.pi * f_hz)


# --- the filter ---

def test_defaults_and_flags():
  assert L.LOWPASS_FLAG == "/data/HondaEpsCmdLowpass" and L.LOWPASS_HZ_FLAG == "/data/HondaEpsCmdLowpassHz"
  assert L.DEFAULT_HZ == 4.0
  assert DEFAULT_SETTINGS.cmd_lowpass is True and DEFAULT_SETTINGS.cmd_lowpass_hz == L.DEFAULT_HZ


def test_parse_kill_switch():
  assert parse_on(None) is True                       # absent: on
  for text, on in (("0", False), ("0\n", False), (" 0 ", False), ("1", True), ("", True), ("off", True), ("00", True)):
    assert parse_on(text) is on, text


def test_parse_cutoff():
  assert parse_hz(None) == L.DEFAULT_HZ
  for text, hz in (("4", 4.0), ("2.5\n", 2.5), ("0.2", L.HZ_MIN), ("50", L.HZ_MAX), ("0", L.DEFAULT_HZ), ("-3", L.DEFAULT_HZ),
                   ("nan", L.DEFAULT_HZ), ("inf", L.DEFAULT_HZ), ("x", L.DEFAULT_HZ), ("", L.DEFAULT_HZ)):
    assert parse_hz(text) == hz, text


@pytest.mark.parametrize("hz", [1.0, 2.5, 3.0, 4.0, 10.0])
def test_coefficients_are_scipy_butterworth(hz):
  signal = pytest.importorskip("scipy.signal")
  b, a = butter2(hz)
  bs, as_ = signal.butter(2, hz, fs=1 / DT_CTRL)
  assert np.allclose(b, bs, atol=1e-12) and np.allclose((1.0, *a), as_, atol=1e-12)
  assert abs(sum(b) / (1.0 + sum(a)) - 1.0) < 1e-12       # unity DC gain


def test_default_coefficients_pinned():
  """scipy.signal.butter(2, 3.0, fs=100) (scipy is not in every test environment)."""
  b, a = butter2(3.0)
  assert np.allclose(b, (0.007820208033497193, 0.015640416066994386, 0.007820208033497193), rtol=0, atol=1e-12)
  assert np.allclose(a, (-1.734725768809275, 0.7660066009432638), rtol=0, atol=1e-12)


def test_frequency_response_at_default():
  """4 Hz (default since 12-10): control band passes with ~56 ms delay; the ripple band (6.8 Hz) and the 20 Hz model
  staircase are cut."""
  lp = CmdLowpass()
  for f, gmin in ((0.5, 0.999), (1.0, 0.995)):
    g, lag = response(lp, f)
    assert g > gmin and 0.045 < lag < 0.065, (f, g, lag)
  assert response(lp, 6.8)[0] < 0.35
  assert response(lp, 20.0)[0] < 0.035


def test_frequency_response_at_3hz():
  """3 Hz (the previous default, /data/HondaEpsCmdLowpassHz = 3): ~75 ms delay, deeper cut."""
  lp = CmdLowpass()
  for f, gmin in ((0.5, 0.999), (1.0, 0.99)):
    g, lag = response(lp, f, hz=3.0)
    assert g > gmin and 0.06 < lag < 0.080, (f, g, lag)
  assert response(lp, 6.8, hz=3.0)[0] < 0.2
  assert response(lp, 20.0, hz=3.0)[0] < 0.02


def test_step_overshoot_bounded():
  lp = CmdLowpass()
  lp.reset(0.0)
  y = [lp.update(10.0, 0.0, True) for _ in range(200)]
  assert max(y) < 10.0 * 1.05 and abs(y[-1] - 10.0) < 1e-3


def test_engage_starts_at_wheel_without_step():
  lp = CmdLowpass()
  for _ in range(20):
    lp.update(5.0, 1.0, True)
  y0 = lp.update(40.0, -12.0, False)          # previous frame not steering: restart at the wheel
  b0 = butter2(L.DEFAULT_HZ)[0][0]
  assert y0 == pytest.approx(-12.0 + b0 * (40.0 + 12.0))
  assert b0 < 0.015 and abs(y0 + 12.0) < 0.75          # a 52 deg plan jump moves the first target < 1 deg


def test_off_passes_raw_and_switching_on_does_not_step():
  lp = CmdLowpass()
  xs = [3.0 * math.sin(0.05 * i) + (2.0 if i % 5 < 2 else 0.0) for i in range(400)]
  out = []
  for i, x in enumerate(xs):
    on = i >= 200
    y = lp.update(x, 0.0, True, on)
    if not on:
      assert y == x                             # off: the raw command, bit for bit
    out.append(y)
  assert abs(out[200] - xs[199]) < 2.5          # first filtered frame starts from the raw state: no jump past the input's own


def test_cutoff_change_keeps_state():
  lp = CmdLowpass()
  for _ in range(300):
    lp.update(20.0, 0.0, True, True, 3.0)
  y = lp.update(20.0, 0.0, True, True, 5.0)
  assert lp.hz == 5.0 and y == pytest.approx(20.0, abs=1e-6)


def test_nan_command_does_not_poison_state():
  lp = CmdLowpass()
  for _ in range(50):
    lp.update(5.0, 5.0, True)
  assert math.isnan(lp.update(math.nan, 4.0, True))
  assert math.isfinite(lp.update(5.0, 4.0, True))


def test_no_angle_or_speed_scheduling():
  """One linear filter: the same input shape gives the same response at any angle offset (no gain schedule by angle)."""
  rng = random.Random(3)
  noise = [rng.uniform(-2, 2) for _ in range(500)]
  def run(offset):
    lp = CmdLowpass()
    lp.reset(offset)
    return np.array([lp.update(offset + n, offset, True) for n in noise]) - offset
  assert np.allclose(run(0.0), run(250.0), atol=1e-9) and np.allclose(run(0.0), run(-90.0), atol=1e-9)


# --- CarController ---

class LpCar(MultCar):
  def set(self, code, scale, dwell=True, on=True, hz=L.DEFAULT_HZ, min_speed=0.0):
    self.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(
      dwell_limit=dwell, torque_mult_code=code, mult_lat_scale=scale, cmd_lowpass=on, cmd_lowpass_hz=hz,
      mult_min_speed=min_speed))


def test_only_the_declared_t2f_accord_has_it():
  assert accord().CC.cmd_lowpass is not None
  assert accord(angle=False).CC.cmd_lowpass is None and rdx().CC.cmd_lowpass is None


def chatter(i, sweep=True):
  """A plan with a 20 Hz staircase and 6.8 Hz chatter on a slow sweep (or a constant 10 deg), the shape of route 0000004e's
  command."""
  base = 20.0 * math.sin(2 * math.pi * 0.3 * i * DT_CTRL) if sweep else 10.0
  stair = 1.5 * ((i // 5) % 2)
  return base + stair + 1.5 * math.sin(2 * math.pi * 6.8 * i * DT_CTRL)


def run_car(on, code=None, n=900, v=8.0, sweep=True):
  car = LpCar(accord(), code=code, v=v, wheel=0.0)
  car.set(code, 1.0, on=on)
  sent = []
  for i in range(n):
    dat, ok = car.step(i >= 30, chatter(i, sweep))
    assert ok, (i, dat.hex())
    if drive(dat):
      car.wheel = target_deg(dat)
      sent.append(target_deg(dat))
  return car, np.array(sent)


def hf(x):
  """RMS about the mean once settled (the plan underneath is constant)."""
  y = np.asarray(x)[300:]
  return float(np.std(y))


@pytest.mark.parametrize("code", [None, 3])
def test_filter_on_cuts_chatter_in_the_sent_target_and_panda_allows_every_frame(code):
  _, raw = run_car(False, code, sweep=False)
  car, filt = run_car(True, code, sweep=False)
  assert len(raw) == len(filt) > 800
  assert hf(filt) < 0.75 * hf(raw), (hf(filt), hf(raw))  # 4 Hz: 0.30 vs 0.43 (3 Hz: 0.22); the 6.8 Hz part at -10 dB is left
  assert abs(np.mean(filt[300:]) - np.mean(raw[300:])) < 0.3                  # same plan underneath
  _, raw = run_car(False, code)                                                 # slow sweep: still tracks it
  _, filt = run_car(True, code)
  assert np.max(np.abs(filt[200:] - raw[200:])) < 6.0
  assert car.ci.CC.cmd_lowpass.on


def test_engage_first_target_is_the_wheel():
  car = LpCar(accord(), v=8.0, wheel=-35.0)
  car.set(None, 1.0, on=True)
  for _ in range(20):
    dat, ok = car.step(False, 10.0)
    assert ok and not drive(dat)
  dat, ok = car.step(True, 10.0)
  assert ok and drive(dat) and abs(target_deg(dat) + 35.0) < 1.0
  assert abs(car.ci.CC.cmd_lowpass.out + 35.0) < 3.0                           # the filter restarted at the wheel, not at 10


def test_kill_switch_live_off_is_the_raw_command_path():
  """Off: the sender sees the raw command, so the frames equal a build without the filter (controller None)."""
  def run(has_lp):
    car = LpCar(accord(), v=8.0, wheel=0.0)
    car.set(None, 1.0, on=False)
    if not has_lp:
      car.ci.CC.cmd_lowpass = None
    out = []
    for i in range(400):
      dat, ok = car.step(20 <= i < 350, chatter(i))
      assert ok
      car.wheel = target_deg(dat) if drive(dat) else car.wheel
      out.append(dat)
    return out
  assert run(True) == run(False)


def test_toggling_mid_drive_stays_inside_panda():
  car = LpCar(accord(), v=12.0, wheel=0.0)
  for i in range(1200):
    car.set(None, 1.0, on=(i // 150) % 2 == 0, hz=(2.0, 3.0, 6.0)[(i // 400) % 3])
    dat, ok = car.step(i >= 10, chatter(i) * 2)
    assert ok, (i, dat.hex())
    car.wheel = target_deg(dat) if drive(dat) else car.wheel


def test_carlog_config_line():
  lines = []

  class Grab(logging.Handler):
    def emit(self, record):
      lines.append(record.getMessage())
  h = Grab()
  carlog.addHandler(h)
  try:
    car = LpCar(accord(), v=8.0)
    car.set(None, 1.0, on=True)
    for _ in range(5):
      car.step(True, 1.0)
    car.set(None, 1.0, on=False)
    for _ in range(5):
      car.step(True, 1.0)
    car.set(None, 1.0, on=True, hz=3.0)
    car.step(True, 1.0)
  finally:
    carlog.removeHandler(h)
  assert [x for x in lines if "EPS cmd lowpass" in x] == [
    "EPS cmd lowpass config: on, cutoff 4 Hz", "EPS cmd lowpass config: off, cutoff 4 Hz", "EPS cmd lowpass config: on, cutoff 3 Hz"]
