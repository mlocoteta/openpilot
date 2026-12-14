"""angle_cap_guard.py (Mat's live-tunable effort cap / stall-unwind guard / arm-burst backoff, 2026-12-14) wired into the T2F
Accord's 0xE4 path. Mat's own module tests, then the car path against libsafety (profile 9):
  - no /data/t2f_tune.json: every 0xE4 frame byte-identical to the fork without the module (dwell limit, stall guard, stuck
    back-off and arm drop all exercised)
  - test1 file in force: the effort is the module's cap (8 deg at low speed), the stall guard's 3 deg hold no longer applies,
    panda takes every frame; deleting the file goes back to today's chain
  - the 0x6A2 integrator and the 0x6A5 arm bit reach the module (guard and backoff fire)
  - the status goes into the rlog (carlog "EPS acg" lines)"""
import json
import os
import shutil
import subprocess
import sys

import pytest

from opendbc.car.honda.angle_cap_guard import AngleCapGuard, TuneFile
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import drive, target_deg
from opendbc.car.honda.tests.test_eps_v14_nostall import logs
from opendbc.car.honda.tests.test_eps_cal_status import honda_checksum
from opendbc.car.honda.tests.test_eps_v15_fork import V15Car, _Cap
from opendbc.car.honda.tests.test_rdx_angle_mode import LIN

HONDA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST1 = os.path.join(HONDA, "t2f_tune.test1.json")


def test_mats_module_tests_pass():
  r = subprocess.run([sys.executable, "-I", os.path.join(HONDA, "test_angle_cap_guard.py")], capture_output=True, text=True,
                     timeout=120)
  assert r.returncode == 0 and "ALL PASS" in r.stdout, r.stdout + r.stderr


class AcgCar(V15Car):
  """V15Car whose 0x6A2 carries an angle-loop integrator (INTEGRATOR, bytes 4-5, signed)."""
  def __init__(self, ci, integ=0, **kw):
    self.integ = integ
    super().__init__(ci, **kw)

  def frames(self):
    out = []
    for a, d, b in super().frames():
      if a == LIN and self.integ:
        x = bytearray(d)
        x[4:6] = (int(self.integ) & 0xFFFF).to_bytes(2, "big")
        x[7] &= 0xF0
        x[7] |= honda_checksum(bytes(x), LIN)
        d = bytes(x)
      out.append((a, d, b))
    return out


def attach(car, path):
  # the settings poll (once a second) on the harness's CAN time, not the wall clock
  g = AngleCapGuard(TuneFile(str(path), clock=lambda: car.t / 1e9))
  car.ci.CC.angle_guard = g
  car.ci.CC.angle_sender.angle_guard = g
  return g


def detach(car):
  car.ci.CC.angle_guard = None
  car.ci.CC.angle_sender.angle_guard = None


def drive_turn(car, frames=None, efforts=None):
  """A low-speed turn: engage straight, then a 200 deg plan the wheel follows at 30 % of the effort per frame until it
  stalls at 110 deg, with arm chatter while stalled, then back to centre, a disengage and a re-engage. Returns every 0xE4."""
  frames = [] if frames is None else frames

  def go(n, lat, desired, stall=None, arm=lambda i: False):
    for i in range(n):
      car.arm = arm(i)
      w = car.wheel
      dat, ok = car.step(lat, desired)
      assert ok, dat.hex()
      frames.append(dat)
      if drive(dat):
        e = target_deg(dat) - w
        if efforts is not None:
          efforts.append((e, w))
        nw = w + 0.3 * e
        car.wheel = min(nw, stall) if stall is not None else nw

  go(50, False, 0.0)
  go(150, True, 0.0)
  go(250, True, 200.0, stall=110.0, arm=lambda i: 60 <= i < 160 and i % 3 != 0)
  go(150, True, 200.0, stall=110.0, arm=lambda i: i % 3 == 0)
  go(250, True, 0.0)
  go(40, False, 0.0)
  go(150, True, -60.0)
  return frames


@pytest.mark.parametrize("flags", [{}, {"arm_drop": False}], ids=["all_on", "arm_drop_off"])
def test_no_tune_file_is_byte_identical_to_the_fork_without_the_module(tmp_path, flags):
  def make():
    c = AcgCar(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8, integ=1500)
    if flags:
      c.flags = dict(flags)
      c.configure()
    return c
  ref = make()
  detach(ref)
  want = drive_turn(ref)
  cc = ref.ci.CC
  # the scenario exercises today's effort limits, so identical frames mean something
  if flags:
    assert cc.stall_guard.fires >= 1 and cc.stuck.episodes >= 1     # the 3 deg hold and the stuck back-off
  else:
    assert cc.arm_drop.drops >= 1                                  # the arm-chatter request drop
  car = make()
  g = attach(car, tmp_path / "t2f_tune.json")           # never created
  got = drive_turn(car)
  assert len(got) == len(want)
  assert [f.hex() for f in got] == [f.hex() for f in want]
  assert not g.tune.loaded and g.tune.generation == 0 and g.status["gen"] == 0
  # the default instance reads /data/t2f_tune.json
  assert accord().CC.angle_guard.tune.path == "/data/t2f_tune.json"


def test_test1_file_caps_the_effort_at_8_deg_low_speed_and_replaces_the_3_deg_hold(tmp_path, caplog):
  p = tmp_path / "t2f_tune.json"
  shutil.copy(TEST1, p)
  car = AcgCar(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8)
  car.flags = dict(arm_drop=False, stuck_backoff=False)
  car.configure()
  g = attach(car, p)
  efforts = []
  with _Cap(caplog):
    drive_turn(car, efforts=efforts)
  assert g.tune.loaded and g.status["cap"] == 8.0
  big = [abs(e) for e, w in efforts]
  assert max(big) <= 8.0 + 0.11            # the cap (0.1 deg raw rounding)
  assert max(big) > 5.0                    # and more than the old 3 deg hold (panda took every frame: drive_turn asserts it)
  assert car.ci.CC.stall_guard.fires == 0  # the 3 deg stall guard never ran while the file was in force
  text = logs(caplog)
  assert "EPS acg cfg: gen 1" in text and "in force" in text
  assert "EPS acg g1 T cap 8.0" in text


def test_deleting_the_file_goes_back_to_todays_chain_within_a_second(tmp_path, caplog):
  p = tmp_path / "t2f_tune.json"
  shutil.copy(TEST1, p)
  car = AcgCar(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8)
  g = attach(car, p)
  for _ in range(100):
    car.step(True, 5.0)
  assert car.ci.CC.angle_sender.acg_tuned
  os.remove(p)
  with _Cap(caplog):
    for _ in range(110):
      car.step(True, 5.0)
  assert not g.tune.loaded and not car.ci.CC.angle_sender.acg_tuned and g.status["cap"] == 3.0
  assert "absent or never parsed" in logs(caplog)


def test_integrator_and_arm_reach_the_module(tmp_path):
  p = tmp_path / "t2f_tune.json"
  p.write_text(json.dumps({"cap_deg_low": 8, "guard_enable": True, "arm_backoff_enable": False}))
  car = AcgCar(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8, wheel=100.0, integ=2000)
  car.flags = dict(arm_drop=False, stuck_backoff=False, stall_guard=False)
  car.configure()
  g = attach(car, p)
  stages = []
  for _ in range(120):
    dat, ok = car.step(True, 150.0)      # stalled at 100 deg (wheel never moves, rate 0), integrator 2000
    assert ok
    stages.append(g.status["stage"])
  assert "guard" in stages and g.status["guard"]
  assert car.ci.CS.eps_reset_watch.integrator == 2000
  # held at the wheel, bled 0.5 deg toward centre
  assert abs(car.ci.CC.angle_sender.out_angle - 99.5) < 0.11

  p.write_text(json.dumps({"cap_deg_low": 8, "arm_backoff_enable": True}))
  os.utime(p, ns=(0, 10**18))
  car2 = AcgCar(accord(), lever=0, v=4.0, eps_mode=8, tele_mode=8, wheel=0.0)
  car2.flags = dict(arm_drop=False, stuck_backoff=False, stall_guard=False)
  car2.configure()
  g2 = attach(car2, p)
  for _ in range(60):
    car2.step(True, 2.0)
  car2.arm = True
  seen = []
  for _ in range(60):
    dat, ok = car2.step(True, 20.0)
    assert ok
    seen.append(g2.status["stage"])
  assert "backoff" in seen
