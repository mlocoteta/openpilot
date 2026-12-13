#!/usr/bin/env python3
"""Build 0x15 EPS reset watch, offline: EPS resets, REF_LATCHED, resets per engaged minute, and the dwell limiter, from rlogs.

  eps_reset_watch.py [--hz F] [--min-speed V] [--fw v11|v12] <rlog> [<rlog> ...]   (segments of one route, in order)

  --hz F          what-if cutoff for the offline low-pass replay (default: the build default, meps/cmd_lowpass.DEFAULT_HZ)
  --min-speed V   what-if torque multiplier speed gate threshold, m/s (default meps/torque_mult.DEFAULT_MIN_SPEED)

Two independent reset counts:
  raw:    the hand decoder (meps/reset_watch.decode_6a2) + ResetDetector on every bus-0 0x6A2 frame at its log time
  parser: the bus-0 CAN replayed through CANParser into EpsResetWatch, the carstate path (one update per can event)
Then REF_LATCHED transitions, engaged time (0xE4 byte 2 == 0x4C DRIVE in sendcan) split by |wheel| >= 20 deg, and an
OPEN-LOOP replay of the dwell limiter (meps/dwell_limit.py) on the sent target and the 0x6A2 wheel angle. Open loop: on a
drive with the limiter on, the sent target is already limited; on one without it, the limiter's effect on the wheel is not
modelled, so the binding times only show when it would have acted. 0x6A3 moff (byte 1 bit 6) onsets are listed with it.

EPS torque multiplier (meps/torque_mult.py): time per code from the sent 0xE4 byte 3 (0xA0 | code) on DRIVE frames, and
the carlog lines ("EPS torque mult config / on / off: reason ...") with the clear reasons and the effort trim. Both are
printed so they can be cross-checked.

Steering command >4 Hz content (meps/cmd_lowpass.py): RMS of the >4 Hz part (4th-order Butterworth high-pass, zero phase)
on latActive frames of
  cmd      carControl.actuators.steeringAngleDeg (controls' command, before the low-pass)
  filtered the command after the low-pass, replayed offline with the car's config from the carlog line
           "EPS cmd lowpass config: on|off, cutoff F Hz" (no line: a build without the low-pass, so = cmd)
  sent     the 0xE4 DRIVE target (what the EPS gets: after the low-pass and the sender's limits)
  wheel    carState.steeringAngleDeg
Two numbers each: "route" high-passes the whole route and keeps the latActive frames (it includes the jumps at each
engage / disengage, where the command snaps between the plan and the wheel), "steady" high-passes each latActive run of
>= 0.15 s on its own (the content while steering).
0x6A5 (EPS firmware V11 current status, src 0 only; meps/reset_watch.decode_6a5): iq_ref (B2:B3 s16) frames at
|iq_ref| >= 22016 (the V11 clamp) count as clamp hits, split by vEgo band, with the code the EPS reports applying (B7 bits
2:0) and its engage bit. Speed gate what-if (meps/torque_mult.SpeedGate, offline on carState vEgo): for every clamp hit and
reset, whether the gate would have held 1x there, and the 2x time the gate removes. The 2x current is not modelled; a hit
under a closed gate means that frame would have gone out at 1x (half the multiplied current).

EPS firmware V12 (meps/telemetry.py): 0x6A5 B7 bits 2:0 are the telemetry mode (not the code), and B0-B6 depend on it. The
firmware is V12 when the rlog has an "EPS tele mode config" carlog line or a sent 0xB0 | mode byte 3 (or --fw v12; --fw v11
forces the V11 decode). V12 report: time per tag mode, reverts of the tag to mode 0 (an EPS reset zeroes TELE_MODE), every
field of every mode seen (min / p1 / p50 / p99 / max), the live code from mode 7, the telemetry bursts sent per mode, and the
"EPS tele ..." / "SSV3 ..." carlog lines. The clamp-hit bands use iq_ref from modes 0 and 1 only; the EPS-reported code
there is the last mode-7 code seen (-1 = unknown, i.e. not in mode 7 this drive).
SSV3 board angle latch (meps/ssv3_latch.py): SS_STATUS 520 byte 1 bit 5 on bus 0, first set time, and the 0x00 DRIVE frames
sent before it.

0xE4 on the T2F Accord is a 5-byte frame: never guard it with len >= 8.
"""
import json
import math
import re
import sys
from collections import Counter

from opendbc.can import CANParser
from opendbc.car import Bus
from opendbc.car.honda.meps.cmd_lowpass import CmdLowpass
from opendbc.car.honda.meps.dwell_limit import TRIGGER_ANGLE_DEG, DwellLimiter
from opendbc.car.honda.meps.cmd_lowpass import DEFAULT_HZ as LOWPASS_DEFAULT_HZ
from opendbc.car.honda.meps.reset_watch import IQ_CLAMP, EpsResetWatch, ResetDetector, decode_6a2, decode_6a5
from opendbc.car.honda.meps.boost import LEVER_NAMES as BOOST_LEVER_NAMES, is_boost_byte
from opendbc.car.honda.meps.telemetry import (LAYOUT as TELE_LAYOUT, MODE_NAMES, TELE_GUARD, TELE_GUARD_MASK, decode_6a5_v12,
                                              tag_mode)
from opendbc.car.honda.meps.torque_mult import CODE_FACTOR, DEFAULT_MIN_SPEED, GUARD, GUARD_MASK, SpeedGate
from opendbc.car.honda.values import CAR, DBC
from openpilot.tools.lib.logreader import LogReader


def which(m):
  try:
    return m.which()
  except Exception:   # event types newer than this schema
    return None


LOWPASS_LINE = re.compile(r"EPS cmd lowpass config: (on|off), cutoff ([0-9.]+) Hz")
SPEED_BANDS = (0.0, 4.0, 6.0, 10.0, 20.0, math.inf)   # m/s; the gate splits at 6
HF_HZ = 4.0
STEADY_MIN_FRAMES = 15


def _runs(mask, minlen):
  out, i, n = [], 0, len(mask)
  while i < n:
    if mask[i]:
      j = i
      while j < n and mask[j]:
        j += 1
      if j - i >= minlen:
        out.append((i, j))
      i = j
    else:
      i += 1
  return out


def hf_rms(x, mask, fs=100.0):
  """(route, steady) RMS of the > HF_HZ part of x on the mask frames; None when there is not enough data."""
  import numpy as np
  from scipy import signal
  x = np.asarray(x, dtype=float)
  mask = np.asarray(mask, dtype=bool)
  if len(x) < 64 or not mask.any():
    return None, None
  sos = signal.butter(4, HF_HZ, "highpass", fs=fs, output="sos")
  route = float(np.sqrt(np.mean(signal.sosfiltfilt(sos, x)[mask] ** 2)))
  parts = [signal.sosfiltfilt(sos, x[a:b], padtype="odd", padlen=min(24, b - a - 1))
           for a, b in _runs(mask, STEADY_MIN_FRAMES)]
  steady = float(np.sqrt(np.mean(np.concatenate(parts) ** 2))) if parts else None
  return route, steady


class CmdStats:
  """carControl command, carState wheel, the 0xE4 DRIVE target and 0x6A5 iq_ref, for the >4 Hz report."""
  def __init__(self):
    self.cc = []          # (t, cmd, latActive)
    self.cs = []          # (t, wheel, vEgo)
    self.sent = []        # (t, target or nan when not DRIVE)
    self.iq = []          # (t, iq_ref, code, engage) from 0x6A5 src 0
    self.lowpass = []     # (t, on, hz) from the carlog
    self.what_if_hz = LOWPASS_DEFAULT_HZ
    self.what_if_min_speed = DEFAULT_MIN_SPEED

  def line(self, t, text):
    mm = LOWPASS_LINE.search(text)
    if mm:
      self.lowpass.append((t, mm.group(1) == "on", float(mm.group(2))))

  def replay(self, t, cmd, wheel, lat, fixed_hz=None):
    """The command after the low-pass: with the car's logged config, or (fixed_hz) on at that cutoff throughout."""
    import numpy as np
    if not self.lowpass and fixed_hz is None:
      return np.array(cmd, dtype=float)
    lp, out, k, prev = CmdLowpass(), np.empty(len(cmd)), 0, False
    sched = [] if fixed_hz is not None else self.lowpass
    on, hz = (True, fixed_hz) if fixed_hz is not None else (self.lowpass[0][1], self.lowpass[0][2])
    for i in range(len(cmd)):
      while k < len(sched) and sched[k][0] <= t[i]:
        on, hz = sched[k][1], sched[k][2]
        k += 1
      out[i] = lp.update(cmd[i], wheel[i], prev, on, hz) if lat[i] else wheel[i]
      prev = bool(lat[i])
    return out

  def report(self, resets=()):
    import numpy as np
    if len(self.cc) < 64 or len(self.cs) < 2:
      print("command >4 Hz: no carControl / carState")
      return
    cc, cs = np.array(self.cc), np.array(self.cs)
    t, cmd, lat = cc[:, 0], cc[:, 1], cc[:, 2] > 0
    wheel = np.interp(t, cs[:, 0], cs[:, 1])
    series = [("cmd", cmd), ("filtered", self.replay(t, cmd, wheel, lat)),
              (f"lp {self.what_if_hz:g}Hz", self.replay(t, cmd, wheel, lat, fixed_hz=self.what_if_hz))]
    if self.sent:
      se = np.array(self.sent)
      idx = np.clip(np.searchsorted(se[:, 0], t, "right") - 1, 0, len(se) - 1)   # the last 0xE4 sent by then
      tgt = se[idx, 1]
      series.append(("sent", np.where(np.isfinite(tgt), tgt, wheel)))
    series.append(("wheel", wheel))
    cfg = "; ".join(f"{'on' if on else 'off'} {hz:g} Hz at {x:.1f} s" for x, on, hz in self.lowpass) or "no config line (build without it)"
    print(f"command >4 Hz RMS on latActive ({lat.sum() / 100:.1f} s), low-pass: {cfg}")
    for name, x in series:
      route, steady = hf_rms(x, lat)
      fmt = lambda v: "-" if v is None else f"{v:.3f}"
      print(f"  {name:<9} route {fmt(route)} deg, steady {fmt(steady)} deg")
    if self.iq:
      iq = np.array(self.iq)
      hit = np.abs(iq[:, 1]) >= IQ_CLAMP
      hits = iq[hit, 0]
      print(f"0x6A5 iq_ref: {len(iq)} frames, rms {np.std(iq[:, 1]):.0f}, max |iq| {np.abs(iq[:, 1]).max():.0f}, "
            f"clamp hits (|iq| >= {IQ_CLAMP}): {len(hits)}" + (f" at {', '.join(f'{x:.2f}' for x in hits[:20])} s" if len(hits) else ""))
      self.report_bands(iq, hit, cs, np.asarray(resets, dtype=float))
    else:
      print("0x6A5 iq_ref: no frames")

  def gate_level(self, cs, v_min):
    """The speed gate level (0 closed .. 1 open) at each carState time, replayed offline (100 Hz, as in CarController)."""
    import numpy as np
    g, out = SpeedGate(), np.empty(len(cs))
    for i in range(len(cs)):
      out[i] = g.update(cs[i, 2], v_min)
    return out

  def report_bands(self, iq, hit, cs, resets):
    import numpy as np
    v_iq = np.interp(iq[:, 0], cs[:, 0], cs[:, 2])
    print(f"0x6A5 clamp hits by vEgo band (frames; EPS-reported code at the hit; engage bit):")
    for lo, hi in zip(SPEED_BANDS[:-1], SPEED_BANDS[1:], strict=True):
      band = (v_iq >= lo) & (v_iq < hi)
      sel = hit & band
      codes = Counter(int(c) for c in iq[sel, 2])
      eng = int(iq[sel, 3].sum())
      print(f"  {lo:4.0f}-{hi:<4.0f} m/s: {int(sel.sum()):3d} hits / {int(band.sum()):6d} frames" +
            (f", codes {dict(sorted(codes.items()))}, engage {eng}" if sel.any() else ""))
    below = hit & (v_iq < 6.0)
    print(f"  < 6 m/s: {int(below.sum())}, >= 6 m/s: {int((hit & (v_iq >= 6.0)).sum())}")
    # speed gate what-if
    v_min = self.what_if_min_speed
    lvl = self.gate_level(cs, v_min)
    at = lambda x: lvl[np.clip(np.searchsorted(cs[:, 0], x, "right") - 1, 0, len(cs) - 1)]
    hl = at(iq[hit, 0]) if hit.any() else np.array([])
    rl = at(resets) if len(resets) else np.array([])
    eng = iq[:, 3] > 0
    two_x = eng & (iq[:, 2] >= 3)
    gated = two_x & (at(iq[:, 0]) <= 0.0)
    print(f"speed gate what-if (v_min {v_min:g} m/s, open >= {v_min + 0.5:g} held 0.5 s, close < {max(v_min - 0.5, 0):g}):")
    print(f"  clamp hits under a closed gate (would be 1x): {int((hl <= 0).sum())}, ramping: "
          f"{int(((hl > 0) & (hl < 1)).sum())}, open (2x as sent): {int((hl >= 1).sum())}")
    print(f"  resets under a closed gate: {int((rl <= 0).sum())} of {len(rl)}" +
          (f" (v {', '.join(f'{x:.1f}' for x in np.interp(resets, cs[:, 0], cs[:, 2]))} m/s)" if len(rl) else ""))
    fs = (len(iq) - 1) / max(iq[-1, 0] - iq[0, 0], 1e-9) if len(iq) > 1 else 98.6   # V11 ~98.6 Hz, V12 ~246 Hz
    print(f"  EPS at a code >= 3 with engage: {two_x.sum() / fs:.1f} s, of which the gate would hold 1x: {gated.sum() / fs:.1f} s")
    trans = np.flatnonzero(np.diff((lvl > 0).astype(int)))
    print(f"  gate transitions (open/close edges on this drive): {len(trans)}")


MULT_LINE = re.compile(r"EPS torque mult (config|on|off)?:?\s*(.*)")


def log_text(m, w):
  """The message text of a logMessage / errorLogMessage event (cloudlog JSON), or ''."""
  try:
    raw = getattr(m, w)
    d = json.loads(raw)
    msg = d.get("msg", "") if isinstance(d, dict) else ""
    return msg if isinstance(msg, str) else json.dumps(msg)
  except Exception:
    return ""


class MultStats:
  """Multiplier time from the sent byte 3 on DRIVE frames (per code), and from the carlog lines."""
  def __init__(self):
    self.code_s = Counter()    # code -> DRIVE seconds sent with it (0 = 1x or no code byte)
    self.no_byte_s = 0.0       # DRIVE seconds with byte 3 = 0x00 (flag file absent)
    self.bad = 0               # byte 3 neither 0x00 nor 0xA0 | code (nor 0xB0 | mode on a DRIVE frame)
    self.tele_frames = Counter()   # mode -> 0xB0 | mode frames sent (V12/V13 telemetry select bursts)
    self.boost_frames = Counter()  # lever -> 0xC0 | lever frames sent (V13 boost stream / clear, meps/boost.py)
    self.last_t = None
    self.on_t = None
    self.on_code = None
    self.episodes = []         # (start, end, code, scale, reason)
    self.scale = None
    self.reasons = Counter()
    self.configs = []

  def frame(self, t, dat, drive):
    if len(dat) < 4:
      return
    b3 = dat[3]
    if (b3 & TELE_GUARD_MASK) == TELE_GUARD:
      self.tele_frames[b3 & 0xF] += 1
      if not drive or (b3 & 0xF) > 9:
        self.bad += 1
      return
    if is_boost_byte(b3):
      self.boost_frames[b3 & 0xF] += 1
      if not drive or (b3 & 0xF) > 3:
        self.bad += 1
      self.last_t = None if not drive else t
      return
    if b3 != 0 and (b3 & GUARD_MASK) != GUARD:
      self.bad += 1
    if not drive:
      self.last_t = None
      return
    if self.last_t is not None and t - self.last_t < 0.05:
      dt = t - self.last_t
      if b3 == 0:
        self.no_byte_s += dt
      else:
        self.code_s[b3 & 0x7] += dt
    self.last_t = t

  def line(self, t, text):
    mm = MULT_LINE.search(text)
    if mm is None:
      return
    kind, rest = mm.group(1), mm.group(2)
    if kind == "config":
      self.configs.append((t, rest))
    elif kind == "on":
      sc = re.search(r"scale ([0-9.]+)", rest)
      cd = re.search(r"code (\d)", rest)
      if self.on_t is not None:   # a code change while on: close the running episode
        self.episodes.append((self.on_t, t, self.on_code, self.scale, "code_change"))
      self.scale = float(sc.group(1)) if sc else None
      self.on_code = int(cd.group(1)) if cd else None
      self.on_t = t
    elif kind == "off":
      r = re.search(r"reason (\S+)", rest)
      reason = r.group(1).rstrip(",") if r else "?"
      self.reasons[reason] += 1
      if self.on_t is not None:
        self.episodes.append((self.on_t, t, self.on_code, self.scale, reason))
      self.on_t = None

  def finish(self, t_end):
    if self.on_t is not None:
      self.episodes.append((self.on_t, t_end, self.on_code, self.scale, "log_end"))
      self.on_t = None

  def report(self, engaged_s):
    above = sum(v for c, v in self.code_s.items() if c)
    pct = f" ({100 * above / engaged_s:.1f}% of engaged)" if engaged_s > 0 else ""
    print(f"torque mult (sent byte 3): code != 0 for {above:.1f} s{pct}; byte 3 = 0x00 (1x / release) {self.no_byte_s:.1f} s")
    for c in sorted(self.code_s):
      print(f"  code {c} ({CODE_FACTOR[c]:g}x): {self.code_s[c]:.1f} s")
    if self.bad:
      print(f"  malformed byte 3 frames: {self.bad}")
    log_s = sum(b - a for a, b, *_ in self.episodes)
    print(f"torque mult (carlog)     : {log_s:.1f} s in {len(self.episodes)} episodes")
    for t, cfg in self.configs:
      print(f"  config at {t:.2f} s: {cfg}")
    for a, b, code, sc, reason in self.episodes:
      print(f"  {a:.2f}-{b:.2f} s ({b - a:.2f} s) code {code} scale {sc if sc is not None else '?'} cleared: {reason}")
    if self.reasons:
      print("torque mult clear reasons: " + ", ".join(f"{k} {v}" for k, v in self.reasons.most_common()))


class TeleStats:
  """EPS V12 telemetry from 0x6A5 (src 0), the sent 0xB0 | mode bursts and the carlog lines; SSV3 latch from SS_STATUS."""
  def __init__(self):
    self.frames = []      # (t, 8-byte 0x6A5)
    self.lines = []       # (t, "EPS tele ..." / "SSV3 ...")
    self.config = False   # an "EPS tele mode config" line: this build selects modes, so the EPS is treated as V12
    self.fw = None        # --fw override
    self.latch_t = None   # first SS_STATUS with ANGLE_MODE_LATCHED
    self.ss_frames = 0
    self.zero_drive_before_latch = 0

  def v12(self, mult) -> bool:
    if self.fw is not None:
      return self.fw == "v12"
    return self.config or bool(mult.tele_frames)

  def line(self, t, text):
    self.lines.append((t, text))
    if text.startswith("EPS tele mode config"):
      self.config = True

  def ss_status(self, t, dat):
    self.ss_frames += 1
    if self.latch_t is None and len(dat) > 1 and (dat[1] >> 5) & 1:
      self.latch_t = t

  def sent(self, dat):
    if self.latch_t is None and dat[2] == 0x4C and dat[3] == 0:
      self.zero_drive_before_latch += 1

  def feed_iq(self, cmdst, v12):
    """0x6A5 -> CmdStats.iq (t, iq_ref, code, engage), per firmware."""
    last_code = -1
    for t, dat in self.frames:
      if not v12:
        d5 = decode_6a5(dat)
        cmdst.iq.append((t, d5["iq_ref"], d5["code"], d5["engage"]))
        continue
      d = decode_6a5_v12(dat)
      if d["mode"] == 7:
        last_code = d["code"]
      if d["mode"] in (0, 1):
        cmdst.iq.append((t, d["iq_ref"], last_code, d["engage"]))

  def report(self, mult, v12):
    import numpy as np
    print(f"0x6A5 firmware: {'V12 (telemetry modes)' if v12 else 'V11 layout'}"
          f"{' (--fw)' if self.fw else ''}, {len(self.frames)} frames")
    if self.ss_frames:
      print(f"SSV3 angle latch: {f'set at {self.latch_t:.2f} s' if self.latch_t is not None else 'never set'} "
            f"({self.ss_frames} SS_STATUS frames; 0x00 DRIVE frames before it: {self.zero_drive_before_latch})")
    else:
      print("SSV3 angle latch: no SS_STATUS on bus 0")
    if mult.tele_frames:
      print("telemetry select sent (0xB0 | mode frames): " + ", ".join(
        f"mode {m} {MODE_NAMES.get(m, '?')} {n}" for m, n in sorted(mult.tele_frames.items())))
    if mult.boost_frames:
      print("boost bytes sent (0xC0 | lever frames): " + ", ".join(
        f"lever {lv} {BOOST_LEVER_NAMES.get(lv, '?')} {n}" for lv, n in sorted(mult.boost_frames.items())))
    for t, text in self.lines:
      print(f"  {t:8.2f} s  {text}")
    if not v12 or not self.frames:
      return
    t = np.array([x[0] for x in self.frames])
    modes = np.array([tag_mode(x[1][7]) for x in self.frames])
    dt = np.diff(t, append=t[-1])
    dt = np.where(dt < 0.05, dt, 0.0)
    print("tag mode time: " + ", ".join(f"{m} {MODE_NAMES[m]} {dt[modes == m].sum():.1f} s" for m in range(10)
                                        if (modes == m).any()))
    reverts = [t[i] for i in range(1, len(modes)) if modes[i] == 0 and modes[i - 1] != 0]
    print(f"tag reverts to mode 0 (EPS reset zeroes TELE_MODE): {len(reverts)}" +
          (f" at {', '.join(f'{x:.2f}' for x in reverts[:20])} s" if reverts else ""))
    fields = {}
    for (tt, dat), m in zip(self.frames, modes, strict=True):
      d = decode_6a5_v12(dat)
      for name, _, _ in TELE_LAYOUT.get(int(m), ()):
        fields.setdefault((int(m), name), []).append(d[name])
      for k in ("arm", "engage", "mixen", "mfresh"):
        fields.setdefault((-1, k), []).append(int(d[k]))
    print("V12 fields (min / p1 / p50 / p99 / max, frames):")
    for (m, name), vals in sorted(fields.items()):
      v = np.asarray(vals, dtype=float)
      p = np.percentile(v, [1, 50, 99])
      where = "tag" if m < 0 else f"mode {m}"
      print(f"  {where:<7} {name:<22} {v.min():8.0f} {p[0]:8.0f} {p[1]:8.0f} {p[2]:8.0f} {v.max():8.0f}  ({len(v)})")
    if (7, "staged_code") in fields:
      codes = Counter(int(c) & 7 for c in fields[(7, "staged_code")])
      print("mode 7 live code: " + ", ".join(f"code {c} ({CODE_FACTOR[c]:g}x) {n}" for c, n in sorted(codes.items())))


def main(argv):
  paths = list(argv)
  mult = MultStats()
  cmdst = CmdStats()
  tele = TeleStats()
  if "--fw" in paths:
    i = paths.index("--fw")
    tele.fw = paths[i + 1].lower()
    del paths[i:i + 2]
  for opt, attr in (("--hz", "what_if_hz"), ("--min-speed", "what_if_min_speed")):
    if opt in paths:
      i = paths.index(opt)
      setattr(cmdst, attr, float(paths[i + 1]))
      del paths[i:i + 2]
  cp = CANParser(DBC[CAR.HONDA_ACCORD_9G][Bus.pt], [("EPS_LINEAR_ANGLE", math.nan), ("EPS_CAL_STATUS", math.nan)], 0)
  watch = EpsResetWatch(True)
  raw = ResetDetector()
  t0 = None
  resets, latch_events, moff_on = [], [], []
  last_latched, last_moff = None, 0
  wheel, ang_t = 0.0, 0.0
  engaged_s = engaged_big_s = 0.0
  last_drive_t = None
  dl = DwellLimiter()
  bind = []          # (start, end, peak acc, lowest ceiling)
  ep = None
  for p in paths:
    for m in LogReader(p):
      w = which(m)
      if w is None:
        continue
      if t0 is None:
        t0 = m.logMonoTime
      t = (m.logMonoTime - t0) * 1e-9
      if w in ("logMessage", "errorLogMessage"):
        text = log_text(m, w)
        if "EPS torque mult" in text:
          mult.line(t, text)
        elif "EPS cmd lowpass" in text:
          cmdst.line(t, text)
        elif text.startswith(("EPS tele", "SSV3")):
          tele.line(t, text)
        continue
      if w == "carControl":
        cmdst.cc.append((t, m.carControl.actuators.steeringAngleDeg, bool(m.carControl.latActive)))
        continue
      if w == "carState":
        cmdst.cs.append((t, m.carState.steeringAngleDeg, m.carState.vEgo))
        continue
      if w == "can":
        frames = [(c.address, bytes(c.dat), c.src) for c in m.can if c.src == 0]
        for addr, dat, _ in frames:
          if addr == 0x6A2 and len(dat) == 8:
            d = decode_6a2(dat)
            if raw.update(m.logMonoTime, d["counter"]):
              resets.append(t)
            wheel = d["linear_angle"]
            if d["ref_latched"] != last_latched:
              latch_events.append((t, d["ref_latched"], d["published_angle"]))
              last_latched = d["ref_latched"]
          elif addr == 0x6A5 and len(dat) == 8:
            tele.frames.append((t, dat))   # decoded at the end, once the firmware (V11 / V12) is known
          elif addr == 520:
            tele.ss_status(t, dat)
          elif addr == 0x6A3 and len(dat) >= 2:
            moff = (dat[1] >> 6) & 1
            if moff and not last_moff:
              moff_on.append(t)
            last_moff = moff
        cp.update([(m.logMonoTime, frames)])
        bid = int(cp.vl["EPS_CAL_STATUS"]["BUILD_ID"]) if cp.ts_nanos["EPS_CAL_STATUS"]["COUNTER"] else -1
        watch.update(cp, bid)
      elif w == "sendcan":
        for c in m.sendcan:
          if c.address != 0xE4 or len(c.dat) < 3:
            continue
          dat = bytes(c.dat)
          mult.frame(t, dat, dat[2] == 0x4C)
          if len(dat) >= 4:
            tele.sent(dat)
          if dat[2] == 0x4C:   # DRIVE: an angle target
            target = -0.1 * int.from_bytes(dat[0:2], "big", signed=True)
            cmdst.sent.append((t, target))
            if last_drive_t is not None and t - last_drive_t < 0.05:
              dt = t - last_drive_t
              engaged_s += dt
              engaged_big_s += dt if abs(wheel) >= TRIGGER_ANGLE_DEG else 0.0
            last_drive_t = t
            dl.apply(target, wheel)
            if math.isfinite(dl.ceiling):
              if ep is None:
                ep = [t, t, dl.acc_s, dl.ceiling]
              ep[1], ep[2], ep[3] = t, max(ep[2], dl.acc_s), min(ep[3], dl.ceiling)
            elif ep is not None:
              bind.append(tuple(ep))
              ep = None
          else:
            dl.reset()
            cmdst.sent.append((t, math.nan))
  if ep is not None:
    bind.append(tuple(ep))
  mult.finish(t if t0 is not None else 0.0)

  print(f"resets raw    : {len(resets)} at {', '.join(f'{x:.2f}' for x in resets) or '-'} s")
  print(f"resets parser : {watch.reset_count}")
  print("REF_LATCHED   : " + "; ".join(f"{int(lat)} at {x:.2f} s (published {pub:.1f})" for x, lat, pub in latch_events))
  print(f"engaged       : {engaged_s:.1f} s, of which |wheel| >= {TRIGGER_ANGLE_DEG:.0f} deg: {engaged_big_s:.1f} s")
  if engaged_s > 0:
    print(f"resets / engaged minute: {len(resets) / (engaged_s / 60):.2f}")
  print(f"moff onsets   : {', '.join(f'{x:.2f}' for x in moff_on) or '-'}")
  print("dwell limiter (open loop) binding: " + ("; ".join(f"{a:.2f}-{b:.2f} s peak acc {pa:.2f} s ceiling {c:.1f} deg"
                                                          for a, b, pa, c in bind) or "never"))
  mult.report(engaged_s)
  v12 = tele.v12(mult)
  tele.feed_iq(cmdst, v12)
  tele.report(mult, v12)
  cmdst.report(resets)
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
