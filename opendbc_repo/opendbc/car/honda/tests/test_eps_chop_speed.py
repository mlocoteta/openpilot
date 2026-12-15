"""Chop pause at speed + settle before re-engage (2026-12-15 late, T2F Accord V15-CHOPSRC; route 7e).

Route 7e: hands-off P64 bursts at 12-18.5 m/s on gentle curves (374 s, 854 s) ran unpaused for 1.5 s because ArmDrop only
acted below 12 m/s; and twice lateral re-engaged 0.08 s after a pause into a fast driver wheel turn, then status 2 0.2 s
later.

Acceptance checks:
  - with chop on the arm-drop pause runs below chop_max_speed (25 m/s); chop_max_speed 12 or chop_enable false = 7e
  - at speed the pause is the same STANDBY hand-back as below 12 m/s; the re-entry starts at the wheel (no step), panda
    takes every frame, byte 3 never 0xC1
  - SettleGate: after a pause / rearm hold, no re-engage until |rate| < settle_rate and |tq| < settle_tq held settle_s;
    a wheel already quiet re-engages at once; settle_enable false = today
  - chop_max_speed / settle_* never select the acg chain"""
import pytest

from opendbc.car import DT_CTRL
from opendbc.car.honda.angle_cap_guard import FORK_DEFAULTS, TuneFile, has_acg_keys, parse_fork_config
from opendbc.car.honda.meps import v15 as V
from opendbc.car.honda.tests.test_eps_chop_recovery import _calm, _arm, _car, _pauses, _run
from opendbc.car.honda.tests.test_eps_rearm_tele import _write
from opendbc.car.honda.tests.test_eps_torque_mult import drive, target_deg
from opendbc.car.honda.tests.test_eps_v14_nostall import logs
from opendbc.car.honda.tests.test_eps_v15_fork import _Cap

CFG = dict(FORK_DEFAULTS)
OFF = dict(FORK_DEFAULTS, chop_enable=False)
MS = 1_000_000


# --- settings ---

def test_defaults_parse_and_chain_selection(tmp_path):
  assert CFG["chop_max_speed"] == 25.0
  assert CFG["settle_enable"] and (CFG["settle_rate"], CFG["settle_tq"], CFG["settle_s"]) == (120.0, 60.0, 0.2)
  c = parse_fork_config({"chop_max_speed": 99, "settle_rate": 1, "settle_tq": 9999, "settle_s": 5})
  assert (c["chop_max_speed"], c["settle_rate"], c["settle_tq"], c["settle_s"]) == (40.0, 5.0, 500.0, 2.0)
  for bad in ({"settle_enable": 1}, {"chop_max_speed": "25"}, {"settle_rate": float("nan")}, {"settle_s": True}):
    with pytest.raises(ValueError):
      parse_fork_config(bad)
  keys = {"chop_max_speed": 12, "settle_enable": False, "settle_rate": 90, "settle_tq": 50, "settle_s": 0.3}
  assert not has_acg_keys(keys)
  p = tmp_path / "t2f_tune.json"
  _write(p, keys)
  tf = TuneFile(str(p))
  assert tf.present and not tf.loaded and tf.fork["chop_max_speed"] == 12.0 and tf.fork["settle_enable"] is False
  log = V.AcgLog()
  log.config(tf)
  text = "\n".join(log.logs)
  assert "legacy chain" in text and "max speed 12 m/s, settle 0 (|rate| < 90 deg/s and |tq| < 50 for 0.3 s)" in text


def test_max_speed_follows_chop_enable():
  assert V.ChopRecovery.max_speed(CFG) == 25.0
  assert V.ChopRecovery.max_speed(OFF) == V.ARM_DROP_MAX_SPEED == 12.0
  assert V.ChopRecovery.max_speed(dict(CFG, chop_max_speed=12.0)) == 12.0


# --- ArmDrop speed gate ---

def _trip(v, max_speed):
  a = V.ArmDrop()
  a.step([_arm(0), _arm(4 * MS), _arm(8 * MS)], True, True, v, -16.0, fresh=True, max_speed=max_speed)
  return a.drops


def test_arm_drop_speed_gate():
  assert _trip(18.5, 25.0) == 1                       # 7e 374 s: now paused
  assert _trip(18.5, 12.0) == 0                       # today
  assert _trip(11.9, 12.0) == 1
  assert _trip(25.0, 25.0) == 0 and _trip(24.9, 25.0) == 1
  assert _trip(18.5, V.ARM_DROP_MAX_SPEED) == 0       # the default argument = today's gate


# --- SettleGate unit ---

def _gate(seq, cfg=CFG):
  """seq: [(blocked, source, rate, tq)] -> per frame held"""
  g = V.SettleGate()
  return g, [g.step(cfg, r, b, s, 0.0, 4.0, tq) for b, s, r, tq in seq]


def test_settle_quiet_wheel_reengages_at_once():
  g, held = _gate([(True, "chop", 10.0, 5.0)] * 100 + [(False, "", 10.0, 5.0)] * 10)
  assert not any(held) and g.holds == 0 and not g.logs


def test_settle_fast_wheel_holds_until_quiet_for_settle_s():
  seq = [(True, "chop", 200.0, 110.0)] * 100 + [(False, "", 250.0, 110.0)] * 30 + [(False, "", 20.0, 10.0)] * 40
  g, held = _gate(seq)
  n = sum(held)
  assert held[100] and not held[-1]
  assert n == 30 + 19                                 # 0.2 s quiet (20 frames, the 20th releases)
  assert "EPS settle hold on #1: after the chop, wheel rate 250 deg/s, tq 110" in g.logs[0]
  assert "EPS settle hold off: 0.49 s after the chop, peak wheel rate 250 deg/s" in g.logs[-1], g.logs


def test_settle_torque_alone_holds():
  seq = [(True, "chop", 0.0, 0.0)] * 50 + [(False, "", 30.0, 118.0)] * 10 + [(False, "", 30.0, 10.0)] * 30
  g, held = _gate(seq)
  assert sum(held) == 10 + 19                         # 7e 850.7 s: rate 65, tq 118 -> held on the torque


def test_settle_counts_quiet_through_the_pause():
  # the wheel went quiet 0.1 s before the pause ended: 0.1 s more after it
  seq = [(True, "rearm", 200.0, 0.0)] * 40 + [(True, "rearm", 10.0, 0.0)] * 10 + [(False, "", 10.0, 0.0)] * 20
  g, held = _gate(seq)
  assert sum(held) == 9 and "after the rearm" in g.logs[0]


def test_settle_off_and_re_block():
  _, held = _gate([(True, "chop", 300.0, 120.0)] * 10 + [(False, "", 300.0, 120.0)] * 10, dict(CFG, settle_enable=False))
  assert not any(held)
  g, held = _gate([(True, "chop", 300.0, 0.0)] * 10 + [(False, "", 300.0, 0.0)] * 5 + [(True, "rearm", 300.0, 0.0)] * 5 +
                  [(False, "", 300.0, 0.0)] * 3)
  assert held[10:15] == [True] * 5 and held[15:20] == [False] * 5 and all(held[20:])
  assert "(rearm again)" in "\n".join(g.logs) and "after the rearm" in g.logs[-1]


# --- the car path at speed ---

def _first_drive_after_pause(frames, wheel):
  seen_pause = False
  for i, f in enumerate(frames):
    if not drive(f):
      seen_pause = True
    elif seen_pause:
      return i, target_deg(f)
  return None, None


@pytest.mark.parametrize("cfg,paused", [(None, True), ({"chop_max_speed": 12}, False), ({"chop_enable": False}, False)])
def test_car_pause_at_18_5_mps(tmp_path, caplog, cfg, paused):
  car = _car(tmp_path, cfg)
  car.v = 18.5
  _run(car, 200, 10.0)
  assert car.wheel == pytest.approx(10.0)
  with _Cap(caplog):
    frames = _run(car, 6, 10.0, arm=True)
    frames += _run(car, 300, 10.0, arm=False)
  text = logs(caplog)
  if not paused:
    assert all(drive(f) for f in frames) and "EPS arm drop #" not in text
    return
  assert "EPS arm drop #1" in text and "v_ego 18.5 m/s" in text
  p = _pauses(frames)
  assert len(p) == 1 and p[0] == pytest.approx(100, abs=3), p
  i, first = _first_drive_after_pause(frames, car.wheel)
  assert first == pytest.approx(10.0, abs=0.2)        # re-entry at the wheel: no step at speed
  tg = [target_deg(f) for f in frames[i:i + 60]]
  assert max(abs(b - a) for a, b in zip(tg, tg[1:])) < 0.5 and drive(frames[-1])


def test_car_settle_after_pause_holds_through_a_fast_wheel(tmp_path, caplog):
  car = _car(tmp_path)
  _run(car, 150, 10.0)
  with _Cap(caplog):
    frames = _run(car, 4, 10.0, arm=True)
    car.rate = 250.0                                  # the driver turns the wheel fast through the end of the pause
    frames += _run(car, 140, 10.0, arm=False)
    held_alert = car.ci.CS.v15_handback
    car.rate = 5.0
    frames += _run(car, 60, 10.0, arm=False)
  p = _pauses(frames)
  text = logs(caplog)
  assert len(p) == 1 and p[0] >= 140 + 19 and p[0] <= 140 + 22, p
  assert held_alert == "EPS fault pin chatter: steering paused"   # the pause's alert stays up while it settles
  assert "EPS settle hold on #1: after the chop" in text and "EPS settle hold off" in text and drive(frames[-1])


def test_car_settle_off_reengages_at_pause_end(tmp_path, caplog):
  car = _car(tmp_path, {"settle_enable": False})
  _run(car, 150, 10.0)
  with _Cap(caplog):
    frames = _run(car, 4, 10.0, arm=True)
    car.rate = 250.0
    frames += _run(car, 140, 10.0, arm=False)
  p = _pauses(frames)
  assert p and p[0] == pytest.approx(100, abs=3) and "EPS settle hold" not in logs(caplog)
  assert DT_CTRL == 0.01
