"""Chop recovery (2026-12-15, T2F Accord V15-CHOPSRC, meps/v15.ChopRecovery): what follows an arm-drop (P64 fault-pin
chatter) pause. Route 7d: 10 arm drops, 3 of them "re-tripped 0.01 s after the pause".

Acceptance checks:
  - the 3 instant re-trips were ArmDrop's window holding the tail of the first burst for the whole pause: with the fresh
    window the first steering frame after a pause does not re-trip on it (chop_enable false reproduces the re-trip)
  - ramp-in: the first engagement after a pause has its trajectory rate limit at most chop_ramp_start_frac of normal,
    rising linearly to full over chop_ramp_s, starting at the measured wheel
  - escalation: a trip within 2 s of the pause's end pauses 2 s, then 3 s (cap); 5 s without a trip -> 1 s again
  - chop_* keys never select the acg chain; {"chop_enable": false} = 7d's behaviour; panda takes every frame, byte 3 never
    0xC1"""
import pytest

from opendbc.car import DT_CTRL
from opendbc.car.honda.angle_cap_guard import FORK_DEFAULTS, TuneFile, has_acg_keys, parse_fork_config
from opendbc.car.honda.honda_meps_angle_mode import AngleModeSender
from opendbc.car.honda.meps import v15 as V
from opendbc.car.honda.tests.test_eps_rearm_tele import _write, make
from opendbc.car.honda.tests.test_eps_torque_mult import drive
from opendbc.car.honda.tests.test_eps_v14_nostall import logs
from opendbc.car.honda.tests.test_eps_v15_fork import ALLOWED_DRIVE, ALLOWED_STANDBY, _Cap

CFG = dict(FORK_DEFAULTS)
OFF = dict(FORK_DEFAULTS, chop_enable=False)
MS = 1_000_000


# --- settings ---

def test_chop_defaults_parse_and_chain_selection(tmp_path):
  assert CFG["chop_enable"] and CFG["chop_fresh_window"] and CFG["chop_ramp_enable"] and CFG["chop_escalate_enable"]
  assert CFG["chop_ramp_s"] == 0.5 and CFG["chop_ramp_start_frac"] == 0.3
  assert (CFG["chop_escalate_window_s"], CFG["chop_escalate_factor"], CFG["chop_escalate_max_s"],
          CFG["chop_escalate_reset_s"]) == (2.0, 2.0, 3.0, 5.0)
  c = parse_fork_config({"chop_ramp_s": 9, "chop_ramp_start_frac": 0, "chop_escalate_max_s": 60, "chop_escalate_factor": 0.5})
  assert c["chop_ramp_s"] == 2.0 and c["chop_ramp_start_frac"] == 0.05 and c["chop_escalate_max_s"] == 5.0
  assert c["chop_escalate_factor"] == 1.0
  for bad in ({"chop_enable": 0}, {"chop_ramp_enable": "yes"}, {"chop_ramp_s": "0.5"}, {"chop_escalate_window_s": float("nan")}):
    with pytest.raises(ValueError):
      parse_fork_config(bad)
  every = {k: v for k, v in FORK_DEFAULTS.items() if k.startswith("chop_")}
  assert len(every) == 11 and not has_acg_keys(every)     # + chop_max_speed (2026-12-15 late)
  p = tmp_path / "t2f_tune.json"
  _write(p, dict(every, chop_enable=False))
  tf = TuneFile(str(p))
  assert tf.present and not tf.loaded and tf.fork["chop_enable"] is False      # fork setting applies, legacy chain stays
  log = V.AcgLog()
  log.config(tf)
  text = "\n".join(log.logs)
  assert "EPS chop cfg: gen" in text and "chop off" in text and "legacy chain" in text


# --- ArmDrop window ---

def _arm(t):
  return (t, bytes(7) + bytes([0x18]))


def _calm(t):
  return (t, bytes(7) + bytes([0x10]))


def _pause_with_tail(fresh):
  """7d 74.56 s: 3 arm frames trip it, 5 more arrive in the next 25 ms (after the trip cleared the window), then the
  pin is quiet for the whole pause. Returns (ArmDrop, re-tripped on the first steering frame after the pause)."""
  a = V.ArmDrop()
  t = 0
  a.step([_arm(t), _arm(t + 4 * MS), _arm(t + 8 * MS)], True, True, 3.0, 130.0, fresh=fresh)
  assert a.drops == 1
  a.step([_arm(10 * MS), _arm(14 * MS), _arm(18 * MS), _arm(22 * MS), _arm(26 * MS)], True, False, 3.0, 130.0, fresh=fresh)
  t = 30 * MS
  while a.dropping:
    a.step([_calm(t), _calm(t + 4 * MS)], True, False, 3.0, 40.0, fresh=fresh)
    t += 10 * MS
  a.step([_calm(t)], True, True, 3.6, 37.3, fresh=fresh)        # the first steering frame after the pause
  return a, a.drops == 2


def test_arm_window_tail_retrips_today_but_not_with_the_fresh_window():
  a, retrip = _pause_with_tail(False)
  assert retrip, "today's rule should reproduce 7d's instant re-trip"
  b, retrip = _pause_with_tail(True)
  assert not retrip and b.stale_skips == 1
  assert any("EPS arm drop skipped #1" in m and "stale burst" in m for m in b.logs)
  # real chatter after the pause still trips at once with the fresh window
  t = b.now_ns
  assert b.step([_arm(t + 2 * MS), _arm(t + 6 * MS), _arm(t + 9 * MS)], True, True, 3.6, 37.3, fresh=True) and b.drops == 2


def test_arm_drop_length_follows_drop_s():
  a = V.ArmDrop()
  a.step([_arm(0), _arm(4 * MS), _arm(8 * MS)], True, True, 3.0, 100.0, drop_s=2.0, fresh=True)
  n = 1
  while a.step([], True, True, 3.0, 100.0, fresh=True):
    n += 1
  assert n == round(2.0 / DT_CTRL) and "request dropped 2.0 s" in a.logs[0]


# --- ChopRecovery unit ---

class Sim:
  """ArmDrop + ChopRecovery frame by frame, trips on demand."""
  def __init__(self, cfg=CFG):
    self.cfg, self.a, self.c = cfg, V.ArmDrop(), V.ChopRecovery()
    self.t, self.pauses, self.logs = 0, [], []
    self.cur = 0

  def frame(self, arm=False, steering=True):
    batch = [_arm(self.t + k * 3 * MS) if arm else _calm(self.t + k * 3 * MS) for k in range(3)]
    d = self.a.step(batch, True, steering and not self.a.dropping, 3.0, 90.0, drop_s=self.c.drop_s(self.cfg),
                    fresh=self.c.fresh(self.cfg))
    self.c.after(self.cfg, d, self.a.drops, 90.0, 3.0)
    if d:
      self.cur += 1
    elif self.cur:
      self.pauses.append(self.cur * DT_CTRL)
      self.cur = 0
    self.logs += self.a.logs + self.c.logs
    self.a.logs.clear()
    self.c.logs.clear()
    self.t += 10 * MS
    return d

  def run(self, s, arm=False):
    for _ in range(round(s / DT_CTRL)):
      self.frame(arm)

  def trip_and_wait(self):
    self.frame(arm=True)
    assert self.a.dropping
    while self.frame():
      pass


def test_escalation_1_2_3_cap_and_reset():
  s = Sim()
  s.trip_and_wait()
  s.run(0.5)
  s.trip_and_wait()                  # 0.5 s after the pause: 2 s
  s.run(1.9)
  s.trip_and_wait()                  # 1.9 s after: 3 s (cap)
  s.run(0.01)
  s.trip_and_wait()                  # stays at the cap
  s.run(3.0)
  s.trip_and_wait()                  # 3 s after (past the 2 s window, inside the 5 s reset): same level
  s.run(5.0)                         # 5 s quiet: back to 1 s
  s.trip_and_wait()
  assert [round(p, 2) for p in s.pauses] == [1.0, 2.0, 3.0, 3.0, 3.0, 1.0]
  text = "\n".join(s.logs)
  assert "EPS chop escalate #1: trip 0.5" in text and "pause 2.0 s (level 1)" in text
  assert "EPS chop escalate #2" in text and "pause 3.0 s (level 2)" in text and "EPS chop escalate #3" not in text
  assert "EPS chop escalation reset: 5.0 s without a trip, next pause 1.0 s" in text
  assert text.count("EPS chop recovery #") == 6 and "request dropped 3.0 s" in text


def test_escalation_window_edge_and_off():
  s = Sim()
  s.trip_and_wait()
  s.run(2.05)
  s.trip_and_wait()                  # just outside the 2 s window: no escalation
  assert [round(p, 2) for p in s.pauses] == [1.0, 1.0]
  for cfg in (OFF, dict(CFG, chop_escalate_enable=False)):
    s = Sim(cfg)
    for _ in range(3):
      s.trip_and_wait()
      s.run(0.2)
    assert [round(p, 2) for p in s.pauses] == [1.0, 1.0, 1.0] and "escalate" not in "\n".join(s.logs)


def test_ramp_frac_linear_and_once():
  c = V.ChopRecovery()
  assert c.frac(CFG, 0) == 1.0                                       # no pause yet
  c.after(CFG, True, 1, 0, 0)
  c.after(CFG, False, 1, 0, 0)                                       # pause over: ramp armed
  assert "ramp-in armed: 0.30 -> 1 over 0.50 s" in c.logs[-1]
  assert c.frac(CFG, 0) == pytest.approx(0.3) and c.frac(CFG, 25) == pytest.approx(0.65) and c.frac(CFG, 50) == 1.0
  assert c.frac(OFF, 0) == 1.0 and c.frac(dict(CFG, chop_ramp_enable=False), 0) == 1.0
  for k in range(1, 51):
    c.engaged(CFG, True, k, k < 10, 50.0, 3.0)
  assert not c.ramp_pending and c.frac(CFG, 0) == 1.0
  assert any("EPS chop ramp-in on" in m for m in c.logs) and "bound on 9 frames" in c.logs[-1]


# --- the sender ---

class _Armed(V.ChopRecovery):
  def __init__(self):
    super().__init__()
    self.ramp_pending = True


def _ramp(k):
  return _Armed().frac(CFG, k)


def _traj(chop_frac, v=13.0, n=40, desired=30.0, fast=True):
  s = AngleModeSender()
  s.linear = True
  out = []
  for _ in range(n):
    f = chop_frac(s.active_frames) if callable(chop_frac) else chop_frac
    raw, ok = s.update(True, desired, 0.0, v, True, 0.0, fast_engage=fast, chop_frac=f, effort_fade=False)
    assert ok
    out.append(s.apply_angle)
  return out, s


def test_sender_chop_frac_limits_the_rate_and_starts_at_the_wheel():
  base, _ = _traj(1.0)
  same, _ = _traj(1.0)
  assert base == same
  slow, s = _traj(0.3)
  assert slow[0] < base[0] or base[0] == 0.0
  assert all(a <= b + 1e-9 for a, b in zip(slow, base)) and slow[-1] < base[-1]
  r1, _ = _traj(0.3, n=1)
  assert abs(r1[0]) < 0.5                                             # first frame: at the wheel, no step to the target
  # the real ramp-in (0.3 -> 1 over 0.5 s) at 13 m/s with fast engage binds early, then lets go
  hi, s = _traj(_ramp, n=80)
  assert hi[5] < base[5] and not s.chop_bound
  # low speed, no fast engage: the engage ramp (15 % -> 100 % over 1.5 s) is already tighter, so the ramp-in changes nothing
  lo, _ = _traj(1.0, v=3.0, fast=False, n=80)
  lo_c, s = _traj(_ramp, v=3.0, fast=False, n=80)
  assert lo == lo_c and not s.chop_bound


# --- the car path ---

def _run(car, n, desired, arm=None):
  out = []
  for _ in range(n):
    if arm is not None:
      car.arm = arm
    dat, ok = car.step(True, desired)
    assert ok, dat.hex()
    assert dat[3] in (ALLOWED_DRIVE if drive(dat) else ALLOWED_STANDBY) and dat[3] != 0xC1, dat.hex()
    car.wheel = car.wheel + max(-1.0, min(1.0, desired - car.wheel)) if drive(dat) else car.wheel
    out.append(dat)
  return out


def _car(tmp_path, cfg=None):
  car = make(tmp_path, cfg)
  car.flags = dict(stuck_backoff=False)               # arm drop on (the default)
  car.configure()
  return car


def _pauses(frames):
  out, cur = [], 0
  for f in frames:
    if not drive(f):
      cur += 1
    elif cur:
      out.append(cur)
      cur = 0
  return out


@pytest.mark.parametrize("chop", [True, False])
def test_car_tail_burst_no_instant_retrip(tmp_path, caplog, chop):
  car = _car(tmp_path, None if chop else {"chop_enable": False})
  _run(car, 150, 10.0)
  with _Cap(caplog):
    frames = _run(car, 12, 10.0, arm=True)             # chatter: trips after 3 frames, the rest is the burst's tail
    frames += _run(car, 300, 10.0, arm=False)
  text = logs(caplog)
  assert "EPS arm drop #1" in text
  if chop:
    assert car.ci.CC.arm_drop.drops == 1 and "EPS arm drop skipped #1" in text
    assert "EPS chop recovery #1: pause 1.0 s over" in text and "EPS chop ramp-in on" in text
    assert "EPS chop ramp-in done" in text
    assert drive(frames[-1]) and _pauses(frames)[0] == pytest.approx(100, abs=3)
  else:
    assert car.ci.CC.arm_drop.drops == 2 and "EPS chop" not in text.replace("EPS chop cfg", "")   # 7d: instant re-trip


def test_car_repeat_trip_escalates_to_2s(tmp_path, caplog):
  car = _car(tmp_path)
  _run(car, 150, 10.0)
  with _Cap(caplog):
    frames = _run(car, 4, 10.0, arm=True)
    frames += _run(car, 101, 10.0, arm=False)          # the 1 s pause
    while not drive(frames[-1]):
      frames += _run(car, 1, 10.0)
    frames += _run(car, 30, 10.0)                      # 0.3 s steering, then chatter again
    frames += _run(car, 4, 10.0, arm=True)
    frames += _run(car, 400, 10.0, arm=False)
  p = _pauses(frames)
  assert len(p) == 2 and p[0] == pytest.approx(100, abs=3) and p[1] == pytest.approx(200, abs=3), p
  text = logs(caplog)
  assert "EPS chop escalate #1" in text and "request dropped 2.0 s" in text and drive(frames[-1])
