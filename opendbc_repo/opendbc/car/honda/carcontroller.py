import math
import numpy as np
from opendbc.car import ACCEL_MAX_TAKEOFF

from opendbc.can import CANPacker
from opendbc.car import Bus, DT_CTRL, rate_limit, make_tester_present_msg, structs
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda import hondacan
from opendbc.car.honda.angle_profiles import angle_profile
from opendbc.car.honda.honda_meps_angle_mode import ENGAGE_FADE_S, AngleModeSender, angle_mode
from opendbc.car.honda.meps import protocol as meps_protocol
from opendbc.car.honda.meps.cmd_lowpass import CmdLowpass
from opendbc.car.honda.meps.stall_guard import StallGuard
from opendbc.car.honda.meps.dwell_limit import LOG_EVERY_S as DWELL_LOG_EVERY_S, DwellLimiter, dwell_limit_car
from opendbc.car.honda.meps.torque_mult import CODE_FACTOR, LOG_EVERY_S as MULT_LOG_EVERY_S, TorqueMult
from opendbc.car.honda.meps.telemetry import MODE_NAMES as TELE_MODE_NAMES, TeleSelect, decode_6a5_v12, tag_mode as tele_tag_mode
from opendbc.car.honda.meps.boost import Boost, Mode9Monitor, schedule_byte3
from opendbc.car.honda.meps.v15 import (AcgLog, ArmDrop, Byte3Log, CapLog, ChopRecovery, EngageLog, Mode10Monitor, RearmHold,
                                        SettleGate,
                                         StuckBackoff, TELE_CONFIRM_S, TeleCycle)
from opendbc.car.honda.angle_cap_guard import FORK_DEFAULTS, AngleCapGuard
from opendbc.car.carlog import carlog
from opendbc.car.honda.accord_mvl_stock import AccordMvlStock, qualified as mvl_stock_qualified
from opendbc.car.honda.bcan_blinker import BcanBlinker
from opendbc.car.honda.modified_eps import below_min_steer_speed, current_settings
from opendbc.car.honda.nidec_interceptor import NidecInterceptor, create_command, qualified as interceptor_qualified
from opendbc.car.honda.bosch_longitudinal import BoschLongitudinal, qualified as bosch_long_qualified
from opendbc.car.honda import pcm_acc
from opendbc.car.honda.cruise_brake_deadband import CruiseBrakeDeadband
from opendbc.car.honda.nidec_brake_scale import NIDEC_ACCEL_PER_UNIT, nidec_brake_accel_per_unit
from opendbc.car.honda.torque_interceptor import TI_LIMITS, TorqueInterceptor, create_ti_steering_control, ti_qualified
from opendbc.car.honda.ssv3 import Ssv3Controller, ssv3_qualified, ssv3_steer_command
from opendbc.car.honda.values import CAR, CruiseButtons, HondaFlags, CarControllerParams
from opendbc.car.interfaces import CarControllerBase
from opendbc.car.lateral import apply_steer_angle_limits_vm
from opendbc.car.vehicle_model import VehicleModel

# STEER_STATUS values panda's stock-AOL policy steers on (honda_stock_aol.h eps_lateral, non-TJA); any other withdraws lateral
EPS_STATUS_LATERAL_OK = (0, 3, 4)
B7_LOG_EVERY_S = 30.0   # 0x6A5 B7 arm / engage counts, one carlog line per this long
RESTART_DEG = 5.0       # override release: the sent angle this far from the wheel -> one STANDBY frame, restart from the wheel

VisualAlert = structs.CarControl.HUDControl.VisualAlert
LongCtrlState = structs.CarControl.Actuators.LongControlState
SteerControlType = structs.CarParams.SteerControlType


def compute_gb_honda_bosch(accel, speed):
  # TODO returns 0s, is unused
  return 0.0, 0.0


def compute_gb_honda_nidec(accel, speed, brake_accel_per_unit=NIDEC_ACCEL_PER_UNIT):
  # brake_accel_per_unit scales the brake side only (opendbc/car/honda/nidec_brake_scale.py); gas stays at 4.8
  creep_brake = 0.0
  creep_speed = 2.3
  creep_brake_value = 0.15
  if speed < creep_speed:
    creep_brake = (creep_speed - speed) / creep_speed * creep_brake_value
  gb = float(accel) / NIDEC_ACCEL_PER_UNIT - creep_brake
  gb_brake = float(accel) / brake_accel_per_unit - creep_brake
  return np.clip(gb, 0.0, 1.0), np.clip(-gb_brake, 0.0, 1.0)


# A Nidec hybrid's COMPUTER_BRAKE_HYBRID reaches 320, the stock ACC camera's own ceiling (00000042--6d427003af segs
# 5/10). Under the Nidec 255 the Clarity's hardest braking was ~-2.7 m/s2, mostly regen, against a -3.5 plan
# (00000047--ac3b1f5def seg 6, the driver finished the stop at -6 to -9).
# The command is the inverse of the Clarity's measured brake curve (aEgo 0.15 s after the command, openpilot braking
# alone, 00000042/43/47): regen alone and linear to ~52, a knee where regen saturates (~10k on 0x183) and friction
# starts, then friction carries the rest. Decel = -1.24e-4*regen - 1.47*pressure - 0.34 explains 93% of it; the top
# knot (320 <-> 3.3 m/s2) is that fit extrapolated (3.3-3.8 by speed), placed so -4.0 less wind_brake reaches the
# ceiling up to ~75 mph.
# The brake fraction (accel / 4.8, after wind_brake) is read as the brake's share of the decel in m/s2.
HYBRID_DECEL_BP = [0.0, 0.3, 0.7, 1.0, 1.27, 1.5, 1.7, 1.85, 2.2, 2.55, 2.7, 3.3]
HYBRID_COMMAND_V = [0.0, 8.0, 22.0, 38.0, 52.0, 95.0, 112.0, 130.0, 150.0, 170.0, 200.0, 320.0]
HYBRID_BRAKE_MAX = 320


def hybrid_brake_command(brake_fraction: float, v_ego: float = 10.0) -> int:
  measured = float(np.interp(brake_fraction * 4.8, HYBRID_DECEL_BP, HYBRID_COMMAND_V))
  # The curve was measured at 5-35 mph. Below ~3 mph regen fades out and the brake is all friction, so the road-tested
  # linear command (fraction * 256, the final-stop and hold behavior of 00000039/3a/3b) stays a floor, fading by ~7 mph.
  linear_floor = brake_fraction * 256.0 * float(np.interp(v_ego, [1.3, 3.0], [1.0, 0.0]))
  return int(np.clip(max(measured, linear_floor), 0, HYBRID_BRAKE_MAX))


def compute_gas_brake(accel, speed, CP):
  if CP.flags & HondaFlags.BOSCH:
    return compute_gb_honda_bosch(accel, speed)
  else:
    return compute_gb_honda_nidec(accel, speed)


# TODO not clear this does anything useful
def actuator_hysteresis(brake, braking, brake_steady):
  # hyst params
  brake_hyst_on = 0.02    # to activate brakes exceed this value
  brake_hyst_off = 0.005  # to deactivate brakes below this value
  brake_hyst_gap = 0.01   # don't change brake command for small oscillations within this value

  # *** hysteresis logic to avoid brake blinking. go above 0.1 to trigger
  if (brake < brake_hyst_on and not braking) or brake < brake_hyst_off:
    brake = 0.
  braking = brake > 0.

  # for small brake oscillations within brake_hyst_gap, don't change the brake command
  if brake == 0.:
    brake_steady = 0.
  elif brake > brake_steady + brake_hyst_gap:
    brake_steady = brake - brake_hyst_gap
  elif brake < brake_steady - brake_hyst_gap:
    brake_steady = brake + brake_hyst_gap
  brake = brake_steady

  return brake, braking, brake_steady


def brake_pump_hysteresis(apply_brake, apply_brake_last, last_pump_ts, ts):
  pump_on = False

  # reset pump timer if:
  # - there is an increment in brake request
  # - we are applying steady state brakes and we haven't been running the pump
  #   for more than 20s (to prevent pressure bleeding)
  if apply_brake > apply_brake_last or (ts - last_pump_ts > 20. and apply_brake > 0):
    last_pump_ts = ts

  # once the pump is on, run it for at least 0.2s
  if ts - last_pump_ts < 0.2 and apply_brake > 0:
    pump_on = True

  return pump_on, last_pump_ts


def process_hud_alert(hud_alert):
  alert_fcw = False
  alert_steer_required = False

  # Make sure FCW is prioritized over steering required
  # TODO: implement separate available LDW alert
  if hud_alert == VisualAlert.fcw:
    alert_fcw = True
  elif hud_alert in (VisualAlert.steerRequired, VisualAlert.ldw):
    alert_steer_required = True

  return alert_fcw, alert_steer_required


class CarController(CarControllerBase):
  def __init__(self, dbc_names, CP):
    super().__init__(dbc_names, CP)
    self.packer = CANPacker(dbc_names[Bus.pt])
    self.params = CarControllerParams(CP)
    self.CAN = hondacan.CanBus(CP)
    self.bosch_longitudinal = BoschLongitudinal(CP, self.params) if bosch_long_qualified(CP) else None
    self.bosch_learning_params = None
    self.nidec_interceptor = NidecInterceptor(CP) if interceptor_qualified(CP) else None
    self.interceptor_learning_params = None
    self.accord_mvl_stock = AccordMvlStock() if mvl_stock_qualified(CP) else None
    # B-CAN turn signals (body harness with B-CAN gateway): the BCM holds the lamp for the
    # lane change and cancels it after. The toggle is attached from openpilot (bcan_blinker_settings)
    self.bcan_blinker = BcanBlinker() if CP.flags & HondaFlags.HAS_BSM else None
    self.bcan_blinker_settings = None
    self.ti = TorqueInterceptor(CP) if ti_qualified(CP) else None
    # Accord 9G pedal long: hold the friction brake off at a steady cruise (set-speed brake taps). card.py feeds it the
    # plan (starpilot/car/honda/cruise_brake_caller.py); None on every other car.
    self.cruise_brake_deadband = (CruiseBrakeDeadband() if self.nidec_interceptor is not None and
                                  CP.carFingerprint == CAR.HONDA_ACCORD_9G else None)
    # 9G SSV3 board: firmware-3 option bits in 0xE4, only once firmware 3 is seen (opendbc/car/honda/ssv3.py).
    # Never on the TI path (0xE4 carries zero torque there).
    self.ssv3 = Ssv3Controller() if ssv3_qualified(CP) and self.ti is None else None
    self.ssv3_last_nonzero = 0
    self.tja_control = bool(CP.flags & HondaFlags.BOSCH_TJA_CONTROL)
    # angle mode (protocol v3, build 0x15, meps/protocol.py): a profile car (angle_profiles.py) is linear from the
    # start, with the sender's limits from panda's row for it
    # T2F Accord (build 0x15) only: the reset-lockout experiment's effort dwell limit (meps/dwell_limit.py)
    self.dwell_limiter = DwellLimiter() if dwell_limit_car(CP) else None
    # same car: the anti-stall arm guard (meps/stall_guard.py), on unless /data/HondaEpsStallGuard is "0"
    self.stall_guard = StallGuard() if self.dwell_limiter is not None else None
    self.angle_sender = AngleModeSender(angle_profile(CP), self.dwell_limiter, self.stall_guard) if angle_mode(CP) else None
    # same car, V15 fork side (meps/v15.py, 2026-12-14): stuck-wheel back-off, arm-chatter request drop, clean restart after
    # an override, engage / effort-cap / byte-3 / mode-10-11 logs. The EPS-silence and diag-traffic watches live in CarState.
    self.v15 = self.dwell_limiter is not None and self.angle_sender is not None
    self.stuck = StuckBackoff() if self.v15 else None
    if self.v15:
      self.angle_sender.stuck = self.stuck
    # same car (2026-12-14): Mat's live-tunable effort cap / stall-unwind guard / arm-burst backoff (angle_cap_guard.py,
    # settings /data/t2f_tune.json). Without the file the 0xE4 frame is today's and the module only reports (AcgLog).
    self.angle_guard = AngleCapGuard() if self.v15 else None
    self.acg_log = AcgLog() if self.v15 else None
    if self.v15:
      self.angle_sender.angle_guard = self.angle_guard
    self.arm_drop = ArmDrop() if self.v15 else None
    # same car (2026-12-15, chop recovery, meps/v15.ChopRecovery): the arm-drop pause's window / ramp-in / escalation,
    # /data/t2f_tune.json chop_* (on with no file; {"chop_enable": false} = 7d's behaviour)
    self.chop = ChopRecovery() if self.v15 else None
    # same car (2026-12-15 late, route 7e): after an arm-drop pause or a rearm hold, no re-engage until the wheel rate has
    # been low for settle_s (meps/v15.SettleGate, /data/t2f_tune.json settle_*; {"settle_enable": false} = today)
    self.settle = SettleGate() if self.v15 else None
    self.engage_log = EngageLog() if self.v15 else None
    self.cap_log = CapLog() if self.v15 else None
    self.byte3_log = Byte3Log() if self.v15 else None
    self.mode10 = Mode10Monitor() if self.v15 else None
    # same car (2026-12-15, Mat's handoff): no re-engage after a driver-override drop until the wheel torque has been low
    # for rearm_hold_s (meps/v15.RearmHold), and the 0x6A5 mode 10 / 11 alternation (meps/v15.TeleCycle); both set from
    # /data/t2f_tune.json rearm_* / tele_* (angle_cap_guard.FORK_DEFAULTS), which never switch the effort chain
    self.rearm = RearmHold() if self.v15 else None
    self.tele_cycle = TeleCycle() if self.v15 else None
    self.tele_cycle_config = None
    self.v15_reason = ""
    self.v15_pressed = False
    self.v15_silence_returns = 0
    self.v15_zero_speed_logged = None
    self.dwell_episode = None   # (start frame, peak accumulator, lowest ceiling) of the limiting episode in progress
    # same car (T2F Accord, angle mode): the EPS torque multiplier code in 0xE4 byte 3 (meps/torque_mult.py); byte 3 stays
    # 0x00 (today's frame) unless the operator flag file exists
    self.torque_mult = TorqueMult() if self.dwell_limiter is not None else None
    # same car, EPS firmware V12/V13: the 0x6A5 telemetry mode, picked once per drive (meps/telemetry.py), selected over byte 3
    # (0xB0 | mode) once the SSV3 board has latched, and re-selected whenever the 0x6A5 tag shows another mode (an EPS reset)
    self.tele = TeleSelect() if self.dwell_limiter is not None else None
    # same car, EPS firmware V13-BOOST (fork interface spec 2026-12-13): the opt-in authority boost (meps/boost.py), 0xC1
    # streamed over byte 3 in the low-speed / small-angle window; off unless /data/HondaEpsBoost is 1-3. Byte 3 is picked per
    # frame by boost.schedule_byte3 (select > boost > 0xC0 clear > 0x00). The raw multiplier 0xA0 | code is never sent.
    self.boost = Boost() if self.dwell_limiter is not None else None
    self.mode9 = Mode9Monitor() if self.boost is not None else None
    self.mode8_last = None
    self.mode8_baseline = None     # B6 on the drive's first mode-8 frame
    self.mode8_after_reset = None  # set by an EPS reset: the next mode-8 frame is logged as its B6 evidence
    self.mode8_reset_count = None
    self.mode8_prev_mode = None
    self.b7_stats = [0, 0, 0, 0]   # frames, engaged, armed while engaged, armed while not engaged (since the last line)
    self.b7_log_s = 0.0
    self.eps_status_stops = 0
    self.eps_status_log_frame = 0
    self.mult_ignored_logged = False
    self.boost_config = None
    self.tele_config = None
    self.tele_diag_ts = 0
    self.mult_config = None     # (requested code, trim) last logged
    # same car: the steering command low-pass before the sender (meps/cmd_lowpass.py), on unless /data/HondaEpsCmdLowpass is "0"
    self.cmd_lowpass = CmdLowpass() if self.dwell_limiter is not None else None
    self.lowpass_config = None  # (on, cutoff Hz) last logged
    self.mult_log_frame = 0
    self.apply_angle_raw = 0
    self.modified_eps_settings = None   # openpilot attaches the angle-mode settings (Min Steer Speed, rate limit)
    # Clarity with an interceptor: the PCM stays in ACC while openpilot is engaged (honda/pcm_acc.py)
    self.keep_pcm_acc = pcm_acc.qualified(CP)
    self.standstill_hold = pcm_acc.StandstillHold()

    # m/s^2 per friction brake unit: 3.6 on the Accord 9G (6.x F06 brake half), stock 4.8 on every other Nidec.
    # Friction brake only: the pedal interceptor and the PCM speed target keep the stock 4.8 brake term.
    self.brake_accel_per_unit = (NIDEC_ACCEL_PER_UNIT if CP.flags & HondaFlags.BOSCH else
                                 nidec_brake_accel_per_unit(CP.carFingerprint))

    self.braking = False
    self.brake_steady = 0.
    self.brake_last = 0.
    self.apply_brake_last = 0
    self.last_pump_ts = 0.
    self.stopping_counter = 0

    self.accel = 0.0
    self.speed = 0.0
    self.gas = 0.0
    self.brake = 0.0
    self.last_torque = 0.0
    # frames the driver has been turning the wheel (+) or let go (-), for the cluster lanes
    self.override_frames = 0

    # Accord angle-loop EPS (interface.py sets steerControlType = angle)
    # (the Clarity / angle-profile angle mode also steers by angle, through its own sender self.angle_sender; this path is
    # keyed on the Accord firmware flag so the two never mix)
    self.angle_mode = CP.steerControlType == SteerControlType.angle and bool(CP.flags & HondaFlags.EPS_ANGLE_LOOP_FW)
    self.VM = VehicleModel(CP) if self.angle_mode else None
    self.apply_angle_last = None  # None until the first frame seeds the limiter from the wheel

  def _log_dwell(self, CS) -> None:
    """carlog (cloudlog -> rlog) lines for the dwell limiter: at the start of a limiting episode (the ceiling binds), every
    DWELL_LOG_EVERY_S while it lasts, and when the ceiling lifts. Enough to re-size its thresholds from one drive."""
    d = self.dwell_limiter
    binding = math.isfinite(d.ceiling)
    wheel = float(CS.out.steeringAngleDeg)
    if binding:
      if self.dwell_episode is None:
        self.dwell_episode = [self.frame, d.acc_s, d.ceiling]
        carlog.warning(f"EPS dwell limit on: acc {d.acc_s:.2f} s, ceiling {d.ceiling:.1f} deg, wheel {wheel:.1f} deg, "
                       f"v_ego {CS.out.vEgo:.1f} m/s")
      else:
        ep = self.dwell_episode
        ep[1], ep[2] = max(ep[1], d.acc_s), min(ep[2], d.ceiling)
        if (self.frame - ep[0]) % max(1, round(DWELL_LOG_EVERY_S / DT_CTRL)) == 0:
          carlog.warning(f"EPS dwell limit: acc {d.acc_s:.2f} s, ceiling {d.ceiling:.1f} deg, limited {int(d.limited)}, "
                         f"wheel {wheel:.1f} deg, out {self.angle_sender.out_angle:.1f} deg")
    elif self.dwell_episode is not None:
      ep = self.dwell_episode
      carlog.warning(f"EPS dwell limit off: {(self.frame - ep[0]) * DT_CTRL:.2f} s, peak acc {ep[1]:.2f} s, "
                     f"lowest ceiling {ep[2]:.1f} deg")
      self.dwell_episode = None

  @staticmethod
  def _eps_arm(CS) -> bool | None:
    """The EPS anti-stall arm flag from the latest 0x6A5 (meps/limit_diag.py), None when unknown."""
    diag = getattr(CS, 'eps_limit_diag', None)
    return diag.arm() if diag is not None and diag.enabled else None

  @staticmethod
  def _eps_integ(CS) -> int:
    """The 0x6A2 angle-loop integrator (signed latch counts, meps/reset_watch.py), 0 when not decoded (not build 0x15)."""
    rw = getattr(CS, 'eps_reset_watch', None)
    return int(rw.integrator) if rw is not None and rw.active else 0

  def _log_lowpass(self, on: bool, hz: float) -> None:
    """carlog line for the command low-pass config at start and whenever it changes (tools/lateral/eps_reset_watch.py
    replays the filter offline from it)."""
    if (on, hz) != self.lowpass_config:
      self.lowpass_config = (on, hz)
      carlog.warning(f"EPS cmd lowpass config: {'on' if on else 'off'}, cutoff {hz:g} Hz")

  @staticmethod
  def _ssv3_ready(CS) -> bool:
    latch = getattr(CS, 'ssv3_latch', None)
    return True if latch is None else latch.ready

  def _eps_status_gate(self, CS, lkas_active: bool) -> bool:
    """T2F Accord: STANDBY on the very frame the EPS reports a status panda's stock-AOL policy does not steer on
    (STEER_STATUS not 0 / 3 / 4, e.g. 2 during a hard driver override). panda withdraws lateral on that 0x190 frame itself,
    while carState -> controlsd -> carControl drops latActive 1-3 frames later, so those DRIVE frames were blocked (route
    73: 95 rejected 0x4C frames, src 192, each one a 10 ms hole and a skipped counter at the EPS). Nothing else changes:
    the next frame with an OK status steers again exactly as it would have once latActive returned."""
    status = getattr(CS, 'eps_status_raw', 0)
    ok = status in EPS_STATUS_LATERAL_OK
    if lkas_active and not ok:
      self.eps_status_stops += 1
      if self.eps_status_stops == 1 or self.frame - self.eps_status_log_frame >= 500:
        self.eps_status_log_frame = self.frame
        carlog.warning(f"EPS status {status}: STANDBY this frame (panda withdraws lateral on it), stops {self.eps_status_stops}")
      return False
    return lkas_active

  def _v15_gate(self, CS, mset, lkas_active: bool) -> bool:
    """T2F Accord V15 fork side: the request is dropped while the EPS is silent, while a stuck-wheel hand-back or an arm
    drop holds it off, and for one frame on an override release whose sent angle has drifted from the wheel (the restart
    from the measured angle). CS.v15_handback carries the hand-back text so CarState faults it (alert names it)."""
    s = self.angle_sender
    if mset.zero_speed != self.v15_zero_speed_logged:
      self.v15_zero_speed_logged = mset.zero_speed
      carlog.warning(f"EPS zero-speed steering {'ON (/data/HondaEpsZeroSpeed)' if mset.zero_speed else 'off'}: Min Steer Speed "
                     f"{0 if mset.zero_speed else mset.min_steer_speed_mph} mph")
    self.stuck.tick()
    for line in self.stuck.logs:
      carlog.warning(line)
    self.stuck.logs.clear()
    diag = getattr(CS, 'eps_limit_diag', None)
    batch = diag.batch if diag is not None else []
    tag_ok = bool(diag is not None and diag.present and getattr(diag, 'tag_layout', True))
    ccfg = self._fork_cfg()
    dropping = self.arm_drop.step(batch, tag_ok and mset.arm_drop, s.sent_active, CS.out.vEgo, CS.out.steeringAngleDeg,
                                  drop_s=self.chop.drop_s(ccfg), fresh=self.chop.fresh(ccfg),
                                  max_speed=self.chop.max_speed(ccfg))
    for line in self.arm_drop.logs:
      carlog.warning(line)
    self.arm_drop.logs.clear()
    self.chop.after(ccfg, dropping, self.arm_drop.drops, float(CS.out.steeringAngleDeg), float(CS.out.vEgo))
    for line in self.chop.logs:
      carlog.warning(line)
    self.chop.logs.clear()
    silence = getattr(CS, 'eps_silence', None)
    silent = silence is not None and silence.silent
    handback = ("EPS stall: steering handed back" if self.stuck.handback else
                "EPS fault pin chatter: steering paused" if dropping and mset.arm_drop else "")
    CS.v15_handback = handback
    tq = float(CS.out.steeringTorque)
    self.rearm.observe(tq)
    rearm_hold = self.rearm.gate(self._fork_cfg(), tq)
    for line in self.rearm.logs:
      carlog.warning(line)
    self.rearm.logs.clear()
    paused = bool(dropping and mset.arm_drop)
    settle = self.settle.step(ccfg, float(CS.out.steeringRateDeg), paused or rearm_hold,
                              "chop" if paused else "rearm" if rearm_hold else "", float(CS.out.steeringAngleDeg),
                              float(CS.out.vEgo), tq)
    for line in self.settle.logs:
      carlog.warning(line)
    self.settle.logs.clear()
    if settle and self.settle.pending == "chop" and not handback:
      # the arm-drop pause's alert stays up while the wheel settles (same path: CarState faults it)
      handback = "EPS fault pin chatter: steering paused"
      CS.v15_handback = handback
    pressed = bool(CS.out.steeringPressed)
    release = self.v15_pressed and not pressed
    self.v15_pressed = pressed
    restart = (release and s.sent_active and lkas_active and
               abs(s.out_angle - float(CS.out.steeringAngleDeg)) > RESTART_DEG)
    if restart:
      carlog.warning(f"EPS override release: sent {s.out_angle:.1f} deg, wheel {float(CS.out.steeringAngleDeg):.1f} deg: one "
                     f"STANDBY frame, restart from the wheel")
    if silent:
      self.v15_reason = "EPS silent"
    elif handback:
      self.v15_reason = handback
    elif restart:
      self.v15_reason = "override release restart"
    elif rearm_hold and lkas_active:
      self.v15_reason = "EPS rearm hold"
    elif settle and lkas_active:
      self.v15_reason = "EPS settle hold"
    return bool(lkas_active and not silent and not handback and not restart and not rearm_hold and not settle)

  def _fork_cfg(self) -> dict:
    """/data/t2f_tune.json rearm_* / tele_* (the defaults with no file), polled by AngleCapGuard once a second."""
    return self.angle_guard.tune.fork if self.angle_guard is not None else FORK_DEFAULTS

  def _v15_after_sender(self, CS, sent: bool, desired_deg: float, angle_ready: bool) -> None:
    s = self.angle_sender
    wheel, v = float(CS.out.steeringAngleDeg), float(CS.out.vEgo)
    CS.v15_lat = bool(sent)
    self.chop.engaged(self._fork_cfg(), bool(sent), s.active_frames, bool(sent and s.chop_bound), wheel, v)
    for line in self.chop.logs:
      carlog.warning(line)
    self.chop.logs.clear()
    reason = self.v15_reason or ("EPS not ready" if not angle_ready else "sender refused (wheel beyond the limit)")
    self.engage_log.step(bool(sent), wheel, float(desired_deg), v, reason)
    if self.engage_log.last_duration is not None and self.rearm.drop(self._fork_cfg(), reason, wheel, v):
      self.engage_log.note_hold()
    for line in self.rearm.logs:
      carlog.warning(line)
    self.rearm.logs.clear()
    self.engage_log.tick(self.rearm.holds)
    g = self.stall_guard
    limited = bool(sent and g is not None and g.limited)
    self.cap_log.step(limited, s.guard_req_effort, s.out_angle - wheel, s.guard_ceiling, wheel, v)
    if self.angle_guard is not None:
      self.acg_log.config(self.angle_guard.tune)
      stuck = bool(sent and self.stuck is not None and self.stuck.limited)
      self.acg_log.step(bool(sent), self.angle_guard.status, s.acg_tuned, s.acg_req_effort, s.out_angle - wheel, stuck, v)
      for line in self.acg_log.logs:
        carlog.warning(line)
      self.acg_log.logs.clear()

  def _mode8_frame(self, t_ns: int, dat, reset_count: int) -> None:
    """Mode 8 (RSTDISC) evidence for the V14-NOSTALL drive: the drive's baseline B6 (brown-out counter, expected 0) on the
    first mode-8 frame, and B6 / B0 / B1 / B2 / B4:B5 on the first mode-8 frame after each EPS reset (0x6A2 reset or the tag
    leaving mode 8). B6 up = undervoltage (R3) trip, B6 still 0 = hard reset (watchdog or reset pin)."""
    d = decode_6a5_v12(dat)
    fields = (f"B0 uv_debounce {d['uv_debounce']}, B1 r3_trip {d['r3_trip']}, B2 wdt_kick_disable {d['wdt_kick_disable']}, "
              f"B4:B5 supply_adc {d['supply_adc']}, B3 tick_lo {d['tick_lo']}")
    if self.mode8_baseline is None:
      self.mode8_baseline = d['brownout']
      carlog.warning(f"EPS mode8 baseline: B6 brownout {d['brownout']} (expected 0), {fields}")
    if self.mode8_after_reset is not None:
      n = self.mode8_after_reset
      self.mode8_after_reset = None
      b6 = d['brownout']
      verdict = ("B6 rose: undervoltage (R3) trip" if b6 > self.mode8_baseline else
                 "B6 unchanged: hard reset (watchdog or reset pin)")
      carlog.warning(f"EPS mode8 after reset #{n}: B6 brownout {b6} (baseline {self.mode8_baseline}): {verdict}; {fields}")

  def _b7_summary(self, b7: int) -> None:
    """0x6A5 B7 bit 3 (anti-stall cutter armed) and bit 4 (LKAS engaged) per frame (the raw frames are in the rlog CAN): a
    carlog count every B7_LOG_EVERY_S. V14-NOSTALL: armed should stay ~0 while engaged."""
    st = self.b7_stats
    st[0] += 1
    if b7 & 0x10:
      st[1] += 1
      if b7 & 0x08:
        st[2] += 1
    elif b7 & 0x08:
      st[3] += 1

  def _eps_frames(self, CS) -> None:
    """Every 0x6A5 frame of this update: the mode-9 alerts (a MULT == 3 stops the boost before this frame's byte 3 is
    picked) and the mode-8 reset-cause snapshot (log only)."""
    diag = getattr(CS, 'eps_limit_diag', None)
    if diag is None or self.mode9 is None:
      return
    m = self.mode9
    rw = getattr(CS, 'eps_reset_watch', None)
    reset_count = rw.reset_count if rw is not None and rw.active else None
    if reset_count is not None and self.mode8_reset_count is not None and reset_count != self.mode8_reset_count:
      self.mode8_after_reset = reset_count
    if reset_count is not None:
      self.mode8_reset_count = reset_count
    tag_ok = bool(getattr(diag, 'tag_layout', True))
    for t, dat in diag.batch:
      m.frame(t, dat, self.boost.last_c_sent)
      mode = tele_tag_mode(dat[7])
      if tag_ok and self.mode10 is not None and mode in (10, 11):
        self.mode10.frame(dat, CS.out.vEgo, CS.out.steeringAngleDeg)
      if tag_ok:
        self._b7_summary(dat[7])
        if self.mode8_prev_mode == 8 and mode != 8 and self.mode8_after_reset is None:
          self.mode8_after_reset = f"{(reset_count or 0) + 1}?" if reset_count is not None else "?"   # tag drop, 0x6A2 may follow
        self.mode8_prev_mode = mode
      if mode == 8:
        if tag_ok:
          self._mode8_frame(t, dat, reset_count)
        snap = (dat[0], dat[1], dat[2], dat[6])
        if snap != self.mode8_last:
          self.mode8_last = snap
          d = decode_6a5_v12(dat)
          carlog.warning(f"EPS mode8: uv_debounce {d['uv_debounce']}, r3_trip {d['r3_trip']}, wdt_kick_disable "
                         f"{d['wdt_kick_disable']}, tick_lo {d['tick_lo']}, supply_adc {d['supply_adc']}, brownout {d['brownout']}"
                         f" ({'soft R3/DTC' if d['brownout'] else 'hard'} reset signature)")
    self.b7_log_s += DT_CTRL
    if self.b7_log_s >= B7_LOG_EVERY_S - 1e-6 and self.b7_stats[0]:
      self.b7_log_s = 0.0
      n, eng, arm_eng, arm_idle = self.b7_stats
      carlog.warning(f"EPS B7: {n} frames, engaged {eng}, armed while engaged {arm_eng} "
                     f"({100.0 * arm_eng / eng if eng else 0.0:.1f}%), armed while not engaged {arm_idle}")
      self.b7_stats = [0, 0, 0, 0]
    if self.mode10 is not None:
      self.mode10.tick()
      for line in self.mode10.logs:
        carlog.warning(line)
      self.mode10.logs.clear()
    if m.stop:
      self.boost.fault_stop(m.stop)
    for line in m.logs:
      carlog.warning(line)
    m.logs.clear()
    for line in m.errors:
      carlog.error(line)
    m.errors.clear()

  def _byte3(self, CS, settings, sent: bool) -> int:
    """0xE4 byte 3 for this frame (V13-BOOST spec priority, meps/boost.schedule_byte3): a telemetry mode select, else the
    boost stream / its 0xC0 clear, else 0x00; anything but 0x00 only on a ready DRIVE frame. Then the SSV3 latch bookkeeping
    (a DRIVE frame with byte 3 0x00) and the boost's sent-byte accounting. carlog lines for all of them."""
    latch = getattr(CS, 'ssv3_latch', None)
    ready = True if latch is None else latch.ready
    self._eps_frames(CS)
    select = None
    t = self.tele
    if t is not None:
      t.configure(settings.tele_mode, settings.tele_source)
      config = (t.mode, t.source, settings.tele_next)
      if config != self.tele_config:
        self.tele_config = config
        nxt = settings.tele_next
        carlog.warning(f"EPS tele mode config: mode {t.mode} ({TELE_MODE_NAMES[t.mode]}), source {t.source}" +
                       (f", next drive mode {nxt} ({TELE_MODE_NAMES[nxt]})" if nxt is not None else ""))
      diag = getattr(CS, 'eps_limit_diag', None)
      b7, b7_new, tag_valid = None, False, False
      if diag is not None and diag.present:
        b7 = diag.frame_counter
        b7_new = diag.last_ts != self.tele_diag_ts
        self.tele_diag_ts = diag.last_ts
        tag_valid = diag.tag_layout
      rw = getattr(CS, 'eps_reset_watch', None)
      reset_count = rw.reset_count if rw is not None and rw.active else None
      silence = getattr(CS, 'eps_silence', None)
      if silence is not None and silence.returns != self.v15_silence_returns:
        self.v15_silence_returns = silence.returns
        t.force_reselect("EPS back after a silence")
      c = self.tele_cycle
      if c is not None and t.mode in (10, 11):
        # V15: the drive's mode is 10 or 11 -> the 10 / 11 alternation (meps/v15.TeleCycle) owns the select
        f = self._fork_cfg()
        c.configure(f["tele_modes"], f["tele_period_s"])
        if (c.modes, c.period_s) != self.tele_cycle_config:
          self.tele_cycle_config = (c.modes, c.period_s)
          carlog.warning(f"EPS tele cycle config: modes {list(c.modes)} every {c.period_s:g} s (drive mode {t.mode} from "
                         f"{t.source}), confirm within {TELE_CONFIRM_S * 1000:.0f} ms")
        select = c.step(bool((sent and ready) or not sent), b7, b7_new, tag_valid)
        c.tick()
        for line in c.logs:
          carlog.warning(line)
        c.logs.clear()
      else:
        select = t.step(bool(sent), ready, b7, b7_new, tag_valid, standby=not sent, reset_count=reset_count)
      for line in t.logs:
        carlog.warning(line)
      t.logs.clear()
    boost_b3 = self.boost.commit(bool(sent), ready) if self.boost is not None else None
    byte3 = schedule_byte3(bool(sent) and ready, select, boost_b3, standby=not sent)
    if self.byte3_log is not None:
      self.byte3_log.step(byte3, bool(sent))
    if latch is not None:
      latch.update(bool(sent and byte3 == 0))
      for line in latch.logs:
        carlog.warning(line)
      latch.logs.clear()
    if self.boost is not None:
      self.boost.note_sent(bool(sent), byte3)
      for line in self.boost.logs:
        carlog.warning(line)
      self.boost.logs.clear()
    return byte3

  def _boost_decide(self, CS, settings, lat_active: bool, target_deg: float) -> bool:
    """The boost's per-frame gate (meps/boost.py); a carlog line for its config at start and whenever it changes."""
    b = self.boost
    rw = CS.eps_reset_watch
    owns = b.decide(settings.boost_lever, lat_active, bool(CS.out.steerFaultTemporary or CS.out.steerFaultPermanent),
                    rw.ref_latched, bool(CS.out.steeringPressed), CS.out.vEgo, CS.out.steeringAngleDeg, target_deg,
                    ssv3_ready=self._ssv3_ready(CS), mult_code=self.torque_mult.code, reset_count=rw.reset_count,
                    max_speed=settings.boost_max_speed, max_angle=settings.boost_max_angle,
                    b_armed=settings.boost_b_armed, b_max_angle=settings.boost_b_max_angle,
                    loop_running=(rw.loop_running if rw.active else None))
    config = (b.raw_lever, b.b_armed, b.max_speed, b.max_angle)
    if config != self.boost_config:
      self.boost_config = config
      carlog.warning(f"EPS boost config: lever {b.raw_lever} (runs {b.requested}), max speed {b.max_speed:g} m/s, "
                     f"max angle {b.max_angle:g} deg")
    for line in b.logs:
      carlog.warning(line)
    b.logs.clear()
    return owns

  def _log_mult(self, CS, was_code: int, requested, scale, min_speed=None, gate_was=None) -> None:
    """carlog lines for the torque multiplier: the operator config when it changes, each change of the sent code (with
    the reason it is 0), and every MULT_LOG_EVERY_S while a code is sent. tools/lateral/eps_reset_watch.py sums from these
    and from the sent byte 3."""
    u = self.torque_mult
    if (requested, scale, min_speed) != self.mult_config:
      self.mult_config = (requested, scale, min_speed)
      req = "absent" if requested is None else f"{requested} ({CODE_FACTOR[requested]:g}x)"
      carlog.warning(f"EPS torque mult config: code {req}, lat scale {scale if scale is not None else 'invalid'}, "
                     f"min speed {min_speed if min_speed is not None else 0:g} m/s")
    wheel = float(CS.out.steeringAngleDeg)
    if requested is not None and gate_was is not None and u.gate.open != gate_was:
      # speed gate transition (opens after the hold, closes below v_min - hyst); "low_speed" is the off reason below it
      carlog.warning(f"EPS torque mult speed gate {'open' if u.gate.open else 'closed'}: v {float(CS.out.vEgo):.2f} m/s, "
                     f"min {u.gate.v_min:g} m/s, wheel {wheel:.1f} deg")
    if u.code and u.code != was_code:
      if not was_code:
        u.episode_s = DT_CTRL
      self.mult_log_frame = self.frame
      carlog.warning(f"EPS torque mult on: code {u.code} ({u.factor:g}x), scale {u.scale:.3f}, wheel {wheel:.1f} deg")
    elif u.code and (self.frame - self.mult_log_frame) * DT_CTRL >= MULT_LOG_EVERY_S - 1e-6:
      self.mult_log_frame = self.frame
      carlog.warning(f"EPS torque mult: code {u.code} ({u.factor:g}x), scale {u.scale:.3f}, {u.episode_s:.2f} s, "
                     f"wheel {wheel:.1f} deg, out {self.angle_sender.out_angle:.1f} deg")
    elif was_code and not u.code:
      carlog.warning(f"EPS torque mult off: reason {u.reason}, {u.episode_s:.2f} s, total {u.active_s:.2f} s")

  def _update_angle(self, CC, CS) -> tuple[float, int]:
    """Angle setpoint (deg) and the 0xE4 STEER_TORQUE field."""
    p = self.params
    steering_angle = float(CS.out.steeringAngleDeg)
    angle_last = steering_angle if self.apply_angle_last is None else self.apply_angle_last
    self.apply_angle_last = apply_steer_angle_limits_vm(CC.actuators.steeringAngleDeg, angle_last, CS.out.vEgoRaw,
                                                        steering_angle, CC.latActive, p, self.VM)
    if not CC.latActive:
      # the frame carries no setpoint while idle (the panda would drop a nonzero one): the field is 0
      return self.apply_angle_last, 0
    # error clip: a pure bound on what is sent, never stored back into the limiter state (a clipped value re-seeding
    # the limiter would feed the wheel's motion into the next frame's setpoint)
    error_max = float(np.interp(CS.out.vEgoRaw, p.ANGLE_ERROR_MAX_BP, p.ANGLE_ERROR_MAX_V))
    apply_angle = float(np.clip(self.apply_angle_last, steering_angle - error_max, steering_angle + error_max))
    # around a wheel past the setpoint limit the error clip lies outside it: the limit wins, and is what gets reported
    apply_angle = float(np.clip(apply_angle, -p.ANGLE_LIMITS.STEER_ANGLE_MAX, p.ANGLE_LIMITS.STEER_ANGLE_MAX))
    # raw = round(-10 * deg), half-up; left-positive degrees are negative raw
    return apply_angle, math.floor(-10.0 * apply_angle + 0.5)

  def update(self, CC, CS, now_nanos):
    # The TI command is not the 0xE4 lookup codec the projection observer models.
    _projection = self.learning_projection_observer if self.ti is None else None
    if _projection is not None:
      _projection.begin(CC.actuators.torque, self.frame)
    actuators = CC.actuators
    hud_control = CC.hudControl
    hud_v_cruise = hud_control.setSpeed / CS.v_cruise_factor if hud_control.speedVisible else 255
    if hud_control.speedVisible and not CS.dynamic_v_cruise_units and not CS.is_metric:
      # Imperial cluster reads whole kph on Honda's 1.6 kph-per-mph grid. Exact 50 mph
      # (80.47 kph) rounded to 81 and showed 51 (route 0000008f--1effd6e0ad, 2026-11-05).
      hud_v_cruise = round(hud_control.setSpeed * CV.MS_TO_MPH) * 1.6
    pcm_cancel_cmd = CC.cruiseControl.cancel
    if self.keep_pcm_acc:
      # carstate hides the PCM's ACC from openpilot in this mode, so the cancel on disengage is sent from here
      pcm_cancel_cmd = CS.pcm_acc_active and not CC.enabled
    if self.bosch_longitudinal is not None:
      self.bosch_longitudinal.observe_orientation(CC.orientationNED)
    if self.nidec_interceptor is not None:
      self.nidec_interceptor.observe_orientation(CC.orientationNED)
      self.nidec_interceptor.tick(self.frame)

    if CC.longActive:
      accel = actuators.accel
      gas, brake = compute_gas_brake(actuators.accel, CS.out.vEgo, self.CP)
      if self.keep_pcm_acc:
        brake = self.standstill_hold.update(brake, CS.out.standstill, actuators.longControlState == LongCtrlState.stopping)
      friction_brake = brake
      if self.brake_accel_per_unit != NIDEC_ACCEL_PER_UNIT:
        friction_brake = float(compute_gb_honda_nidec(actuators.accel, CS.out.vEgo, self.brake_accel_per_unit)[1])
    else:
      accel = 0.0
      gas, brake = 0.0, 0.0
      friction_brake = 0.0
      self.standstill_hold.latched = False

    # *** rate limit steer ***
    if _projection is not None:
      _projection.capture_honda(None, CS)
    torque_cmd = actuators.torque
    # angle mode: the EPS runs MODE 1 (0x6A4) and, on a linear-angle EPS, its 0x6A2 is fresh (panda's measured angle)
    angle_ready = (self.angle_sender is not None and CS.eps_cal_status.angle_ready and CS.linear_angle.steer_ok)
    if self.angle_mode:
      # Accord angle-loop EPS: the angle setpoint takes the place of the torque command in the 0xE4 STEER_TORQUE field
      apply_angle, apply_torque = self._update_angle(CC, CS)
      limited_torque, lkas_active = 0.0, CC.latActive
    elif self.angle_sender is not None:
      # Build 0x15 owns the whole override law (authority law and backstop inside the EPS): a driver press changes nothing
      # here, the frames stay DRIVE with the plan as the target and the EPS lets go of the wheel by itself. Angle Mode off or
      # no angle build announced has no angle sender: that is the stock torque path below.
      limited_torque = 0.0
      mset = current_settings(self.modified_eps_settings)
      self.angle_sender.linear = CS.linear_angle.latched or self.angle_sender.profile is not None
      min_mph = 0 if (self.v15 and mset.zero_speed) else mset.min_steer_speed_mph
      below_min = below_min_steer_speed(CS.out.vEgo, min_mph)
      lkas_active = bool(CC.latActive and not below_min)
      if self.tele is not None:
        status_ok = self._eps_status_gate(CS, lkas_active)
        self.v15_reason = ("lateral off" if not CC.latActive else "below Min Steer Speed" if below_min else
                           f"EPS status {getattr(CS, 'eps_status_raw', '?')}" if lkas_active and not status_ok else "")
        lkas_active = status_ok
      if self.v15:
        lkas_active = self._v15_gate(CS, mset, lkas_active)
    else:
      limited_torque = rate_limit(torque_cmd, self.last_torque, -self.params.STEER_DELTA_DOWN * DT_CTRL,
                                  self.params.STEER_DELTA_UP * DT_CTRL)
      lkas_active = CC.latActive
    ssv3_cut = 0
    if self.ssv3 is not None:
      # SSV3 path only: wind-up guard (opendbc/car/honda/ssv3.py Ssv3WindupGuard). Caps the output while the board
      # or EPS is not applying it; controlsd sees actuatorsOutput != actuators and freezes the integrator.
      ssv3_cut = self.ssv3.guard.update(getattr(CS, 'ssv3', None), bool(CC.latActive))
      if ssv3_cut:
        limited_torque = self.ssv3.guard.limit(limited_torque, self.last_torque)
    _projection_previous = self.last_torque if _projection is not None else 0.
    self.last_torque = limited_torque

    # *** apply brake hysteresis ***
    pre_limit_brake, self.braking, self.brake_steady = actuator_hysteresis(friction_brake, self.braking, self.brake_steady)

    # *** rate limit after the enable check ***
    self.brake_last = rate_limit(pre_limit_brake, self.brake_last, -2., DT_CTRL)

    # vehicle hud display, wait for one update from 10Hz 0x304 msg
    alert_fcw, alert_steer_required = process_hud_alert(hud_control.visualAlert)

    # **** process the car messages ****

    # steer torque is converted back to CAN reference (positive when steering right)
    # Preserve integer CAN rounding while steering limits are owned by the platform.
    if not self.angle_mode:
      apply_torque_raw = np.interp(-limited_torque * self.params.STEER_MAX,
                                   self.params.STEER_LOOKUP, self.params.STEER_LOOKUP_V)
      apply_torque = int(apply_torque_raw)
    if _projection is not None:
      _projection.input(apply_torque, self.params.STEER_MAX, _projection_previous, CS.out.steeringTorque, self.params,
                        limiter='normalized_rate', mapping='honda_lookup', codec_input=torque_cmd,
                        lookup_x=self.params.STEER_LOOKUP, lookup_y=self.params.STEER_LOOKUP_V, limited_input=limited_torque)
    if self.ssv3 is not None:
      # SSV3 path only: round, and never an exact 0 while steering (the board would drop LKAS for ~170 ms).
      # The projection keeps the shared codec value, so a frame this changes reads as limited there.
      apply_torque = ssv3_steer_command(float(apply_torque_raw), CC.latActive, self.ssv3_last_nonzero)
      self.ssv3_last_nonzero = apply_torque if CC.latActive and apply_torque != 0 else (
        self.ssv3_last_nonzero if CC.latActive else 0)
      # build-4 APPLIED_LOW compares the board's STEER_APPLIED against the commands we actually sent
      self.ssv3.guard.note_sent(apply_torque)

    # Send CAN commands
    can_sends = []

    # tester present - w/ no response (keeps radar disabled)
    if self.CP.flags & HondaFlags.BOSCH and not (self.CP.flags & HondaFlags.BOSCH_RADARLESS) and self.CP.openpilotLongitudinalControl:
      if self.frame % 10 == 0:
        can_sends.append(make_tester_present_msg(0x18DAB0F1, 1, suppress_response=True))

    # Send steering command.
    v3_byte2 = None
    v3_byte3 = 0
    if self.angle_sender is not None:
      # protocol v3 (meps/protocol.py, build 0x15): angle frames carry the marker in byte 2 (0x4C DRIVE: bits 3:2 = 3, request
      # 0, bit 6); byte 3 0, or the T2F Accord's torque multiplier byte (meps/torque_mult.py); STANDBY (0x0D, target 0)
      # while not steering. Never a YIELD frame: the EPS owns the override law. Targets go out only while 0x6A4 reports the v3 build ready (angle_ready); any other firmware ignores these frames
      # (request 0) and eps_cal_status faults it, so nothing steers.
      settings = current_settings(self.modified_eps_settings)
      self.angle_sender.linear = CS.linear_angle.latched or self.angle_sender.profile is not None
      lat_scale = 1.0
      mult_was = 0
      boost_owns = False
      if self.boost is not None and self.torque_mult is not None:
        # before the multiplier: while the boost owns byte 3 the multiplier sends no code (meps/boost.py)
        boost_owns = self._boost_decide(CS, settings, bool(lkas_active and angle_ready), actuators.steeringAngleDeg)
      if self.torque_mult is not None:
        # decided before the sender (it sets the effort scale), committed once the frame is known to be DRIVE
        mult_was = self.torque_mult.code
        gate_was = self.torque_mult.gate.open
        # V13-BOOST interface: the raw multiplier 0xA0 | code bypasses every boost interlock and panda blocks it, so the
        # multiplier file is ignored (code 0, byte 3 0x00, no effort trim)
        if settings.torque_mult_code is not None and not self.mult_ignored_logged:
          self.mult_ignored_logged = True
          carlog.warning(f"EPS torque mult file ignored (code {settings.torque_mult_code}): the V13-BOOST interface never "
                         f"sends 0xA0-0xA7")
        lat_scale = self.torque_mult.decide(
          None, settings.mult_lat_scale, bool(lkas_active and angle_ready),
          bool(CS.out.steerFaultTemporary or CS.out.steerFaultPermanent), CS.eps_reset_watch.ref_latched,
          v_ego=CS.out.vEgo, min_speed=settings.mult_min_speed, ssv3_ready=self._ssv3_ready(CS), boost=boost_owns)
      desired_angle = actuators.steeringAngleDeg
      if self.cmd_lowpass is not None:
        # before the sender, so its clamp and step limits still bound what is sent; restarts at the wheel on each engage
        desired_angle = self.cmd_lowpass.update(actuators.steeringAngleDeg, CS.out.steeringAngleDeg,
                                                self.angle_sender.sent_active, settings.cmd_lowpass, settings.cmd_lowpass_hz)
        self._log_lowpass(settings.cmd_lowpass, self.cmd_lowpass.hz)
      self.apply_angle_raw, sent = self.angle_sender.update(
        lkas_active, desired_angle, CS.out.steeringAngleDeg, CS.out.vEgo, angle_ready,
        CS.out.steeringRateDeg, ENGAGE_FADE_S, rate_limit_deg_s=settings.angle_rate_limit_deg_s,
        dwell_limit=settings.dwell_limit, lat_scale=lat_scale, stall_aware=settings.dwell_stall_aware,
        stall_guard=settings.stall_guard, arm=self._eps_arm(CS), stall_rate=settings.dwell_stall_rate,
        guard_fire_s=settings.stall_guard_fire_s, fast_engage=bool(settings.fast_engage and self.dwell_limiter is not None),
        stuck_backoff=bool(self.v15 and settings.stuck_backoff), acg_integ=self._eps_integ(CS),
        acg_arm=bool(self._eps_arm(CS)),
        chop_frac=self.chop.frac(self._fork_cfg(), self.angle_sender.active_frames) if self.v15 else 1.0)
      if self.v15:
        self._v15_after_sender(CS, sent, desired_angle, angle_ready)
      if self.dwell_limiter is not None:
        self._log_dwell(CS)
      if self.stall_guard is not None:
        for line in self.stall_guard.logs:
          carlog.warning(line)
        self.stall_guard.logs.clear()
      if self.torque_mult is not None:
        self.torque_mult.commit(sent)
        self._log_mult(CS, mult_was, None, settings.mult_lat_scale, settings.mult_min_speed, gate_was)
        v3_byte3 = self._byte3(CS, settings, bool(sent))
      v3_byte2 = meps_protocol.V3_DRIVE if sent else meps_protocol.V3_STANDBY
      apply_torque = self.apply_angle_raw if sent else 0
      lkas_active = sent
      CS.eps_cal_status.note_angle_request(sent)
    if self.ti is not None:
      # dormant TI path (never in angle mode): 0xE4 carries zero torque and the torque goes to the TI board on 0x249
      ti_apply_steer, ti_option = self.ti.update(CC, CS, torque_cmd)
      can_sends.append(hondacan.create_steering_control(self.packer, self.CAN, 0, CC.latActive, self.tja_control))
      can_sends.append(create_ti_steering_control(self.packer, ti_apply_steer, ti_option))
    else:
      can_sends.append(hondacan.create_steering_control(self.packer, self.CAN, apply_torque, lkas_active, self.tja_control,
                                                        angle_arm=self.params.ANGLE_ARM if self.angle_mode else None,
                                                        v3_byte2=v3_byte2, v3_byte3=v3_byte3))
    if self.ssv3 is not None:
      self.ssv3.apply(can_sends, CS, self.CAN.lkas)
    if _projection is not None:
      _projection.emit('honda.STEERING_CONTROL', apply_torque, lkas_active, can_sends[-1])

    # wind brake from air resistance decel at high speed
    wind_brake = np.interp(CS.out.vEgo, [0.0, 2.3, 35.0], [0.001, 0.002, 0.15])
    # all of this is only relevant for HONDA NIDEC
    max_accel = np.interp(CS.out.vEgo, self.params.NIDEC_MAX_ACCEL_BP, self.params.NIDEC_MAX_ACCEL_V)
    # TODO this 1.44 is just to maintain previous behavior
    pcm_speed_BP = [-wind_brake,
                    -wind_brake * (3 / 4),
                    0.0,
                    0.5]
    # The Honda ODYSSEY seems to have different PCM_ACCEL
    # msgs, is it other cars too?
    if self.nidec_interceptor is not None or not CC.longActive:
      pcm_speed = 0.0
      pcm_accel = int(0.0)
      if self.keep_pcm_acc and CC.longActive:
        pcm_accel = pcm_acc.hud_gas(CS.out.vEgo)
    elif self.CP.flags & HondaFlags.NIDEC_ALT_PCM_ACCEL:
      pcm_speed_V = [0.0,
                     np.clip(CS.out.vEgo - 3.0, 0.0, 100.0),
                     np.clip(CS.out.vEgo + 0.0, 0.0, 100.0),
                     np.clip(CS.out.vEgo + 5.0, 0.0, 100.0)]
      pcm_speed = float(np.interp(gas - brake, pcm_speed_BP, pcm_speed_V))
      pcm_accel = int(1.0 * self.params.NIDEC_GAS_MAX)
    else:
      pcm_speed_V = [0.0,
                     np.clip(CS.out.vEgo - 2.0, 0.0, 100.0),
                     np.clip(CS.out.vEgo + 2.0, 0.0, 100.0),
                     np.clip(CS.out.vEgo + 5.0, 0.0, 100.0)]
      pcm_speed = float(np.interp(gas - brake, pcm_speed_BP, pcm_speed_V))
      pcm_accel = int(np.clip((accel / 1.44) / max_accel, 0.0, 1.0) * self.params.NIDEC_GAS_MAX)

    if not self.CP.openpilotLongitudinalControl:
      if self.frame % 2 == 0 and not (self.CP.flags & (HondaFlags.BOSCH_RADARLESS | HondaFlags.BOSCH_CANFD)):
        can_sends.append(hondacan.create_bosch_supplemental_1(self.packer, self.CAN))
      # If using stock ACC, spam cancel command to kill gas when OP disengages.
      if pcm_cancel_cmd:
        can_sends.append(hondacan.spam_buttons_command(self.packer, self.CAN, CruiseButtons.CANCEL, self.CP))
      elif CC.cruiseControl.resume:
        can_sends.append(hondacan.spam_buttons_command(self.packer, self.CAN, CruiseButtons.RES_ACCEL, self.CP))

    else:
      # Send gas and brake commands.
      if self.frame % 2 == 0:
        ts = self.frame * DT_CTRL

        if self.CP.flags & HondaFlags.BOSCH:
          gas_force = braking = None
          if self.bosch_longitudinal is not None:
            self.accel, self.gas, gas_force, braking = self.bosch_longitudinal.update(CC, CS, accel)
          else:
            self.accel = float(np.clip(accel, self.params.BOSCH_ACCEL_MIN, ACCEL_MAX_TAKEOFF))
            self.gas = float(np.interp(accel, self.params.BOSCH_GAS_LOOKUP_BP, self.params.BOSCH_GAS_LOOKUP_V))

          stopping = actuators.longControlState == LongCtrlState.stopping
          self.stopping_counter = self.stopping_counter + 1 if stopping else 0
          can_sends.extend(hondacan.create_acc_commands(self.packer, self.CAN, CC.enabled, CC.longActive, self.accel, self.gas,
                                                        self.stopping_counter, self.CP, gas_force=gas_force, braking=braking))
        else:
          brake_fraction = np.clip(self.brake_last - wind_brake, 0.0, 1.0)
          if self.cruise_brake_deadband is not None:
            brake_limit = self.cruise_brake_deadband.update(
              CC.longActive and actuators.longControlState == LongCtrlState.pid, CS.out.vEgo, accel, float(brake_fraction),
              2 * DT_CTRL)
            if brake_limit is not None:
              # the pedal still follows accel (it closes on its own), only the friction brake is held off
              brake_fraction = min(brake_fraction, brake_limit)
          if self.CP.flags & HondaFlags.HYBRID:
            apply_brake = hybrid_brake_command(brake_fraction, CS.out.vEgo)
          else:
            apply_brake = int(np.clip(brake_fraction * self.params.NIDEC_BRAKE_MAX, 0, self.params.NIDEC_BRAKE_MAX - 1))
          pump_on, self.last_pump_ts = brake_pump_hysteresis(apply_brake, self.apply_brake_last, self.last_pump_ts, ts)

          pcm_override = True
          can_sends.append(hondacan.create_brake_command(self.packer, self.CAN, apply_brake, pump_on,
                                                         pcm_override, pcm_cancel_cmd, alert_fcw, CS.stock_brake,
                                                         hybrid=bool(self.CP.flags & HondaFlags.HYBRID)))
          self.apply_brake_last = apply_brake
          self.brake = float(brake_fraction) if self.CP.flags & HondaFlags.HYBRID else apply_brake / self.params.NIDEC_BRAKE_MAX
          if self.nidec_interceptor is not None:
            command = self.nidec_interceptor.update(CC, CS, gas, brake, wind_brake, apply_brake)
            can_sends.append(create_command(self.packer, command, (self.frame // 2) % 16))

    if CS.out.steeringPressed:
      self.override_frames = max(self.override_frames, 0) + 1
    elif self.override_frames >= 50:
      self.override_frames = -1
    elif -100 < self.override_frames < 0:
      self.override_frames -= 1
    else:
      self.override_frames = 0

    # Send dashboard UI commands.
    if self.frame % 10 == 0:
      if self.CP.openpilotLongitudinalControl:
        # On Nidec, this also controls longitudinal positive acceleration
        can_sends.append(hondacan.create_acc_hud(self.packer, self.CAN.pt, self.CP, CC.enabled, pcm_speed, pcm_accel,
                                                 hud_control, hud_v_cruise, CS.is_metric, CS.acc_hud))

      hud_min_speed = max(self.params.STEER_GLOBAL_MIN_SPEED, self.CP.minSteerSpeed)
      if self.v15 and current_settings(self.modified_eps_settings).zero_speed:
        hud_min_speed = -1.0   # /data/HondaEpsZeroSpeed: steering to 0, so the 3 mph HUD gate goes too
      steering_available = CS.out.cruiseState.available and CS.out.vEgo > hud_min_speed
      # the cluster shows outline lanes once the driver has turned the wheel for 0.5 s and fills them 1 s after letting
      # go, so a nudge mid-lane does not blink them
      overridden = self.override_frames >= 50 or (-100 < self.override_frames < 0)
      # outline lanes while openpilot is engaged, at any speed; fill them only while it steers above the minimum
      # steer speed. The car cannot see an AOL pause, so a paused AOL with openpilot off shows no lanes.
      engaged = CS.out.cruiseState.available and (CC.enabled or CC.latActive)
      can_sends.extend(hondacan.create_lkas_hud(self.packer, self.CAN.lkas, self.CP, hud_control, CC.latActive,
                                                steering_available, alert_steer_required, CS.lkas_hud,
                                                lanes_active=CC.latActive and not overridden and steering_available,
                                                lanes_outline=engaged))

      if self.CP.openpilotLongitudinalControl:
        # TODO: combining with create_acc_hud block above will change message order and will need replay logs regenerated
        if self.CP.flags & HondaFlags.BOSCH and not (self.CP.flags & HondaFlags.BOSCH_RADARLESS):
          can_sends.append(hondacan.create_radar_hud(self.packer, self.CAN.pt))
        if self.CP.carFingerprint == CAR.HONDA_CIVIC_BOSCH:
          can_sends.append(hondacan.create_legacy_brake_command(self.packer, self.CAN.pt))
        if not (self.CP.flags & HondaFlags.BOSCH):
          self.speed = pcm_speed
          self.gas = (self.nidec_interceptor.command if self.nidec_interceptor is not None else
                      pcm_accel / self.params.NIDEC_GAS_MAX)

    # B-CAN turn signals: the body BCM holds the real lamp for the whole lane change
    if self.bcan_blinker is not None:
      enabled = CS.body_valid and (self.bcan_blinker_settings.current() if self.bcan_blinker_settings is not None else False)
      can_sends.extend(self.bcan_blinker.update(CC, CS, enabled, now_nanos * 1e-9))
      # carstate reads this next frame to keep a quick stalk tap's intent alive while the lamp is held
      CS.bcan_holding_side = self.bcan_blinker.holding_side if enabled else None

    if self.accord_mvl_stock is not None:
      can_sends.extend(self.accord_mvl_stock.update(self.packer, self.CAN, self.CP, CC, CS, self.frame))

    if self.interceptor_learning_params is not None:
      self.interceptor_learning_params.persist(self.frame)
    if self.bosch_learning_params is not None:
      self.bosch_learning_params.persist(self.frame)

    new_actuators = actuators.as_builder()
    new_actuators.speed = self.speed
    new_actuators.accel = self.accel
    new_actuators.gas = self.gas
    new_actuators.brake = self.brake
    new_actuators.torque = self.last_torque
    new_actuators.torqueOutputCan = apply_torque
    if self.angle_sender is not None:
      new_actuators.torque = 0.
      new_actuators.torqueOutputCan = 0.
      new_actuators.steeringAngleDeg = self.angle_sender.out_angle
    elif self.angle_mode:
      new_actuators.steeringAngleDeg = apply_angle
    elif self.ti is not None:
      # Report the real limited TI command so steer_limited_by_safety sees what the car got.
      new_actuators.torque = ti_apply_steer / TI_LIMITS.TI_STEER_MAX
      new_actuators.torqueOutputCan = ti_apply_steer

    self.frame += 1
    if _projection is not None:
      _projection.finish(new_actuators.torque)
    return new_actuators, can_sends
