#!/usr/bin/env python3
"""Decode the DIAG EPS firmware's 0x6A5 EPS_LIMIT_DIAG from rlogs, next to 0x6A4 EPS_CAL_STATUS ANGLE_OUT and the 0xE4
command openpilot sent (spec: analysis-2017accord specs/openpilot-diagnostic-messages.md; decoder:
opendbc/car/honda/meps/limit_diag.py).

  eps_limit_diag.py '<dir>/rlog*.zst' [--bus 0] [--csv out.csv]

Prints a summary: frame count / drops (FRAME_COUNTER gaps), latch and fault-code episodes, and the gap
ANGLE_OUT - DELIVERED_TORQUE (what the firmware's clamps / current rolloff / output envelope removed from the loop output).
--csv writes one row per 0x6A5 frame: t, delivered, angle_out (latest 0x6A4), removed, iq_peak, ec2a_peak, the four
latches, fault_code, counter, gap, e4 (latest sendcan 0xE4 bytes 0-1, int16). A route without 0x6A5 (any non-DIAG
firmware) just reports 0 frames.
"""
import argparse
import bz2
import csv
import glob
import sys

import zstandard

from opendbc.car.honda.meps.limit_diag import ADDR, LATCHES, STATUS_ADDR, decode, decode_angle_out, fault_name, peak_magnitude
from openpilot.cereal import log

FIELDS = ["t", "delivered", "angle_out", "removed", "iq_peak", "ec2a_peak", *[k.lower() for k in LATCHES], "fault_code",
          "counter", "gap", "e4"]


def read(path):
  raw = open(path, "rb").read()
  if path.endswith(".zst"):
    raw = zstandard.ZstdDecompressor().stream_reader(raw).read()
  elif path.endswith(".bz2"):
    raw = bz2.decompress(raw)
  return log.Event.read_multiple_bytes(raw)


def rows(files, bus):
  angle_out = e4 = None
  last_counter = -1
  for f in files:
    for m in read(f):
      w = m.which()
      if w == "sendcan":
        for c in m.sendcan:
          if c.address == 0xE4 and len(c.dat) >= 2:
            e4 = int.from_bytes(c.dat[0:2], "big", signed=True)
      elif w == "can":
        for c in m.can:
          if c.src != bus or len(c.dat) != 8:
            continue
          if c.address == STATUS_ADDR:
            angle_out = decode_angle_out(c.dat)
          elif c.address == ADDR:
            d = decode(c.dat)
            gap = ((d["FRAME_COUNTER"] - last_counter - 1) & 0xFF) if last_counter >= 0 else 0
            last_counter = d["FRAME_COUNTER"]
            yield {"t": m.logMonoTime * 1e-9, "delivered": d["DELIVERED_TORQUE"], "angle_out": angle_out,
                   "removed": None if angle_out is None else angle_out - d["DELIVERED_TORQUE"],
                   "iq_peak": peak_magnitude(d["IQ_PEAK"]), "ec2a_peak": peak_magnitude(d["EC2A_PEAK"]),
                   **{k.lower(): d[k] for k in LATCHES}, "fault_code": d["FAULT_CODE"], "counter": d["FRAME_COUNTER"],
                   "gap": gap, "e4": e4}


def summarize(rs, out=sys.stdout):
  if not rs:
    print("0 frames of 0x6A5 (not the DIAG EPS firmware, or the wrong --bus)", file=out)
    return
  t0 = rs[0]["t"]
  print(f"{len(rs)} frames over {rs[-1]['t'] - t0:.1f} s, {sum(r['gap'] for r in rs)} dropped (counter gaps)", file=out)
  for r in rs:
    if r["gap"] > 3:
      print(f"  gap {r['gap']} at t={r['t'] - t0:.2f}s (counter {r['counter']}): dropped frames or an EPS reset", file=out)
  keys = [k.lower() for k in LATCHES]
  prev = None
  for r in rs:
    state = (tuple(r[k] for k in keys), r["fault_code"])
    if state != prev:
      on = "+".join(k[6:] for k in keys if r[k]) or "none"
      head = f"  t={r['t'] - t0:8.2f}s latches {on:<28} fault {fault_name(r['fault_code']):<16}"
      print(f"{head} delivered {r['delivered']:6d} angle_out {r['angle_out']} iq_peak {r['iq_peak']}", file=out)
      prev = state
  rem = [r for r in rs if r["removed"] is not None]
  if rem:
    big = max(rem, key=lambda r: abs(r["removed"]))
    head = f"ANGLE_OUT - DELIVERED: max |{big['removed']}| at t={big['t'] - t0:.2f}s"
    n = sum(abs(r["removed"]) > 50 for r in rem)
    print(f"{head} (angle_out {big['angle_out']}, delivered {big['delivered']}); {n} frames with |removed| > 50", file=out)
  print(f"max iq_peak {max(r['iq_peak'] for r in rs)}, max ec2a_peak {max(r['ec2a_peak'] for r in rs)}", file=out)


def main(argv=None):
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument("pattern")
  ap.add_argument("--bus", type=int, default=0)
  ap.add_argument("--csv")
  a = ap.parse_args(argv)
  rs = list(rows(sorted(glob.glob(a.pattern)), a.bus))
  summarize(rs)
  if a.csv:
    with open(a.csv, "w", newline="") as f:
      w = csv.DictWriter(f, FIELDS)
      w.writeheader()
      w.writerows(rs)


if __name__ == "__main__":
  main()
