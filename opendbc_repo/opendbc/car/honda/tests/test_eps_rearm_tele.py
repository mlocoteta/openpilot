"""Mat's handoff 2026-12-15 "override re-engage hysteresis + telemetry modes 10/11 alternation" (T2F Accord, V15-CHOPSRC).

Acceptance checks:
  - a status-2 drop with low torque on the wheel (< 90 throughout) still re-engages immediately
  - {"rearm_enable": false} reproduces today's immediate re-engage; a file holding only rearm_* keys logs `legacy chain`
  - a driver-override drop (status 2 or the override release restart with |tq| >= 90 in the 0.1 s before) holds the request
    off until |tq| < 60 for 0.5 s: one hold for a whole burst, no engagement under 0.5 s
  - the 0x6A5 B7 tag alternates 10 / 11 every ~0.25 s (engaged and on STANDBY, the bench case), no `tele select failed`
  - panda takes every 0xE4 frame (byte 3 0xBB on engaged frames included); byte 3 is never 0xC1
Route 7c's replay (1640.4-1641.7 s, 1692.5-1693.7 s) runs offline against the rlogs (reports/2026-12-15-rearm-tele.md)."""
import json
import os

from opendbc.car.honda.angle_cap_guard import FORK_DEFAULTS, AngleCapGuard, TuneFile, has_acg_keys, parse_fork_config
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.meps import v15 as V
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_torque_mult import drive
from opendbc.car.honda.tests.test_eps_v14_nostall import logs
from opendbc.car.honda.tests.test_eps_v15_fork import ALLOWED_DRIVE, ALLOWED_STANDBY, V15Car, _Cap

import pytest

DT = 0.01


# --- settings file ---

def test_fork_defaults_and_parse():
  assert FORK_DEFAULTS["rearm_enable"] is True and FORK_DEFAULTS["rearm_trigger_tq"] == 90.0
  assert FORK_DEFAULTS["rearm_tq"] == 60.0 and FORK_DEFAULTS["rearm_hold_s"] == 0.5
  assert tuple(FORK_DEFAULTS["tele_modes"]) == (10, 11) and FORK_DEFAULTS["tele_period_s"] == 0.25
  c = parse_fork_config({"rearm_tq": 900, "rearm_hold_s": -1, "tele_period_s": 0.01, "tele_modes": [10]})
  assert c["rearm_tq"] == 500.0 and c["rearm_hold_s"] == 0.0 and c["tele_period_s"] == 0.1 and c["tele_modes"] == (10,)
  for bad in ({"rearm_enable": 1}, {"rearm_tq": "60"}, {"tele_modes": [8, 10]}, {"tele_modes": []}, {"tele_modes": 10},
              {"tele_modes": [True]}, {"rearm_hold_s": float("nan")}):
    with pytest.raises(ValueError):
      parse_fork_config(bad)
  assert not has_acg_keys({"rearm_enable": False, "tele_modes": [10]})
  assert has_acg_keys({"cap_deg_low": 3}) and has_acg_keys({"guard_enable": False}) and has_acg_keys({"arm_backoff_enable": False})


def _write(p, obj, n=[0]):
  n[0] += 1
  p.write_text(json.dumps(obj))
  os.utime(p, (1_000_000 + n[0], 1_000_000 + n[0]))     # each write its own mtime (the module reloads on a change)


def test_rearm_only_file_keeps_the_legacy_chain(tmp_path):
  p = tmp_path / "t2f_tune.json"
  _write(p, {"rearm_enable": False, "rearm_hold_s": 1.0, "tele_modes": [10]})
  tf = TuneFile(str(p))
  assert tf.present and not tf.loaded                    # fork settings apply, the effort chain stays legacy
  assert tf.fork["rearm_enable"] is False and tf.fork["tele_modes"] == (10,)
  log = V.AcgLog()
  log.config(tf)
  text = "\n".join(log.logs)
  assert "legacy chain" in text and "in force" not in text
  assert "rearm off" in text and "tele modes [10]" in text
  _write(p, {"rearm_enable": False, "cap_deg_low": 3.0})  # an acg key: now the acg chain
  tf.poll(force=True)
  assert tf.loaded and tf.present
  _write(p, {"rearm_enable": "no"})                      # bad value: whole file rejected, previous config kept
  tf.poll(force=True)
  assert tf.error and tf.loaded and tf.fork["rearm_enable"] is False
  os.remove(p)
  tf.poll(force=True)
  assert not tf.loaded and not tf.present and tf.fork == FORK_DEFAULTS


def test_no_file_means_defaults():
  tf = TuneFile("/nonexistent/t2f_tune.json")
  assert not tf.loaded and not tf.present and tf.fork["rearm_enable"] is True


# --- RearmHold unit ---

def _drop(h, cfg, tqs, reason="EPS status 2"):
  for x in tqs:
    h.observe(x)
  return h.drop(cfg, reason, -70.0, 4.0)


def test_rearm_hold_unit():
  cfg = dict(FORK_DEFAULTS)
  h = V.RearmHold()
  assert not _drop(h, cfg, [80.0] * 20)                              # < 90 throughout: no hold
  assert not _drop(h, cfg, [120.0] * 20, reason="lateral off")       # not an override reason
  assert not _drop(h, cfg, [120.0] * 5 + [10.0] * 10)                # the peak is older than 0.1 s
  assert _drop(h, cfg, [10.0] * 9 + [-95.0])                         # one frame >= 90 in the last 0.1 s
  assert "EPS rearm hold on: reason status2, tq 95" in h.logs[-1]
  held = 0
  for x in [100.0] * 30 + [50.0] * 20 + [70.0] + [30.0] * 60:
    if not h.gate(cfg, x):
      break
    held += 1
  assert held == 30 + 20 + 1 + 49                                    # 0.5 s continuously below 60 after the last 70
  assert "EPS rearm hold off: 1.01 s, peak tq 100, min tq 30" in h.logs[-1], h.logs[-1]
  h2 = V.RearmHold()
  assert _drop(h2, cfg, [130.0] * 10, reason="override release restart")
  assert "reason override" in h2.logs[-1]
  assert not h2.gate(dict(cfg, rearm_enable=False), 130.0)           # switched off mid-hold: released
  assert not V.RearmHold().drop(dict(cfg, rearm_enable=False), "EPS status 2", 0, 0)


# --- the car path ---

class RearmCar(V15Car):
  pass


def make(tmp_path, cfg=None, **kw):
  car = RearmCar(accord(), lever=0, v=4.0, eps_mode=10, tele_mode=10, **kw)
  car.flags = dict(arm_drop=False, stuck_backoff=False)
  car.configure()
  p = tmp_path / "t2f_tune.json"
  if cfg is not None:
    _write(p, cfg)
  elif p.exists():
    p.unlink()                                          # no file: the defaults
  g = AngleCapGuard(TuneFile(str(p), clock=lambda: car.t / 1e9))
  car.ci.CC.angle_guard = g
  car.ci.CC.angle_sender.angle_guard = g
  return car


def run(car, n, lat=True, desired=-70.0, tq=0.0, status=0):
  out = []
  for _ in range(n):
    car.tq, car.status = tq, status
    dat, ok = car.step(lat, desired)
    assert ok, dat.hex()
    assert dat[3] in (ALLOWED_DRIVE if drive(dat) else ALLOWED_STANDBY) and dat[3] != 0xC1, dat.hex()
    car.wheel = desired if drive(dat) else car.wheel
    out.append(dat)
  return out


def burst(car, tq_hold, n=3):
  """Route 7c's flicker: the driver holds the wheel (tq 100-140): the EPS goes to status 2 (STANDBY) for a few frames,
  back to 0 ~40 ms later, and again 0.2 s after every re-engage while the torque stays up. Returns (frames, statuses)."""
  frames = []
  since = 0
  for i in range(n * 30):
    eng = bool(frames) and drive(frames[-1])
    since = since + 1 if eng else 0
    st = 2 if (since >= 20 or (i % 30) < 3 and i < 3) else 0
    frames += run(car, 1, tq=tq_hold, status=st)
  return frames


def engagements(frames):
  out, cur = [], None
  for i, f in enumerate(frames):
    if drive(f) and cur is None:
      cur = i
    elif not drive(f) and cur is not None:
      out.append(i - cur); cur = None
  if cur is not None:
    out.append(len(frames) - cur)
  return out


def test_status2_low_torque_reengages_immediately(tmp_path, caplog):
  for cfg in (None, {"rearm_enable": False}):
    car = make(tmp_path, cfg)
    run(car, 100, tq=20.0)
    with _Cap(caplog):
      a = run(car, 4, tq=60.0, status=2)              # < 90 throughout
      b = run(car, 3, tq=60.0)
    assert not any(drive(f) for f in a)
    assert drive(b[0])                                # the first frame with an OK status steers again
    assert car.ci.CC.rearm.holds == 0
  assert "EPS rearm hold on" not in logs(caplog)


def test_rearm_enable_false_reproduces_the_immediate_reengage_with_torque(tmp_path):
  def go(cfg):
    car = make(tmp_path, cfg)
    run(car, 100, tq=0.0)
    run(car, 4, tq=120.0, status=2)                   # 40 ms in STANDBY with the driver pushing
    return [drive(f) for f in run(car, 60, tq=110.0)], car
  off, car_off = go({"rearm_enable": False})
  assert off[0] and all(off)                          # re-engaged on the very next frame (route 7c's 40 ms), torque or not
  assert car_off.ci.CC.rearm.holds == 0
  on, car_on = go(None)                               # no file: hysteresis on by default
  assert not any(on) and car_on.ci.CC.rearm.holding


def test_override_burst_becomes_one_hold(tmp_path, caplog):
  car = make(tmp_path)
  run(car, 100, tq=0.0)
  with _Cap(caplog):
    held = burst(car, 120.0, n=4)                    # 1.2 s of the driver at 120
    rel = run(car, 30, tq=40.0)                       # hands relaxing: 0.3 s below 60, not yet 0.5 s
    back = run(car, 40, tq=10.0)
  assert sum(drive(f) for f in held) == 0             # no re-engage while the wheel is pressed
  assert not any(drive(f) for f in rel)
  first = next(i for i, f in enumerate(back) if drive(f))
  assert first == 20 - 1 or first == 20                # 0.5 s after the torque dropped below 60
  assert all(drive(f) for f in back[first:])
  text = logs(caplog)
  assert car.ci.CC.rearm.holds == 1 and text.count("EPS rearm hold on") == 1
  assert "EPS rearm hold on: reason status2, tq 120" in text and "EPS rearm hold off:" in text and "peak tq 120" in text
  assert "EPS disengage #" in text and "EPS status 2" in text


def test_override_burst_without_hysteresis_flickers(tmp_path):
  car = make(tmp_path, {"rearm_enable": False})
  run(car, 100, tq=0.0)
  held = burst(car, 120.0, n=4)
  eng = engagements(held)
  assert len(eng) >= 3 and all(e < 50 for e in eng[:-1])   # today's 0.2 s engagements


def test_override_release_restart_with_torque_holds(tmp_path, caplog):
  car = make(tmp_path)
  run(car, 150, desired=20.0, tq=0.0)
  car.pressed = True
  for _ in range(50):
    car.tq = 150.0
    dat, ok = car.step(True, 20.0)
    assert ok
    car.wheel = 0.0
  with _Cap(caplog):
    car.pressed = False
    rel = run(car, 30, desired=20.0, tq=95.0)          # released, still 95 on the wheel: hold
    back = run(car, 80, desired=20.0, tq=0.0)
  assert not any(drive(f) for f in rel)
  assert any(drive(f) for f in back) and not any(drive(f) for f in back[:49])
  text = logs(caplog)
  assert "EPS override release" in text and "EPS rearm hold on: reason override" in text


def test_engage_summary_counts_holds_and_short_engagements(tmp_path, caplog):
  car = make(tmp_path, {"rearm_enable": False})
  run(car, 100, tq=0.0)
  with _Cap(caplog):
    burst(car, 120.0, n=3)
    run(car, 3000, tq=0.0)
  text = logs(caplog)
  assert "EPS engage summary:" in text and "rearm holds 0" in text and "short engagements (<0.5 s) " in text
  assert car.ci.CC.engage_log.short >= 2


# --- telemetry 10 / 11 alternation ---

def _tags(car, frames_fn):
  """Run and record the EPS's mode (what the B7 tag shows) each frame."""
  modes = []
  for _ in range(frames_fn[0]):
    run(car, 1, lat=frames_fn[1], desired=frames_fn[2])
    modes.append(car.eps_mode)
  return modes


def _switches(modes):
  return [i for i in range(1, len(modes)) if modes[i] != modes[i - 1]]


@pytest.mark.parametrize("lat", [True, False], ids=["engaged", "standby_bench"])
def test_tag_alternates_10_11_every_quarter_second(tmp_path, caplog, lat):
  car = make(tmp_path)
  with _Cap(caplog):
    frames = []
    modes = []
    for _ in range(300):
      frames += run(car, 1, lat=lat, desired=2.0)
      modes.append(car.eps_mode)
  sw = _switches(modes[20:])
  assert len(sw) >= 10
  gaps = [b - a for a, b in zip(sw, sw[1:])]
  assert all(24 <= g <= 26 for g in gaps), gaps        # ~0.25 s per mode
  assert set(modes[30:]) == {10, 11}
  sel = [f for f in frames if f[3] != 0]
  assert {f[3] for f in sel} <= {0xBA, 0xBB} and 0xC1 not in {f[3] for f in frames}
  assert len(sel) <= 300 / 25 + 2                     # one select per slot, no resends
  if lat:
    assert any(drive(f) and f[3] == 0xBB for f in frames)    # 0xBB on engaged frames, panda took them (run asserts)
  else:
    assert any(not drive(f) and f[3] == 0xBB for f in frames)
  text = logs(caplog)
  assert "tele select failed" not in text
  assert "EPS tele cycle config: modes [10, 11] every 0.25 s (drive mode 10" in text
  assert "EPS tele cycle: mode 11 confirmed by the B7 tag" in text


def test_single_mode_file_reproduces_7c(tmp_path):
  car = make(tmp_path, {"tele_modes": [10]}, )
  car.eps_mode = 0
  frames = run(car, 200, lat=True, desired=2.0)
  assert [f[3] for f in frames if f[3]] == [0xBA] and car.eps_mode == 10


def test_select_failed_after_one_resend_when_the_tag_never_follows(tmp_path, caplog):
  car = make(tmp_path)
  car.eps_mode = 10
  # an EPS that ignores the selector: the tag stays 10
  orig = RearmCar.step

  def deaf(self, lat, desired):
    m = self.eps_mode
    dat, ok = orig(self, lat, desired)
    self.eps_mode = m
    return dat, ok
  car.step = deaf.__get__(car)
  with _Cap(caplog):
    frames = run(car, 100, lat=True, desired=2.0)
  bb = [i for i, f in enumerate(frames) if f[3] == 0xBB]
  assert len(bb) >= 2 and bb[1] - bb[0] <= 7          # one resend after the 50 ms confirm window
  text = logs(caplog)
  assert "EPS tele select failed #1: mode 11 (CHOP-S) not in the B7 tag after 2 selects" in text, text


def test_tele_mode_other_than_10_11_keeps_teleselect(tmp_path):
  car = RearmCar(accord(), lever=0, v=4.0, eps_mode=0, tele_mode=8)
  frames = run(car, 200, lat=True, desired=2.0)
  assert [f[3] for f in frames if f[3]] == [0xB8] and car.eps_mode == 8


def test_tele_cycle_unit_reset_reselects():
  c = V.TeleCycle()
  b7 = lambda m: 0x10 | (m & 7) | ((m >> 3) & 1) << 7
  tag = 0
  sent = []
  for i in range(100):
    if i == 60:
      tag = 0                                           # EPS reset mid-slot
    s = c.step(True, b7(tag), True)
    if s is not None:
      sent.append((i, s))
      tag = s & 0xF
  assert sent[0] == (0, 0xBA)
  assert any(i == 60 or i == 61 for i, _ in sent)       # re-selected on the next frame
  assert c.fails == 0


# --- mode 11 decode / log ---

def test_mode11_p64_onset_line_and_summary(caplog):
  m = V.Mode10Monitor()
  b7 = 0x10 | 3 | 0x80
  m.frame(bytes([0x20, 0, 0, 0, 0, 0, 0, b7]), 4.0, -90.0)
  m.frame(bytes([0x60, 0x12, 0x34, 0xFF, 0xF0, 0x01, 0x00, b7]), 4.0, -90.0)   # STATUS bit 6 rises
  assert m.logs[-1] == ("EPS P64 onset #1 (mode 11): Vq 4660, rate_fb -16, base 256, engage 1, bridge 1, wheel -90.0 deg, "
                        "v_ego 4.0 m/s")
  m.tick(30.0)
  assert "mode 11 2 frames, P64 1, P66 0, onsets 1, max |Vq| 4660, max |base| 256" in m.logs[-1]
  assert T.tele_byte3(11) == 0xBB
