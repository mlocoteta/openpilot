#!/usr/bin/env python
"""Fork-side angle-error cap + stall-unwind guard + arm-burst backoff, all LIVE-TUNABLE.

2017 Accord EPS (39990-T2F-L310) running the angle mod (15bD) + our caves.

WHAT IT DOES
------------
The fork sends the EPS an angle command on 0xE4. Today it is always measured angle +/- 3.0 deg
(EVIDENCE, routes 73/77), so the in-EPS angle loop only ever sees a 3 deg error and has to climb on its
integrator. This module replaces that fixed cap with three stages, each driven by a settings file:

  1. CAP      error = clamp(target - measured, +/-cap(v)), cap interpolated over vEgo.
  2. GUARD    stall-unwind (spec: reports/2026-12-14-eps-reset-cause.md section 5, item 1).
              Trigger: |rate| < guard_rate_dps AND |angle| > guard_angle_deg AND v < guard_v_max
                       AND |0x6A2 integrator| >= guard_integ_on, held for guard_dwell_s.
              Action:  command = measured angle, bled guard_bleed_deg toward centre, until
                       |integrator| < guard_integ_off (or guard_max_s elapses).
  3. BACKOFF  arm-burst backoff (same report, item 2). If the 0x6A5 B7 arm bit duty over
              arm_window_s >= arm_duty, the error cap ramps to 0 and holds for arm_hold_s, then ramps
              back over arm_ramp_s.

It only ever REDUCES |commanded - measured| relative to `target`; it never adds error past the cap and
never changes the error's sign (except the guard's small bleed toward centre).

HOW TO UNDO / TUNE WITHOUT A REBUILD
------------------------------------
Settings live in a plain JSON file on the device (default /data/t2f_tune.json). It is re-read whenever
its mtime changes (checked at most once per second). Edit it over ssh, e.g.

    echo '{"cap_deg_low": 3, "cap_deg_high": 3, "guard_enable": false, "arm_backoff_enable": false}' \
        > /data/t2f_tune.json

  * File missing, unreadable, or malformed  -> LEGACY behaviour: flat 3.0 deg cap, guard off, backoff
    off. That is bit-for-bit today's cap. A bad edit can never leave the car on a half-parsed config:
    the whole file is rejected and the previous good config is kept (legacy if there was none).
  * Unknown keys are ignored; missing keys take the legacy default; every value is clamped to a hard
    range (see LIMITS) so a typo cannot command, e.g., a 300 deg cap.

STATUS FOR LOGGING
------------------
`self.status` is a dict refreshed every update(): requested error, sent error, active cap, which stage
is limiting, guard/backoff state, config generation. Put it on the wire/log so a drive shows whether the
new cap was actually in force (the reset report asks for requested-vs-sent on every frame).

EVIDENCE vs BELIEF
------------------
EVIDENCE: the 3 deg cap, the integrator wind rate (~1000-1200 counts/s at stall), the guard thresholds'
exposure on route 73 (true 3.7 s of 351 s; integrator crossed 1000 1.3-1.4 s before the seg 2/83 resets),
the arm bit location (0x6A5 B7 bit 3, every mode).
BELIEF: that a larger low-speed cap moves the wheel further before the hold clamp (~11.2k) pins it, and
that the guard/backoff reduce resets. The V15 drive is the test.
"""
import json
import os
import time

DT = 0.01  # carcontroller runs at 100 Hz

LEGACY = {
    # cap vs speed: cap_deg_low at/below cap_v_low, cap_deg_high at/above cap_v_high, linear between
    "cap_deg_low": 3.0,
    "cap_deg_high": 3.0,
    "cap_v_low": 8.0,
    "cap_v_high": 12.0,
    # stall-unwind guard
    "guard_enable": False,
    "guard_rate_dps": 3.0,
    "guard_angle_deg": 40.0,
    "guard_v_max": 12.0,
    "guard_integ_on": 1000,
    "guard_integ_off": 300,
    "guard_dwell_s": 0.3,
    "guard_bleed_deg": 0.5,
    "guard_max_s": 3.0,
    # arm-burst backoff
    "arm_backoff_enable": False,
    "arm_duty": 0.20,
    "arm_window_s": 0.25,
    "arm_hold_s": 1.0,
    "arm_ramp_s": 0.5,
}

# hard ranges: (min, max). Anything outside is clamped, so a typo cannot produce a huge cap.
LIMITS = {
    "cap_deg_low": (0.0, 15.0),
    "cap_deg_high": (0.0, 15.0),
    "cap_v_low": (0.0, 40.0),
    "cap_v_high": (0.0, 40.0),
    "guard_rate_dps": (0.0, 30.0),
    "guard_angle_deg": (0.0, 500.0),
    "guard_v_max": (0.0, 40.0),
    "guard_integ_on": (0, 32767),
    "guard_integ_off": (0, 32767),
    "guard_dwell_s": (0.0, 5.0),
    "guard_bleed_deg": (0.0, 3.0),
    "guard_max_s": (0.1, 10.0),
    "arm_duty": (0.0, 1.0),
    "arm_window_s": (0.05, 2.0),
    "arm_hold_s": (0.0, 5.0),
    "arm_ramp_s": (0.0, 5.0),
}

DEFAULT_PATH = "/data/t2f_tune.json"

# fork (2026-12-15, Mat's "override re-engage hysteresis + telemetry modes 10/11 alternation" handoff): the same file also
# carries the fork's own rearm_* / tele_* settings. They never switch the effort chain: only a file holding at least one
# angle-cap-guard key (any key of LEGACY: cap_*, guard_*, arm_backoff_* and the backoff's arm_* tuning) hands the effort
# limit to AngleCapGuard (TuneFile.loaded). A file with only rearm_* / tele_* / chop_* keys leaves the legacy chain in force.
FORK_DEFAULTS = {
    "rearm_enable": True,       # false = today's immediate re-engage after an override drop
    "rearm_trigger_tq": 90.0,   # |steeringTorque| in the 0.1 s before the drop that marks it as a driver override
    "rearm_tq": 60.0,           # |steeringTorque| must stay below this...
    "rearm_hold_s": 0.5,        # ...for this long before lateral is requested again
    "tele_modes": (10, 11),     # the 0x6A5 mode cycle (V15-CHOPSRC); [10] = route 7c's single mode-10 select
    "tele_period_s": 0.25,      # time per mode
    # chop recovery (2026-12-15, meps/v15.ChopRecovery): what follows an arm-drop (P64 fault-pin chatter) pause.
    # {"chop_enable": false} = the 7d behaviour exactly (1 s pause, today's arm window, no ramp-in).
    "chop_enable": True,
    "chop_fresh_window": True,       # the 100 ms arm window ends now (no re-trip on the old burst's tail)
    "chop_ramp_enable": True,        # first engagement after a pause: trajectory rate / accel limit ramps in
    "chop_ramp_s": 0.5,              # ... linearly to full over this long
    "chop_ramp_start_frac": 0.3,     # ... from this fraction of normal
    "chop_escalate_enable": True,    # a trip soon after a pause pauses longer
    "chop_escalate_window_s": 2.0,   # "soon": within this long after the previous pause ended
    "chop_escalate_factor": 2.0,     # pause x this per repeat (1 -> 2 -> 3 s with the cap)
    "chop_escalate_max_s": 3.0,      # longest pause
    "chop_escalate_reset_s": 5.0,    # this long after a pause with no trip: back to 1 s
    # 2026-12-15 late (route 7e: hands-off P64 bursts at 12-18.5 m/s): the arm-drop pause runs below this speed with chop
    # on (today's gate 12 m/s with chop off); {"chop_max_speed": 12} = the 7e behaviour
    "chop_max_speed": 25.0,
    # settle before re-engage (meps/v15.SettleGate): after an arm-drop pause or a rearm hold, lateral waits until
    # |steering rate| < settle_rate and |steering torque| < settle_tq have held for settle_s. {"settle_enable": false} = today
    "settle_enable": True,
    "settle_rate": 120.0,
    "settle_tq": 60.0,
    "settle_s": 0.2,
}
FORK_BOOLS = ("rearm_enable", "chop_enable", "chop_fresh_window", "chop_ramp_enable", "chop_escalate_enable",
              "settle_enable")
FORK_LIMITS = {
    "rearm_trigger_tq": (0.0, 500.0),
    "rearm_tq": (0.0, 500.0),
    "rearm_hold_s": (0.0, 3.0),
    "tele_period_s": (0.1, 5.0),
    "chop_ramp_s": (0.05, 2.0),
    "chop_ramp_start_frac": (0.05, 1.0),
    "chop_escalate_window_s": (0.0, 10.0),
    "chop_escalate_factor": (1.0, 4.0),
    "chop_escalate_max_s": (1.0, 5.0),
    "chop_escalate_reset_s": (0.5, 30.0),
    "chop_max_speed": (0.0, 40.0),
    "settle_rate": (5.0, 500.0),
    "settle_tq": (5.0, 500.0),
    "settle_s": (0.0, 2.0),
}
TELE_CYCLE_MODES = (10, 11)     # the only modes the cycle may hold (0xE4 byte 3 0xBA / 0xBB)


def has_acg_keys(raw):
    """True when the file holds at least one angle-cap-guard key (that, and only that, selects the acg chain)."""
    return isinstance(raw, dict) and any(k in LEGACY for k in raw)


def parse_fork_config(raw):
    """The fork's rearm_* / tele_* / chop_* keys: a full, range-clamped dict, or raise ValueError (the whole file is then
    rejected)."""
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")
    cfg = dict(FORK_DEFAULTS)
    for k in FORK_BOOLS:
        if k in raw:
            if not isinstance(raw[k], bool):
                raise ValueError(f"{k} must be true/false")
            cfg[k] = raw[k]
    for k, (lo, hi) in FORK_LIMITS.items():
        if k not in raw:
            continue
        v = raw[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
            raise ValueError(f"{k} must be a number")
        cfg[k] = float(_clip(v, lo, hi))
    if "tele_modes" in raw:
        m = raw["tele_modes"]
        if (not isinstance(m, list) or not 1 <= len(m) <= 8 or
                any(isinstance(x, bool) or not isinstance(x, int) or x not in TELE_CYCLE_MODES for x in m)):
            raise ValueError("tele_modes must be a list of 10 / 11 (1-8 entries)")
        cfg["tele_modes"] = tuple(m)
    return cfg


def _clip(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def parse_config(raw):
    """Return a full, range-clamped config from a dict, or raise ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")
    cfg = dict(LEGACY)
    for k, default in LEGACY.items():
        if k not in raw:
            continue
        v = raw[k]
        if isinstance(default, bool):
            if not isinstance(v, bool):
                raise ValueError(f"{k} must be true/false")
            cfg[k] = v
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:  # rejects NaN
            raise ValueError(f"{k} must be a number")
        lo, hi = LIMITS[k]
        v = _clip(v, lo, hi)
        cfg[k] = int(v) if isinstance(default, int) else float(v)
    if cfg["cap_v_high"] < cfg["cap_v_low"]:
        cfg["cap_v_high"] = cfg["cap_v_low"]
    if cfg["guard_integ_off"] > cfg["guard_integ_on"]:
        cfg["guard_integ_off"] = cfg["guard_integ_on"]
    return cfg


class TuneFile:
    """Mtime-polled JSON settings. Keeps the last good config; legacy if none ever loaded."""

    def __init__(self, path=DEFAULT_PATH, poll_s=1.0, clock=time.monotonic):
        self.path = path
        self.poll_s = poll_s
        self.clock = clock
        self.cfg = dict(LEGACY)
        self.generation = 0       # bumps on every successful (re)load
        self.error = None         # last parse error, for logging
        # fork (2026-12-14): True while a file's config is in force (a good parse, file still present). The fork's
        # 0xE4 path only hands the effort limit to AngleCapGuard while this is True; otherwise today's chain runs.
        # 2026-12-15: ... and the file holds at least one angle-cap-guard key (has_acg_keys); a rearm_* / tele_* only
        # file is `present` (its fork settings apply) but not `loaded`.
        self.loaded = False
        self.present = False
        self.fork = dict(FORK_DEFAULTS)
        self._mtime = None
        self._next_poll = -1e9
        self.poll(force=True)

    def poll(self, force=False):
        now = self.clock()
        if not force and now < self._next_poll:
            return self.cfg
        self._next_poll = now + self.poll_s
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            if self._mtime is not None:   # file was deleted -> back to legacy
                self.cfg, self._mtime, self.error = dict(LEGACY), None, None
                self.loaded = self.present = False
                self.fork = dict(FORK_DEFAULTS)
                self.generation += 1
            return self.cfg
        if mtime == self._mtime:
            return self.cfg
        self._mtime = mtime
        try:
            with open(self.path, "r") as f:
                raw = json.load(f)
            cfg, fork = parse_config(raw), parse_fork_config(raw)
            self.cfg, self.fork = cfg, fork
            self.loaded = has_acg_keys(raw)
            self.present = True
            self.error = None
            self.generation += 1
        except (OSError, ValueError) as e:   # json.JSONDecodeError is a ValueError
            self.error = str(e)[:120]         # keep previous good cfg
        return self.cfg


class AngleCapGuard:
    def __init__(self, tune=None):
        self.tune = tune if tune is not None else TuneFile()
        self._dwell = 0.0
        self.guard_active = False
        self._guard_t = 0.0
        self._arm_hist = []          # recent arm bits, newest last
        self._backoff_t = None       # time since backoff started, None = inactive
        self.status = {}

    def _cap_for_speed(self, c, v):
        lo, hi = c["cap_v_low"], c["cap_v_high"]
        if v <= lo or hi <= lo:
            return c["cap_deg_low"] if v <= lo else c["cap_deg_high"]
        if v >= hi:
            return c["cap_deg_high"]
        f = (v - lo) / (hi - lo)
        return c["cap_deg_low"] + f * (c["cap_deg_high"] - c["cap_deg_low"])

    def _backoff_scale(self, c, arm):
        """1.0 = no backoff, 0.0 = full backoff (error forced to 0)."""
        if not c["arm_backoff_enable"]:
            self._arm_hist.clear()
            self._backoff_t = None
            return 1.0
        n = max(1, int(round(c["arm_window_s"] / DT)))
        self._arm_hist.append(1 if arm else 0)
        del self._arm_hist[:-n]
        duty = sum(self._arm_hist) / n
        if duty >= c["arm_duty"] and len(self._arm_hist) == n:
            self._backoff_t = 0.0                      # (re)start: hold from now
        if self._backoff_t is None:
            return 1.0
        t = self._backoff_t
        self._backoff_t += DT
        if t < c["arm_hold_s"]:
            return 0.0
        r = c["arm_ramp_s"]
        if r <= 0 or t >= c["arm_hold_s"] + r:
            self._backoff_t = None
            return 1.0
        return (t - c["arm_hold_s"]) / r

    def _guard(self, c, lat_active, angle, rate, v, integ):
        if not (c["guard_enable"] and lat_active):
            self._dwell, self.guard_active, self._guard_t = 0.0, False, 0.0
            return False
        if self.guard_active:
            self._guard_t += DT
            if abs(integ) < c["guard_integ_off"] or self._guard_t >= c["guard_max_s"]:
                self.guard_active, self._guard_t, self._dwell = False, 0.0, 0.0
            return self.guard_active
        cond = (abs(rate) < c["guard_rate_dps"] and abs(angle) > c["guard_angle_deg"]
                and v < c["guard_v_max"] and abs(integ) >= c["guard_integ_on"])
        self._dwell = self._dwell + DT if cond else 0.0
        if self._dwell >= c["guard_dwell_s"] - 1e-9:
            self.guard_active, self._guard_t = True, 0.0
        return self.guard_active

    def update(self, target_deg, measured_deg, rate_dps, v_ego, lat_active, integ=0, arm=False):
        """Return the angle (deg) to put on 0xE4.

        target_deg   : the fork's desired wheel angle (before any cap)
        measured_deg : measured steering angle (same frame/sign convention as target)
        rate_dps     : measured steering rate, deg/s
        v_ego        : m/s
        lat_active   : CC.latActive
        integ        : 0x6A2 angle-loop integrator (signed counts); 0 if not decoded
        arm          : 0x6A5 B7 bit 3 (P64 arm), bool
        """
        c = self.tune.poll()
        req_err = target_deg - measured_deg
        cap = self._cap_for_speed(c, v_ego)
        scale = self._backoff_scale(c, arm) if lat_active else 1.0
        guard = self._guard(c, lat_active, measured_deg, rate_dps, v_ego, integ)

        if guard:
            # hold the measured angle, nudged toward centre: never push further into the stall
            bleed = c["guard_bleed_deg"]
            err = -bleed if measured_deg > 0 else bleed if measured_deg < 0 else 0.0
            stage = "guard"
        else:
            eff_cap = cap * scale
            err = _clip(req_err, -eff_cap, eff_cap)
            stage = "backoff" if scale < 1.0 else ("cap" if err != req_err else "none")

        self.status = {
            "req_err": req_err, "sent_err": err, "cap": cap, "scale": scale,
            "stage": stage, "guard": guard, "gen": self.tune.generation,
            "cfg_err": self.tune.error,
        }
        return measured_deg + err
