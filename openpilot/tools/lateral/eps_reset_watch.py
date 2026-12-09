#!/usr/bin/env python3
"""Build 0x15 EPS reset watch, offline: EPS resets, REF_LATCHED, resets per engaged minute, and the dwell limiter, from rlogs.

  eps_reset_watch.py [--unlock-bit ADDR:BYTE:BIT] <rlog> [<rlog> ...]   (segments of one route, in order)

Two independent reset counts:
  raw:    the hand decoder (meps/reset_watch.decode_6a2) + ResetDetector on every bus-0 0x6A2 frame at its log time
  parser: the bus-0 CAN replayed through CANParser into EpsResetWatch, the carstate path (one update per can event)
Then REF_LATCHED transitions, engaged time (0xE4 byte 2 == 0x4C DRIVE in sendcan) split by |wheel| >= 20 deg, and an
OPEN-LOOP replay of the dwell limiter (meps/dwell_limit.py) on the sent target and the 0x6A2 wheel angle. Open loop: on a
drive with the limiter on, the sent target is already limited; on one without it, the limiter's effect on the wheel is not
modelled, so the binding times only show when it would have acted. 0x6A3 moff (byte 1 bit 6) onsets are listed with it.

EPS torque unlock (meps/torque_unlock.py): active time from the sent bit on DRIVE frames (the location is UNLOCK_BIT, or
--unlock-bit, e.g. 0xE4:3:0, for a drive logged before the constant was filled in), and the carlog lines ("EPS torque
unlock config / on / off: reason ...") with the clear reasons and the effort scale. Both are printed so they can be
cross-checked.

0xE4 on the T2F Accord is a 5-byte frame: never guard it with len >= 8.
"""
import json
import math
import re
import sys
from collections import Counter

from opendbc.can import CANParser
from opendbc.car import Bus
from opendbc.car.honda.meps.dwell_limit import TRIGGER_ANGLE_DEG, DwellLimiter
from opendbc.car.honda.meps.reset_watch import EpsResetWatch, ResetDetector, decode_6a2
from opendbc.car.honda.meps.torque_unlock import UNLOCK_BIT, BitLocation
from opendbc.car.honda.values import CAR, DBC
from openpilot.tools.lib.logreader import LogReader


def which(m):
  try:
    return m.which()
  except Exception:   # event types newer than this schema
    return None


UNLOCK_LINE = re.compile(r"EPS torque unlock (config|on|off)?:?\s*(.*)")


def log_text(m, w):
  """The message text of a logMessage / errorLogMessage event (cloudlog JSON), or ''."""
  try:
    raw = getattr(m, w)
    d = json.loads(raw)
    msg = d.get("msg", "") if isinstance(d, dict) else ""
    return msg if isinstance(msg, str) else json.dumps(msg)
  except Exception:
    return ""


def parse_bit(text):
  a, b, c = text.split(":")
  return BitLocation(addr=int(a, 0), byte=int(b), bit=int(c), bus="lkas")


class UnlockStats:
  """Unlock-active time from the sent bit on DRIVE frames, and from the carlog lines."""
  def __init__(self, loc):
    self.loc = loc
    self.bit_s = 0.0           # DRIVE time with the bit set (sendcan)
    self.bit_frames = 0
    self.last_bit_t = None
    self.on_t = None           # carlog episode in progress
    self.episodes = []         # (start, end, reason, scale)
    self.scale = None
    self.reasons = Counter()
    self.configs = []

  def frame(self, t, dat, drive):
    if self.loc is None or self.loc.byte >= len(dat):
      return
    if drive and dat[self.loc.byte] >> self.loc.bit & 1:
      if self.last_bit_t is not None and t - self.last_bit_t < 0.05:
        self.bit_s += t - self.last_bit_t
      self.last_bit_t = t
      self.bit_frames += 1
    else:
      self.last_bit_t = None

  def line(self, t, text):
    mm = UNLOCK_LINE.search(text)
    if mm is None:
      return
    kind, rest = mm.group(1), mm.group(2)
    if kind == "config":
      self.configs.append((t, rest))
    elif kind == "on":
      sc = re.search(r"scale ([0-9.]+)", rest)
      self.scale = float(sc.group(1)) if sc else None
      self.on_t = t
    elif kind == "off":
      r = re.search(r"reason (\S+)", rest)
      reason = r.group(1).rstrip(",") if r else "?"
      self.reasons[reason] += 1
      if self.on_t is not None:
        self.episodes.append((self.on_t, t, reason, self.scale))
      self.on_t = None

  def finish(self, t_end):
    if self.on_t is not None:
      self.episodes.append((self.on_t, t_end, "log_end", self.scale))
      self.on_t = None

  def report(self, engaged_s):
    loc = "none (no bit location: unlock never sent)" if self.loc is None else \
      f"0x{self.loc.addr:X} byte {self.loc.byte} bit {self.loc.bit}"
    print(f"unlock bit    : {loc}")
    if self.loc is not None:
      pct = f" ({100 * self.bit_s / engaged_s:.1f}% of engaged)" if engaged_s > 0 else ""
      print(f"unlock active (sent bit): {self.bit_s:.1f} s, {self.bit_frames} frames{pct}")
    log_s = sum(b - a for a, b, _, _ in self.episodes)
    print(f"unlock active (carlog)  : {log_s:.1f} s in {len(self.episodes)} episodes")
    for t, cfg in self.configs:
      print(f"  config at {t:.2f} s: {cfg}")
    for a, b, reason, sc in self.episodes:
      print(f"  {a:.2f}-{b:.2f} s ({b - a:.2f} s) scale {sc if sc is not None else '?'} cleared: {reason}")
    if self.reasons:
      print("unlock clear reasons: " + ", ".join(f"{k} {v}" for k, v in self.reasons.most_common()))


def main(argv):
  loc = UNLOCK_BIT
  paths = list(argv)
  if len(paths) >= 2 and paths[0] == "--unlock-bit":
    loc = parse_bit(paths[1])
    paths = paths[2:]
  unlock = UnlockStats(loc)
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
        if "EPS torque unlock" in text:
          unlock.line(t, text)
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
          unlock.frame(t, dat, dat[2] == 0x4C)
          if dat[2] == 0x4C:   # DRIVE: an angle target
            target = -0.1 * int.from_bytes(dat[0:2], "big", signed=True)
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
  if ep is not None:
    bind.append(tuple(ep))
  unlock.finish(t if t0 is not None else 0.0)

  print(f"resets raw    : {len(resets)} at {', '.join(f'{x:.2f}' for x in resets) or '-'} s")
  print(f"resets parser : {watch.reset_count}")
  print("REF_LATCHED   : " + "; ".join(f"{int(lat)} at {x:.2f} s (published {pub:.1f})" for x, lat, pub in latch_events))
  print(f"engaged       : {engaged_s:.1f} s, of which |wheel| >= {TRIGGER_ANGLE_DEG:.0f} deg: {engaged_big_s:.1f} s")
  if engaged_s > 0:
    print(f"resets / engaged minute: {len(resets) / (engaged_s / 60):.2f}")
  print(f"moff onsets   : {', '.join(f'{x:.2f}' for x in moff_on) or '-'}")
  print("dwell limiter (open loop) binding: " + ("; ".join(f"{a:.2f}-{b:.2f} s peak acc {pa:.2f} s ceiling {c:.1f} deg"
                                                          for a, b, pa, c in bind) or "never"))
  unlock.report(engaged_s)
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
