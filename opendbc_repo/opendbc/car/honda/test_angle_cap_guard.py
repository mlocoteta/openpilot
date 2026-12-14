#!/usr/bin/env python
"""Tests for angle_cap_guard.py. Run: python test_angle_cap_guard.py"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from angle_cap_guard import AngleCapGuard, TuneFile, LEGACY, DT  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(cfg_obj=None, raw=None):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "t2f_tune.json")
    if cfg_obj is not None:
        raw = json.dumps(cfg_obj)
    if raw is not None:
        with open(p, "w") as f:
            f.write(raw)
    clk = Clock()
    return AngleCapGuard(TuneFile(p, clock=clk)), p, clk


_WRITES = [0]


def write(p, obj, clk, tune):
    with open(p, "w") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))
    st = os.stat(p)
    # force an mtime change. fork fix 2026-12-14: "+1 s" alone collided when two writes landed in the same coarse
    # filesystem tick (same mtime -> no reload, ~1 run in 3 failed); every write now gets its own second.
    _WRITES[0] += 1
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + _WRITES[0] * 10**9))
    clk.t += 1.1


def ok(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("PASS", msg)


# 1. no file -> legacy flat 3 deg, identical to today's cap
g, p, clk = make()
for v in (0.0, 5.0, 20.0):
    out = g.update(150.0, 100.0, 0.0, v, True, integ=5000, arm=True)
    ok(abs(out - 103.0) < 1e-9, f"no file: cap = 3.0 at v={v}, guard/backoff off")
out = g.update(100.0, 101.0, 0.0, 5.0, True)
ok(abs(out - 100.0) < 1e-9, "no file: error under the cap passes through unchanged")

# 2. test1 config: 8 deg at low speed, 3 deg at high, linear between
cfg = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "t2f_tune.test1.json")))
cfg_nog = dict(cfg, guard_enable=False, arm_backoff_enable=False)
g, p, clk = make(cfg_nog)
ok(abs(g.update(150, 100, 0, 4.0, True) - 108.0) < 1e-9, "test1: 8 deg cap at 4 m/s")
ok(abs(g.update(150, 100, 0, 10.0, True) - 105.5) < 1e-9, "test1: 5.5 deg cap at 10 m/s (interp)")
ok(abs(g.update(150, 100, 0, 15.0, True) - 103.0) < 1e-9, "test1: 3 deg cap at 15 m/s")
ok(abs(g.update(50, 100, 0, 4.0, True) - 92.0) < 1e-9, "test1: cap symmetric for negative error")

# 3. live edit back to legacy, then delete the file -> legacy
write(p, {"cap_deg_low": 3, "cap_deg_high": 3}, clk, g.tune)
ok(abs(g.update(150, 100, 0, 4.0, True) - 103.0) < 1e-9, "live edit: back to 3 deg without restart")
gen = g.tune.generation
write(p, cfg_nog, clk, g.tune)
g.update(150, 100, 0, 4.0, True)
os.remove(p)
clk.t += 1.1
ok(abs(g.update(150, 100, 0, 4.0, True) - 103.0) < 1e-9, "file deleted: back to legacy 3 deg")
ok(g.tune.generation > gen, "generation bumps on every config change")

# 4. malformed / hostile file -> keep last good config
g, p, clk = make(cfg_nog)
write(p, "{not json", clk, g.tune)
ok(abs(g.update(150, 100, 0, 4.0, True) - 108.0) < 1e-9 and g.tune.error, "bad JSON: previous good cfg kept, error reported")
write(p, {"cap_deg_low": "ten"}, clk, g.tune)
ok(abs(g.update(150, 100, 0, 4.0, True) - 108.0) < 1e-9, "wrong type: whole file rejected, previous cfg kept")
write(p, {"cap_deg_low": 300, "cap_deg_high": 300}, clk, g.tune)
ok(abs(g.update(150, 100, 0, 4.0, True) - 115.0) < 1e-9, "out of range: 300 deg clamped to the 15 deg hard limit")
g2, _, _ = make(raw="{not json")
ok(abs(g2.update(150, 100, 0, 4.0, True) - 103.0) < 1e-9, "bad JSON at start-up: legacy")

# 5. guard: stalled at 130 deg, 5 m/s, integrator 1500 -> holds measured angle bled toward centre
g, p, clk = make(dict(cfg, arm_backoff_enable=False))
outs = [g.update(160, 130, 0.5, 5.0, True, integ=1500) for _ in range(40)]
n_dwell = next(i for i, o in enumerate(outs) if g.status and o < 130)
ok(abs(outs[0] - 138.0) < 1e-9, "guard: pushes with the 8 deg cap before the dwell")
ok(abs(outs[-1] - 129.5) < 1e-9 and g.guard_active, "guard: after the 0.3 s dwell command = measured - 0.5 deg bleed")
ok(29 <= n_dwell <= 31, f"guard: engages after ~30 frames (got {n_dwell})")
for _ in range(10):
    o = g.update(160, 130, 0.5, 5.0, True, integ=800)
ok(g.guard_active, "guard: hysteresis, stays on while integrator 300..1000")
o = g.update(160, 130, 0.5, 5.0, True, integ=200)
ok(not g.guard_active and abs(o - 138.0) < 1e-9, "guard: releases when integrator < 300")
o = g.update(-160, -130, 0.5, 5.0, True, integ=-1500)
ok(not g.guard_active, "guard: release resets the dwell (no instant re-trigger)")
# guard does not fire when moving, at small angle, at speed, or disengaged
for kw, msg in ((dict(rate=10), "moving"), (dict(meas=30), "small angle"), (dict(v=13), "fast"), (dict(lat=False), "not engaged")):
    g, p, clk = make(dict(cfg, arm_backoff_enable=False))
    for _ in range(60):
        g.update(kw.get("meas", 130) + 30, kw.get("meas", 130), kw.get("rate", 0.5), kw.get("v", 5.0), kw.get("lat", True), integ=1500)
    ok(not g.guard_active, f"guard: does not fire when {msg}")
# guard max time
g, p, clk = make(dict(cfg, arm_backoff_enable=False))
for _ in range(31 + 300):
    g.update(160, 130, 0.5, 5.0, True, integ=1500)
ok(not g.guard_active, "guard: times out after guard_max_s even if the integrator stays high")

# 6. arm backoff: 25 frames window, 20 % duty -> error ramps to 0, holds 1 s, ramps back over 0.5 s
g, p, clk = make(dict(cfg, guard_enable=False))
for i in range(25):
    o = g.update(150, 100, 0, 4.0, True, arm=(i % 4 == 0))   # 7/25 = 28 % duty
ok(abs(o - 100.0) < 1e-9 and g.status["stage"] == "backoff", "backoff: error forced to 0 once duty >= 20 %")
for _ in range(99):
    o = g.update(150, 100, 0, 4.0, True, arm=False)
ok(abs(o - 100.0) < 1e-9, "backoff: still held at 0 just before 1 s")
mids = [g.update(150, 100, 0, 4.0, True, arm=False) for _ in range(60)]
ok(any(100.5 < m < 107.5 for m in mids) and abs(mids[-1] - 108.0) < 1e-9, "backoff: ramps back to the full cap over 0.5 s")
g, p, clk = make(dict(cfg, guard_enable=False))
for i in range(100):
    o = g.update(150, 100, 0, 4.0, True, arm=(i % 10 == 0))   # 10 % duty
ok(abs(o - 108.0) < 1e-9, "backoff: 10 % duty does not trigger")

# 7. legacy keys in LEGACY reproduce today's behaviour exactly
ok(LEGACY["cap_deg_low"] == LEGACY["cap_deg_high"] == 3.0 and not LEGACY["guard_enable"] and not LEGACY["arm_backoff_enable"],
   "legacy defaults = 3 deg flat, guard off, backoff off")
print("ALL PASS")
