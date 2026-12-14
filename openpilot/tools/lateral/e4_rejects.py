#!/usr/bin/env python3
"""Count the 0xE4 frames panda rejected (rlog CAN src 192 = blocked TX on bus 0) per segment and per route, by cause.

  e4_rejects.py <route dir | segment dir | rlog> [...]
    a route name on the device works too: e4_rejects.py 00000073--801aad0adf  (looks in /data/media/0/realdata)

Each rejected frame is classified from the rlog around it:
  drive_status   DRIVE (byte 2 0x4C) while the newest STEER_STATUS (0x190 / 0x18F) reads a value panda's stock-AOL policy
                 does not steer on (not 0 / 3 / 4, e.g. 2 during a hard override): panda had withdrawn lateral. The fork
                 sends STANDBY on that frame since V14-NOSTALL (carcontroller._eps_status_gate), so these should be gone;
                 one may remain when the 0x190 frame lands between card's CAN read and its send
  drive_other    any other DRIVE frame (angle rule: step / limit / stale measured angle, or no lateral permission)
  standby_ign    STANDBY (0x0D) after the ignition went off (pandaStates ignition false: panda already left the car's
                 safety mode; harmless, the car is off)
  standby_other  any other STANDBY frame (byte 3 not allowed there, ...)
  other          anything else
Exit code 0; prints one line per segment and a route total (V14-NOSTALL item 3 check: the next route should show no
drive_status / drive_other frames)."""
import glob
import os
import sys
from collections import Counter

from openpilot.tools.lib.logreader import LogReader

REALDATA = "/data/media/0/realdata"
STATUS_OK = (0, 3, 4)


def rlogs(arg: str) -> list[str]:
  if os.path.isfile(arg):
    return [arg]
  if os.path.isfile(os.path.join(arg, "rlog.zst")) or os.path.isfile(os.path.join(arg, "rlog")):
    return [p for p in (os.path.join(arg, "rlog.zst"), os.path.join(arg, "rlog")) if os.path.isfile(p)][:1]
  segs = [p for p in (glob.glob(arg + "--*") or glob.glob(os.path.join(REALDATA, arg) + "--*")) if os.path.isdir(p)]
  segs.sort(key=lambda p: int(p.rsplit("--", 1)[1]))
  out = []
  for s in segs:
    out += rlogs(s)
  return out


def status_of(addr: int, dat: bytes) -> int | None:
  if addr == 0x190 and len(dat) == 5:
    return dat[1] >> 4
  if addr == 0x18F:
    return (dat[4] & 0xF) if len(dat) == 6 else (dat[4] >> 4)
  return None


def scan(path: str) -> Counter:
  c = Counter()
  status = 0
  ign = True
  for m in LogReader(path):
    w = m.which()
    if w == "pandaStates" and len(m.pandaStates):
      p = m.pandaStates[0]
      ign = bool(p.ignitionLine or p.ignitionCan)
    elif w == "can":
      for f in m.can:
        if f.src == 0:
          st = status_of(f.address, f.dat)
          if st is not None:
            status = st
        elif f.src == 192 and f.address == 0xE4 and len(f.dat) >= 4:
          b2 = f.dat[2]
          if b2 == 0x4C:
            c["drive_status" if status not in STATUS_OK else "drive_other"] += 1
          elif b2 == 0x0D:
            c["standby_ign" if not ign else "standby_other"] += 1
          else:
            c["other"] += 1
  return c


KEYS = ("drive_status", "drive_other", "standby_ign", "standby_other", "other")


def main(args: list[str]) -> int:
  if not args:
    print(__doc__)
    return 2
  for arg in args:
    paths = rlogs(arg)
    if not paths:
      print(f"{arg}: no rlogs found")
      continue
    total = Counter()
    for p in paths:
      c = scan(p)
      total += c
      seg = os.path.basename(os.path.dirname(p)) or p
      if sum(c.values()):
        print(f"  {seg}: {sum(c.values())} rejected " + " ".join(f"{k}={c[k]}" for k in KEYS if c[k]))
    print(f"{arg}: {len(paths)} segments, {sum(total.values())} rejected 0xE4 (src 192): " +
          " ".join(f"{k}={total[k]}" for k in KEYS))
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
