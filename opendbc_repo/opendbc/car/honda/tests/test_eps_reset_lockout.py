"""T2F Accord build 0x15 reset lockout (meps/reset_watch.py, meps/dwell_limit.py, eps_fault_text):

Stage 0: the 0x6A2 / 0x6A4 fields, the reset detector (0x6A2 gap > 60 ms, then COUNTER 1), no steering and the recentering
text while REF_LATCHED is 0. Stage 1: the dwell-limited effort ceiling only shrinks |target - wheel|, keeps its sign,
waits DWELL_FREE_S, reaches CEILING_DEG by DWELL_FULL_S, decays after RELEASE_S, passes panda on every frame, is off with
the flag, and exists only on the declared T2F Accord."""
import math
import os
import random
import tempfile
from types import SimpleNamespace

import pytest

from opendbc.car import DT_CTRL
from opendbc.car.honda.eps_fault_text import RECENTER_TEXT, FaultTextPublisher, describe, read_fault_text
from opendbc.car.honda.meps import dwell_limit as D
from opendbc.car.honda.meps.dwell_limit import DwellLimiter, dwell_limit_car
from opendbc.car.honda.meps.linear_angle import SEND_FRAMES
from opendbc.car.honda.meps.reset_watch import RESET_GAP_NS, ResetDetector, decode_6a2
from opendbc.car.honda.modified_eps import ModifiedEpsSettings
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_cal_status import honda_checksum, v4
from opendbc.car.honda.tests.test_rdx_angle_mode import Car, LIN, STATUS, rdx, request

MS = 1_000_000


def lin_frame(lin_deg, pub_deg, counter, loop=1, ref_latched=1, integrator=0):
  b = bytearray(8)
  b[0:2] = (int(round(-10 * lin_deg)) & 0xFFFF).to_bytes(2, "big")
  b[2:4] = (int(round(-10 * pub_deg)) & 0xFFFF).to_bytes(2, "big")
  b[4:6] = (integrator & 0xFFFF).to_bytes(2, "big")
  b[6] = loop | (ref_latched << 1)
  b[7] = (counter & 3) << 4
  b[7] |= honda_checksum(bytes(b), LIN)
  return bytes(b)


# --- Stage 0: decode ---

def test_decode_6a2_byte_layout():
  d = decode_6a2(lin_frame(-58.2, 43.6, 2, loop=1, ref_latched=0, integrator=-1234))
  assert d["linear_angle"] == pytest.approx(-58.2) and d["published_angle"] == pytest.approx(43.6)
  assert d["integrator"] == -1234 and d["loop_running"] and not d["ref_latched"] and d["counter"] == 2
  # route 0000003f's first frame after reset 1: all zero but the counter (1) and its checksum
  d = decode_6a2(bytes([0, 0, 0, 0, 0, 0, 0, 0x10 | honda_checksum(bytes(7) + b"\x10", LIN)]))
  assert d["counter"] == 1 and not d["ref_latched"] and d["linear_angle"] == 0.0


class Watch(Car):
  """The Accord harness, with a scriptable 0x6A2 (gap, counter restart, REF_LATCHED) and the loop gain in 0x6A4."""
  def __init__(self, ci, **kw):
    super().__init__(ci, **kw)
    self.counter, self.drop, self.gain = 0, 0, 15

  def frames(self):
    out = []
    if self.k % 2 == 0:
      out.append((STATUS, v4(build=self.build, counter=(self.k // 2) % 4, gain=self.gain), self.bus.pt))
    if self.drop > 0:
      self.drop -= 1
      return out
    self.counter = (self.counter + 1) % 4
    out.append((LIN, lin_frame(self.wheel, self.wheel if not self.ref_latched else 0.97 * self.wheel, self.counter,
                               ref_latched=self.ref_latched, integrator=77), self.bus.pt))
    return out

  def reboot(self, gap_frames=10):
    """The EPS resets: 0x6A2 silent for gap_frames, then COUNTER restarts at 1 with the reference unlatched."""
    self.drop, self.counter, self.ref_latched, self.gain = gap_frames, 0, 0, 0


def test_fields_and_loop_gain_on_the_accord():
  car = Watch(accord(), wheel=12.0)
  for _ in range(10):
    car.step(False, 0.)
  w = car.ci.CS.eps_reset_watch
  assert w.active and w.ref_latched and w.loop_running and w.integrator == 77 and w.loop_gain == 15
  assert w.linear_angle_deg == pytest.approx(12.0, abs=0.05) and w.reset_count == 0


def test_not_decoded_on_another_build():
  car = Watch(accord(), build=0x16)
  for _ in range(10):
    car.step(False, 0.)
  assert not car.ci.CS.eps_reset_watch.active and car.ci.CS.eps_reset_watch.ref_latched is None


# --- Stage 0: the reset detector ---

def frames_at(det, t_ns, counters):
  hits = 0
  for i, c in enumerate(counters):
    hits += det.update(t_ns + i * 10 * MS, c)
  return hits


def test_detector_route_3f_gaps_and_counter_1():
  det = ResetDetector()
  t = 0
  assert frames_at(det, t, [0, 1, 2, 3] * 25) == 0                          # 10 ms spacing, normal counter
  for gap_ms in (109.8, 111.2, 107.8):                                       # the three route-3f resets
    t = det.last_ns + int(gap_ms * MS)
    assert det.update(t, 1)
    frames_at(det, t + 10 * MS, [2, 3, 0, 1])
  assert det.count == 3


@pytest.mark.parametrize("gap_ms,counter,counts", [
  (110., 1, True), (100.3, 1, True), (61., 1, True),
  (110., 2, False), (110., 0, False),         # a dropout without a reboot: the counter carries on
  (50., 1, False), (20., 1, False),           # within 60 ms
])
def test_detector_needs_gap_and_counter(gap_ms, counter, counts):
  det = ResetDetector()
  frames_at(det, 0, [0, 1, 2, 3, 0])
  assert det.update(det.last_ns + int(gap_ms * MS), counter) == counts
  assert RESET_GAP_NS == 60 * MS


def test_reset_on_the_accord_counts_faults_and_never_steers():
  car = Watch(accord(), v=8.6, wheel=40.0)
  for _ in range(30):
    _, dat, ok, _ = car.step(True, 40.)
  assert ok and request(dat)
  car.reboot()
  steered = []
  for _ in range(60):
    cs, dat, ok, _ = car.step(True, 40.)
    assert ok
    steered.append(request(dat))
  w = car.ci.CS.eps_reset_watch
  assert w.reset_count == 1 and w.ref_latched is False and w.loop_gain == 0
  assert cs.steerFaultTemporary and car.ci.CS.linear_angle.fault_reason == "linear_angle_not_aligned"
  # the request drops within SEND_FRAMES of the last 0x6A2 (linear_angle), and stays off from the first unlatched frame on
  assert not any(steered[SEND_FRAMES:]) and not any(steered[10:])   # no lateral while unlatched (steerFaultTemporary path)
  car.ref_latched, car.gain = 1, 15                   # the driver straightened the wheel: re-latch, steering resumes
  car.wheel = 2.0
  for _ in range(40):
    cs, dat, ok, _ = car.step(True, 2.)
  assert not cs.steerFaultTemporary and w.reset_count == 1


def test_counter_continues_after_a_dropout_is_not_a_reset():
  car = Watch(accord(), wheel=3.0)
  for _ in range(10):
    car.step(False, 0.)
  car.drop = 10                                       # 110 ms gap, counter carries on (no reboot)
  for _ in range(20):
    car.step(False, 0.)
  assert car.ci.CS.eps_reset_watch.reset_count == 0


def test_late_card_update_with_several_frames_is_not_a_reset():
  # card falls 80 ms behind: one update brings eight 0x6A2 frames at their own CAN times, the first with COUNTER 1
  car = Watch(accord(), wheel=3.0)
  while car.counter != 0:
    car.step(False, 0.)
  entries = []
  for _ in range(8):
    car.k += 1
    car.t += 10_000_000
    entries.append((car.t, car.frames()))
  assert entries[0][1][-1][0] == LIN and decode_6a2(entries[0][1][-1][1])["counter"] == 1
  car.ci.update(entries)
  assert car.ci.CS.eps_reset_watch.reset_count == 0
  car.reboot()
  for _ in range(15):
    car.step(False, 0.)
  assert car.ci.CS.eps_reset_watch.reset_count == 1


# --- Stage 0: the text ---

def status(fault):
  return SimpleNamespace(enabled=True, fault=fault, build_id=0x15)


@pytest.mark.parametrize("interlock", ["", "inactive_mode", "loop_not_running (STALE)", "angle_fault (JUMP)"])
def test_recenter_text_wins_over_what_an_unlatched_reference_explains(interlock):
  la = SimpleNamespace(enabled=True, fault_reason="linear_angle_not_aligned")
  with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "fault")
    FaultTextPublisher(path, clock=lambda: 0.0).update(status(interlock), la)
    assert read_fault_text(path, os.stat(path).st_mtime) == RECENTER_TEXT == "EPS needs recentering: straighten the wheel"


@pytest.mark.parametrize("interlock", ["lost", "no_status", "unknown_build"])
def test_root_cause_interlock_faults_still_win(interlock):
  la = SimpleNamespace(enabled=True, fault_reason="linear_angle_not_aligned")
  with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "fault")
    FaultTextPublisher(path, clock=lambda: 0.0).update(status(interlock), la)
    assert read_fault_text(path, os.stat(path).st_mtime) == describe(interlock, 0x15) != RECENTER_TEXT


# --- Stage 1: the dwell limiter ---

def run(lim, efforts, wheel=45.0):
  return [lim.apply(wheel + e, wheel) - wheel for e in efforts]


def test_no_limit_before_dwell_free_then_full_ceiling():
  lim = DwellLimiter()
  n_free = int(round(D.DWELL_FREE_S / DT_CTRL))
  out = run(lim, [30.0] * (n_free - 1))
  assert out == pytest.approx([30.0] * (n_free - 1)) and not math.isfinite(lim.ceiling)
  out = run(lim, [30.0] * int(round((D.DWELL_FULL_S - D.DWELL_FREE_S) / DT_CTRL) + 2))
  assert all(b <= a + 1e-9 for a, b in zip(out, out[1:], strict=False))          # tapers down monotonically
  assert out[-1] == pytest.approx(D.CEILING_DEG)


def test_never_raises_and_keeps_the_sign():
  rng = random.Random(7)
  lim = DwellLimiter()
  for _ in range(5000):
    wheel = rng.uniform(-120, 120)
    target = wheel + rng.choice((1, -1)) * rng.uniform(0, 60) * (rng.random() < 0.8)
    out = lim.apply(target, wheel)
    e_in, e_out = target - wheel, out - wheel
    assert abs(e_out) <= abs(e_in) + 1e-9
    assert e_out == 0.0 or math.copysign(1, e_out) == math.copysign(1, e_in)
    assert abs(e_out) >= min(abs(e_in), D.CEILING_DEG) - 1e-9                    # never below the ceiling


def test_small_angle_or_small_effort_never_limits():
  lim = DwellLimiter()
  assert run(lim, [40.0] * 300, wheel=D.TRIGGER_ANGLE_DEG - 0.5) == pytest.approx([40.0] * 300)
  assert run(lim, [D.TRIGGER_EFFORT_DEG - 0.5] * 300, wheel=80.0) == pytest.approx([D.TRIGGER_EFFORT_DEG - 0.5] * 300)
  assert lim.acc_s == 0.0


def test_release_then_decay():
  lim = DwellLimiter()
  run(lim, [30.0] * int(round(1.0 / DT_CTRL)))
  acc = lim.acc_s
  assert lim.ceiling == pytest.approx(D.CEILING_DEG)
  n_rel = int(round(D.RELEASE_S / DT_CTRL))
  run(lim, [0.0] * (n_rel - 1))
  assert lim.acc_s == pytest.approx(acc)                                       # held through RELEASE_S
  run(lim, [0.0] * int(round(acc / DT_CTRL)) + [0.0] * (n_rel + 5))
  assert lim.acc_s == 0.0 and not math.isfinite(lim.ceiling)
  assert run(lim, [30.0])[0] == pytest.approx(30.0)                              # full authority again


def test_decaying_ceiling_rises_back_smoothly():
  lim = DwellLimiter()
  run(lim, [30.0] * 70)
  ceilings = []
  for _ in range(int(round((D.RELEASE_S + 0.6) / DT_CTRL))):
    ceilings.append(lim.step(0.0, 45.0))
  finite = [c for c in ceilings if math.isfinite(c)]
  assert finite and all(b >= a - 1e-9 for a, b in zip(finite, finite[1:], strict=False))
  assert not math.isfinite(ceilings[-1])


# --- Stage 1: in the sender, through panda ---

def stalled(car, plan, frames, wheel):
  """The EPS stalled at `wheel` (anti-stall): openpilot keeps asking for `plan`."""
  efforts = []
  for _ in range(frames):
    car.wheel = wheel
    _, dat, ok, target = car.step(True, plan)
    assert ok, target
    efforts.append(target - wheel if request(dat) else 0.0)
  return efforts


def test_sender_bounds_a_stalled_large_angle_effort_and_passes_panda():
  car = Car(accord(), v=3.0, wheel=45.0)
  efforts = stalled(car, 120.0, 300, 45.0)
  assert max(efforts) > 3 * D.CEILING_DEG                                      # the plan runs ahead first
  assert efforts[-1] == pytest.approx(D.CEILING_DEG, abs=0.15)                 # then the ceiling holds it
  assert all(e >= 0 for e in efforts)                                          # never reversed


def test_flag_off_keeps_the_old_command():
  def run_with(on):
    car = Car(accord(), v=3.0, wheel=45.0)
    car.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(dwell_limit=on))
    return stalled(car, 120.0, 300, 45.0)
  on, off = run_with(True), run_with(False)
  assert off[-1] > 3 * D.CEILING_DEG and on[-1] == pytest.approx(D.CEILING_DEG, abs=0.15)
  assert all(abs(a) <= abs(b) + 1e-6 for a, b in zip(on, off, strict=True))      # the limiter only ever takes effort away


def test_ordinary_turn_is_untouched():
  # the wheel follows the target (no stall): the effort never reaches the trigger, so nothing changes
  def run_with(on):
    car = Car(accord(), v=8.0, wheel=0.0)
    car.ci.CC.modified_eps_settings = SimpleNamespace(current=lambda: ModifiedEpsSettings(dwell_limit=on))
    out = []
    for i in range(400):
      _, _, ok, target = car.step(True, 60.0 if i < 250 else 25.0)
      assert ok
      car.wheel = target
      out.append(target)
    return out
  assert run_with(True) == run_with(False)


def test_only_the_declared_t2f_accord_has_it():
  assert dwell_limit_car(accord().CP) and accord().CC.dwell_limiter is not None
  ci = accord()
  assert ci.CC.angle_sender.dwell is ci.CC.dwell_limiter
  assert not dwell_limit_car(accord(angle=False).CP) and accord(angle=False).CC.dwell_limiter is None
  assert rdx().CC.dwell_limiter is None and rdx().CC.angle_sender.dwell is None


def test_decode_6a5_layout():
  """0x6A5 (V11 current status): B0:B1 cap u16, B2:B3 iq_ref s16, B4/B5/B6 s8 high bytes, B7 code | arm<<3 | engage<<4 |
  mixen<<5 | fresh<<6."""
  from opendbc.car.honda.meps.reset_watch import IQ_CLAMP, decode_6a5
  dat = bytes([0x7F, 0xFF]) + (-22016).to_bytes(2, "big", signed=True) + bytes([0xF6, 0x05, 0x80, 0x03 | 0x08 | 0x10 | 0x40])
  d = decode_6a5(dat)
  assert d == dict(cap=32767, iq_ref=-22016, iq_meas_hi=-10, mix_out_hi=5, driver_hi=-128, code=3, arm=True, engage=True,
                   mixen=False, fresh=True)
  assert abs(d["iq_ref"]) >= IQ_CLAMP == 22016
  d = decode_6a5(bytes([0, 0x10, 0x56, 0x00, 0x7F, 0, 0, 0x20]))
  assert d["cap"] == 16 and d["iq_ref"] == 22016 and d["iq_meas_hi"] == 127 and d["code"] == 0 and d["mixen"] and not d["engage"]
