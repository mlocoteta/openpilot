import numpy as np
import math
from collections import defaultdict

from opendbc.can import CANDefine, CANParser
from opendbc.car import Bus, create_button_events, structs
from opendbc.car.carlog import carlog
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda import pcm_acc
from opendbc.car.honda.bcan_blinker import TapHold
from opendbc.car.honda.angle_profiles import angle_profile
from opendbc.car.honda.eps_cal_status import MSG as EPS_CAL_STATUS_MSG, EpsCalStatus
from opendbc.car.honda.meps.linear_angle import MSG as EPS_LINEAR_ANGLE_MSG, LinearAngle
from opendbc.car.honda.meps.reset_watch import EpsResetWatch
from opendbc.car.honda.meps.limit_diag import MSG as EPS_LIMIT_DIAG_MSG, EpsLimitDiag
from opendbc.car.honda.meps.dwell_limit import dwell_limit_car
from opendbc.car.honda.meps.v15 import DiagWatch, EpsSilenceWatch
from opendbc.car.honda.meps.ssv3_latch import SS_STATUS_MSG, Ssv3AngleLatch
from opendbc.car.honda.hondacan import CanBus
from opendbc.car.honda.modified_eps import ANGLE_OVERRIDE_END_TORQUE, ANGLE_OVERRIDE_START_TORQUE, SteeringPressedHysteresis, \
  angle_mode_threshold, modified_eps, steering_pressed_threshold
from opendbc.car.honda.yaw_rate import get_yaw_rate_calibration
from opendbc.car.honda.values import CAR, DBC, STEER_THRESHOLD, HondaFlags, CruiseButtons, CruiseSettings, \
                                                 GearShifter, CarControllerParams
from opendbc.car.interfaces import CarStateBase
from opendbc.car.honda.torque_interceptor import TiCarState, ti_can_messages, ti_qualified
from opendbc.car.honda.ssv3 import SSV3_PARSER_BUS, Ssv3CarState, Ssv3Parser, ssv3_can_parser, ssv3_qualified
from opendbc.car.honda.steering_board import TiPresence
from opendbc.car.honda.steer_method import SteerMethodGuard
from opendbc.car.dashboard_speed_limit import Tracker as LimitTracker, honda_sign, parser_expiry
from opendbc.can.dbc import DBC as CANDBC

TransmissionType = structs.CarParams.TransmissionType
ButtonType = structs.CarState.ButtonEvent.Type

BUTTONS_DICT = {CruiseButtons.RES_ACCEL: ButtonType.accelCruise, CruiseButtons.DECEL_SET: ButtonType.decelCruise,
                CruiseButtons.MAIN: ButtonType.mainCruise, CruiseButtons.CANCEL: ButtonType.cancel}
SETTINGS_BUTTONS_DICT = {CruiseSettings.DISTANCE: ButtonType.gapAdjustCruise, CruiseSettings.LKAS: ButtonType.lkas}


def ssv3_latch_parsed(CP) -> bool:
  """SS_STATUS (520) is parsed for the SSV3 angle latch on the T2F Accord in angle mode (the SSV3 path itself is off there)."""
  return dwell_limit_car(CP) and not ssv3_qualified(CP) and not ti_qualified(CP) and \
    SS_STATUS_MSG in CANDBC(DBC[CP.carFingerprint][Bus.pt]).name_to_msg


def eps_limit_diag_parsed(CP) -> bool:
  """0x6A5 EPS_TELEMETRY (8 raw bytes) is parsed on an angle-interlock car whose platform DBC defines it (_meps_angle_v2.dbc)."""
  return EpsCalStatus(CP).enabled and EPS_LIMIT_DIAG_MSG in CANDBC(DBC[CP.carFingerprint][Bus.pt]).name_to_msg


class CarState(CarStateBase):
  def __init__(self, CP):
    super().__init__(CP)
    can_define = CANDefine(DBC[CP.carFingerprint][Bus.pt])
    self.eps_cal_status = EpsCalStatus(CP)
    # angle mode on a switch-capable EPS; a profile car (angle_profiles.py) is linear from the start
    self.linear_angle = LinearAngle(self.eps_cal_status.angle, required=angle_profile(CP) is not None)
    self.published_angle_deg = 0.0
    # build 0x15: REF_LATCHED / loop fields, EPS reset count (0x6A2 gap + counter 1), carlog lines; never a fault
    self.eps_reset_watch = EpsResetWatch(self.linear_angle.enabled)
    # 0x6A5 limiter telemetry (DIAG EPS firmware only): logged, never a fault, never required
    self.eps_limit_diag = EpsLimitDiag(eps_limit_diag_parsed(CP))
    # T2F Accord (V15 fork side, meps/v15.py): EPS-silence detector (0x6A2 + 0x6A4 gone > 1 s with the bus up) and the
    # UDS / diagnostic traffic logger (fed raw CAN by interface.update); both log, the silence also faults
    v15_car = dwell_limit_car(CP)
    self.eps_silence = EpsSilenceWatch(v15_car)
    self.diag_watch = DiagWatch(v15_car)
    self.v15_last_6a5 = None    # newest 0x6A5 payload (for the silence line)
    self.v15_lat = False        # CarController: the sender steered last frame
    self.v15_handback = ""      # CarController: a stuck / arm hand-back holds the request off (the alert's text)
    # T2F Accord angle mode: the SSV3 board's build-6 angle latch (SS_STATUS byte 1 bit 5), so CarController holds 0xE4
    # byte 3 at 0x00 until the board has latched LKAS off (meps/ssv3_latch.py); receive-only, never a fault
    self.ssv3_latch = Ssv3AngleLatch() if ssv3_latch_parsed(CP) else None
    self.ssv3_latch_ts = 0

    if CP.transmissionType != TransmissionType.manual:
      self.gearbox_msg = "GEARBOX_AUTO"
      if CP.transmissionType == TransmissionType.cvt:
        self.gearbox_msg = "GEARBOX_CVT"
      self.shifter_values = can_define.dv[self.gearbox_msg]["GEAR_SHIFTER"]

    self.car_state_scm_msg = "SCM_FEEDBACK"
    if CP.flags & HondaFlags.NIDEC_ALT_SCM_MESSAGES:
      self.car_state_scm_msg = "SCM_BUTTONS"

    self.brake_error_msg = "HYBRID_BRAKE_ERROR" if CP.flags & HondaFlags.HYBRID else "STANDSTILL"

    self.steer_status_values = defaultdict(lambda: "UNKNOWN", can_define.dv["STEER_STATUS"]["STEER_STATUS"])
    self.ti = TiCarState() if ti_qualified(CP) else None
    self.ssv3 = Ssv3CarState() if ssv3_qualified(CP) and self.ti is None else None
    # TI drive: notices a removed TI (no TI_FEEDBACK while the SSV3 reports) -> steering_board.py
    self.ti_presence = TiPresence() if self.ti is not None else None
    # 9G steering method (HondaSteerMethod, accord-combined): a mismatch steers nothing and names why (steer_method.py)
    self.steer_method_guard = SteerMethodGuard(CP)

    # on an angle-capable (modified) EPS the GPS-checked VSA yaw rate fills yawRate. Only there: reading KINEMATICS makes the parser require 0x94,
    # which is confirmed on the modified-EPS fleet but not on every stock car of the same models.
    self.modified_eps = modified_eps(CP)
    self.steering_pressed_hysteresis = SteeringPressedHysteresis()
    self.yaw_rate = get_yaw_rate_calibration(CP.carFingerprint) if self.modified_eps else None

    self.brake_switch_prev = False
    self.brake_switch_active = False
    self.low_speed_alert = False

    # B-CAN (body harness) state. The body parser is deliberately not part of canValid,
    # so a harness dropout only disables blind spot monitoring and B-CAN turn signals
    self.body_valid = True
    self.body_valid_prev = True
    self.hazard_on = False
    self.bcm_kwp_resp = None
    self.bcm_kwp_resp_ts = 0
    self.left_stalk_raw = False
    self.right_stalk_raw = False
    if self.CP.flags & HondaFlags.HAS_BSM:
      # set by the car controller each frame (one frame behind): the side openpilot
      # holds on the B-CAN lamp, so a quick stalk tap keeps its intent while it is visible
      self.bcan_holding_side = None
      self.tap_hold = TapHold()

    # Clarity with an interceptor (honda/pcm_acc.py): the controller holds the PCM in ACC while engaged, so
    # cruiseState.enabled keeps reporting it off as before and pcm_acc_active carries the bit. Not while passive.
    self.keep_pcm_acc = pcm_acc.qualified(CP)
    self.pcm_acc_active = False

    self.dynamic_v_cruise_units = bool(self.CP.flags & (HondaFlags.BOSCH_RADARLESS | HondaFlags.BOSCH_ALT_RADAR | HondaFlags.BOSCH_CANFD))
    self.cruise_setting = 0
    self.scm_ambient_light = 0
    self.v_cruise_pcm_prev = 0
    self.dashboard_limit = LimitTracker()

    # When available we use cp.vl["CAR_SPEED"]["ROUGH_CAR_SPEED_2"] to populate vEgoCluster
    # However, on cars without a digital speedometer this is not always present (HRV, FIT, CRV 2016, ILX and RDX)
    self.dash_speed_seen = False
    self.is_metric = False
    self.v_cruise_factor = 1.

  def update(self, can_parsers) -> structs.CarState:
    cp = can_parsers[Bus.pt]
    cp_cam = can_parsers[Bus.cam]
    if self.CP.flags & HondaFlags.HAS_BSM:
      cp_body = can_parsers[Bus.body]

    ret = structs.CarState()

    # car params
    v_weight_v = [0., 1.]  # don't trust smooth speed at low values to avoid premature zero snapping
    v_weight_bp = [1., 6.]   # smooth blending, below ~0.6m/s the smooth speed snaps to zero

    # update prevs, update must run once per loop
    prev_cruise_buttons = self.cruise_buttons
    prev_cruise_setting = self.cruise_setting
    self.cruise_setting = cp.vl["SCM_BUTTONS"]["CRUISE_SETTING"]
    self.cruise_buttons = cp.vl["SCM_BUTTONS"]["CRUISE_BUTTONS"]
    if self.CP.carFingerprint == CAR.HONDA_ACCORD_11G:
      self.scm_ambient_light = cp.vl["SCM_BUTTONS"]["AMBIENT_LIGHT_MAYBE"]

    # used for car hud message
    # TODO: find CAR_SPEED for HONDA_ODYSSEY_TWN or use ACC_HUD w/ detection
    self.is_metric = self.CP.carFingerprint in (CAR.HONDA_ODYSSEY_TWN,) or not cp.vl["CAR_SPEED"]["IMPERIAL_UNIT"]
    self.v_cruise_factor = CV.MPH_TO_MS if self.dynamic_v_cruise_units and not self.is_metric else CV.KPH_TO_MS

    # ******************* parse out can *******************

    # blend in transmission speed at low speed, since it has more low speed accuracy
    # STANDSTILL->WHEELS_MOVING bit can be noisy around zero, so use XMISSION_SPEED
    v_wheel = sum([cp.vl["WHEEL_SPEEDS"][f"WHEEL_SPEED_{s}"] for s in ("FL", "FR", "RL", "RR")]) / 4.0 * CV.KPH_TO_MS
    v_weight = float(np.interp(v_wheel, v_weight_bp, v_weight_v))
    lowspeed_source = cp.vl["CAR_SPEED"]["CAR_SPEED"] if self.CP.carFingerprint == CAR.ACURA_INTEGRA else cp.vl["ENGINE_DATA"]["XMISSION_SPEED"]
    ret.vEgoRaw = (1. - v_weight) * lowspeed_source * CV.KPH_TO_MS * self.CP.wheelSpeedFactor + v_weight * v_wheel
    ret.vEgo, ret.aEgo = self.update_speed_kf(ret.vEgoRaw)
    ret.standstill = lowspeed_source < 1e-5

    # doorOpen is true if we can find any door open, but signal locations vary, and we may only see the driver's door
    # TODO: Test the eight Nidec cars without SCM signals for driver's door state, may be able to consolidate further
    if self.CP.flags & HondaFlags.HAS_ALL_DOOR_STATES:
      ret.doorOpen = any([cp.vl["DOORS_STATUS"]["DOOR_OPEN_FL"], cp.vl["DOORS_STATUS"]["DOOR_OPEN_FR"],
                          cp.vl["DOORS_STATUS"]["DOOR_OPEN_RL"], cp.vl["DOORS_STATUS"]["DOOR_OPEN_RR"]])
    elif "DRIVERS_DOOR_OPEN" in cp.vl["SCM_BUTTONS"]:
      ret.doorOpen = bool(cp.vl["SCM_BUTTONS"]["DRIVERS_DOOR_OPEN"])
    else:
      ret.doorOpen = bool(cp.vl["SCM_FEEDBACK"]["DRIVERS_DOOR_OPEN"])

    ret.seatbeltUnlatched = bool(cp.vl["SEATBELT_STATUS"]["SEATBELT_DRIVER_LAMP"] or not cp.vl["SEATBELT_STATUS"]["SEATBELT_DRIVER_LATCHED"])

    steer_status = self.steer_status_values[cp.vl["STEER_STATUS"]["STEER_STATUS"]]
    # the raw status of the newest STEER_STATUS frame: panda's stock-AOL policy withdraws lateral on this very frame unless
    # it reads 0 / 3 / 4 (opendbc/safety/modes/honda_stock_aol.h eps_lateral); carcontroller follows it on the same frame
    self.eps_status_raw = int(cp.vl["STEER_STATUS"]["STEER_STATUS"])
    ret.steerFaultPermanent = steer_status not in ("NORMAL", "NO_TORQUE_ALERT_1", "NO_TORQUE_ALERT_2", "LOW_SPEED_LOCKOUT", "TMP_FAULT")
    if self.CP.flags & HondaFlags.BOSCH_ALT_RADAR:
      # TODO: See if this logic works for all other Honda
      min_steer_speed = max(CarControllerParams.STEER_GLOBAL_MIN_SPEED, self.CP.minSteerSpeed)
      expected_low_speed_lockout = steer_status == "LOW_SPEED_LOCKOUT" and ret.vEgo < min_steer_speed
      ret.steerFaultTemporary = steer_status != "NORMAL" and not expected_low_speed_lockout
    else:
      # LOW_SPEED_LOCKOUT is not worth a warning
      # NO_TORQUE_ALERT_2 can be caused by bump or steering nudge from driver
      # FIXME: the stock camera stops steering on NO_TORQUE_ALERT_1
      ret.steerFaultTemporary = steer_status not in ("NORMAL", "LOW_SPEED_LOCKOUT", "NO_TORQUE_ALERT_2")

    if (self.CP.carFingerprint == CAR.ACURA_MDX_4G) and (steer_status == "TJA_LOW_SPEED_LOCKOUT"):
      ret.steerFaultPermanent = False
      ret.steerFaultTemporary = False

    if self.CP.flags & HondaFlags.EPS_ANGLE_LOOP_FW:
      # the angle-loop EPS's angle is a valid absolute angle only while all three sensor status bits read 1; outside
      # that the EPS would servo from a false angle, so do not steer
      sensors = cp.vl["STEERING_SENSORS"]
      if not all(sensors[f"STEER_SENSOR_STATUS_{i}"] == 1 for i in (1, 2, 3)):
        ret.steerFaultTemporary = True

    # Clarity mode-switch EPS: don't steer unless the EPS reports the calibration the controller is built for (0x6A4)
    if self.eps_cal_status.update(cp):
      ret.steerFaultTemporary = True
    self.eps_limit_diag.update(cp, self.eps_cal_status.angle_out)

    # All Honda EPS cut off slightly above standstill, some much higher
    # Don't alert in the near-standstill range, but alert for per-vehicle configured minimums above that
    if CarControllerParams.STEER_GLOBAL_MIN_SPEED < ret.vEgo < (self.CP.minSteerSpeed + 0.5):
      self.low_speed_alert = True
    elif ret.vEgo > (self.CP.minSteerSpeed + 1.):
      # TODO: better handle delayed steering enablement on ALT_RADAR cars
      self.low_speed_alert = False
    ret.lowSpeedAlert = self.low_speed_alert

    if self.CP.flags & HondaFlags.BOSCH_RADARLESS:
      ret.accFaulted = bool(cp.vl["CRUISE_FAULT_STATUS"]["CRUISE_FAULT"])
    else:
      if self.CP.openpilotLongitudinalControl:
        if (self.CP.carFingerprint == CAR.ACURA_MDX_4G) and (self.CP.flags & HondaFlags.BOSCH_ALT_BRAKE):
          ret.accFaulted = bool(cp.vl["BRAKE_MODULE"]["CRUISE_FAULT"])
        else:
          ret.accFaulted = bool(cp.vl[self.brake_error_msg]["BRAKE_ERROR_1"] or cp.vl[self.brake_error_msg]["BRAKE_ERROR_2"])

      # Log non-critical stock ACC/LKAS faults if Nidec (camera)
      if not (self.CP.flags & HondaFlags.BOSCH):
        ret.carFaultedNonCritical = bool(cp_cam.vl["ACC_HUD"]["ACC_PROBLEM"] or cp_cam.vl["LKAS_HUD"]["LKAS_PROBLEM"])

    ret.espDisabled = cp.vl["VSA_STATUS"]["ESP_DISABLED"] != 0

    if self.CP.carFingerprint not in (CAR.HONDA_ODYSSEY_TWN,):
      self.dash_speed_seen = self.dash_speed_seen or cp.vl["CAR_SPEED"]["ROUGH_CAR_SPEED_2"] > 1e-3
      if self.dash_speed_seen:
        conversion = CV.KPH_TO_MS if self.is_metric else CV.MPH_TO_MS
        ret.vEgoCluster = cp.vl["CAR_SPEED"]["ROUGH_CAR_SPEED_2"] * conversion

    ret.steeringAngleDeg = cp.vl["STEERING_SENSORS"]["STEER_ANGLE"]
    ret.steeringRateDeg = cp.vl["STEERING_SENSORS"]["STEER_ANGLE_RATE"]
    # linear-angle EPS (meps/linear_angle.py): openpilot steers in the rack-linear angle; 0x14A stays the display angle
    self.published_angle_deg = ret.steeringAngleDeg
    if self.linear_angle.update(cp, self.eps_cal_status.build_id):
      ret.steerFaultTemporary = True
    if self.linear_angle.latched:
      ret.steeringAngleDeg = self.linear_angle.angle_deg
    self.eps_reset_watch.update(cp, self.eps_cal_status.build_id, ret.vEgo)
    if self.eps_silence.enabled:
      if self.eps_limit_diag.batch:
        self.v15_last_6a5 = self.eps_limit_diag.batch[-1][1]
      rw = self.eps_reset_watch
      if self.eps_silence.update(cp, ret.vEgo, ret.steeringAngleDeg, self.v15_lat, self.v15_last_6a5,
                                 rw.reset_count if rw.active else None):
        ret.steerFaultTemporary = True
      if self.v15_handback:
        ret.steerFaultTemporary = True

    # instantaneous stalk states, before the hold in update_blinker_from_stalk
    self.left_stalk_raw = bool(cp.vl["SCM_FEEDBACK"]["LEFT_BLINKER"])
    self.right_stalk_raw = bool(cp.vl["SCM_FEEDBACK"]["RIGHT_BLINKER"])
    ret.leftBlinker, ret.rightBlinker = self.update_blinker_from_stalk(
      250, cp.vl["SCM_FEEDBACK"]["LEFT_BLINKER"], cp.vl["SCM_FEEDBACK"]["RIGHT_BLINKER"])
    if self.CP.flags & HondaFlags.HAS_BSM:
      # a quick stalk tap keeps the lane-change intent for TAP_HOLD_S while the B-CAN
      # blinker holds the lamp, so the driver has time to nudge
      ret.leftBlinker, ret.rightBlinker = self.tap_hold.update(
        ret.leftBlinker, ret.rightBlinker, self.left_stalk_raw, self.right_stalk_raw,
        self.bcan_holding_side, cp._last_update_nanos * 1e-9)
    ret.brakeHoldActive = cp.vl["VSA_STATUS"]["BRAKE_HOLD_ACTIVE"] == 1
    # some Nidec hybrids (Clarity) report brake hold on a different message; VSA_STATUS stays 0
    if self.CP.flags & HondaFlags.HYBRID_ALT_BRAKEHOLD:
      ret.brakeHoldActive = cp.vl["BRAKE_HOLD_HYBRID_ALT"]["BRAKE_HOLD_ACTIVE"] == 1
    if (self.CP.flags & HondaFlags.NIDEC) and (self.CP.flags & HondaFlags.HYBRID):
      ret.blockPcmEnable = ret.brakeHoldActive  # Nidec hybrids fault if cruise resumes from brake hold
    ret.parkingBrake = bool(cp.vl[self.car_state_scm_msg]["PARKING_BRAKE_ON"])

    if self.CP.transmissionType == TransmissionType.manual:
      ret.gearShifter = GearShifter.reverse if bool(cp.vl[self.car_state_scm_msg]["REVERSE_LIGHT"]) else GearShifter.drive
    else:
      gear_position = self.shifter_values.get(cp.vl[self.gearbox_msg]["GEAR_SHIFTER"], None)
      ret.gearShifter = self.parse_gear_shifter(gear_position)

    if self.CP.flags & HondaFlags.GAS_INTERCEPTOR:
      sensor = cp.vl["GAS_SENSOR"]
      ret.gasPressed = sensor["STATE"] != 0 or (sensor["INTERCEPTOR_GAS"] + sensor["INTERCEPTOR_GAS2"]) / 2.0 > 492
    else:
      ret.gasPressed = cp.vl["POWERTRAIN_DATA"]["PEDAL_GAS"] > 1e-5

    ret.steeringTorque = cp.vl["STEER_STATUS"]["STEER_TORQUE_SENSOR"]
    if self.modified_eps and self.CP.flags & HondaFlags.MEPS_ANGLE_MODE:
      # angle mode: the EPS owns the override law, so the press detector (it only reports) runs on fixed levels, up to 5 deg
      # and 1.28 x from 45 deg. Torque mode (Angle Mode off, no angle build announced) uses the stock threshold below.
      press_start = angle_mode_threshold(steering_pressed_threshold(self.CP, ANGLE_OVERRIDE_START_TORQUE), self.published_angle_deg)
      press_end = angle_mode_threshold(steering_pressed_threshold(self.CP, ANGLE_OVERRIDE_END_TORQUE), self.published_angle_deg)
      ret.steeringPressed = self.steering_pressed_hysteresis.update(ret.steeringTorque, press_start, press_end)
    else:
      steer_threshold = STEER_THRESHOLD.get(self.CP.carFingerprint, 1200)
      ret.steeringPressed = abs(ret.steeringTorque) > steer_threshold
    if self.ti is not None:
      ret.steeringTorque, ret.steeringPressed = self.ti.update(cp, ret.steeringTorque, STEER_THRESHOLD.get(self.CP.carFingerprint, 1200))
      # TI dropped out of RUN mid-drive: openpilot is not steering -> "Steering Temporarily Unavailable"
      if self.ti.locked_out:
        ret.steerFaultTemporary = True
      # TI never answered but the SSV3 is on the bus: nothing steers this drive; the next start uses the SSV3
      if self.ti_presence.update(self.ti.feedback_seen, bool(cp.vl_all["STEER_STATUS"]["STEER_STATUS"])):
        ret.steerFaultTemporary = True
    if self.ssv3 is not None:
      # SSV3 firmware 3 extras, gated on SS_STATUS.VERSION_NUM >= 3 (opendbc/car/honda/ssv3.py)
      self.ssv3.update(can_parsers[SSV3_PARSER_BUS], cp, ret)
    if self.steer_method_guard.enabled:
      self.steer_method_guard.update(ret, cp, can_parsers[SSV3_PARSER_BUS] if self.ssv3 is not None else None,
                                     ti_missing=bool(self.ti is not None and (self.ti_presence.missing or self.ti.locked_out)))
    if self.ssv3_latch is not None:
      cp_ss = can_parsers[SSV3_PARSER_BUS]
      ts = cp_ss.ts_nanos[SS_STATUS_MSG]["ANGLE_MODE_LATCHED"]
      new_frame = bool(ts) and ts != self.ssv3_latch_ts
      self.ssv3_latch_ts = ts
      self.ssv3_latch.observe(new_frame, bool(cp_ss.vl[SS_STATUS_MSG]["ANGLE_MODE_LATCHED"]))
      for line in self.ssv3_latch.logs:
        carlog.warning(line)
      self.ssv3_latch.logs.clear()
    # VSA yaw sensor. The DBC signal is clockwise-positive; yawRate is left-positive like steeringAngleDeg.
    if self.yaw_rate is not None:
      ret.yawRate = -self.yaw_rate.update(cp.vl["KINEMATICS"]["YAW_RATE"], ret.standstill) * CV.DEG_TO_RAD

    if self.CP.flags & HondaFlags.BOSCH:
      # The PCM always manages its own cruise control state, but doesn't publish it
      if self.CP.flags & HondaFlags.BOSCH_RADARLESS:
        ret.cruiseState.nonAdaptive = cp_cam.vl["ACC_HUD"]["CRUISE_CONTROL_LABEL"] != 0

      if not self.CP.openpilotLongitudinalControl:
        # ACC_HUD is on camera bus on radarless cars
        acc_hud = cp_cam.vl["ACC_HUD"] if self.CP.flags & HondaFlags.BOSCH_RADARLESS else cp.vl["ACC_HUD"]
        ret.cruiseState.nonAdaptive = acc_hud["CRUISE_CONTROL_LABEL"] != 0
        ret.cruiseState.standstill = acc_hud["CRUISE_SPEED"] == 252.

        # On set, cruise set speed pulses between 254~255 and the set speed prev is set to avoid this.
        ret.cruiseState.speed = self.v_cruise_pcm_prev if acc_hud["CRUISE_SPEED"] > 160.0 else acc_hud["CRUISE_SPEED"] * self.v_cruise_factor
        self.v_cruise_pcm_prev = ret.cruiseState.speed
    else:
      ret.cruiseState.speed = cp.vl["CRUISE"]["CRUISE_SPEED_PCM"] * CV.KPH_TO_MS

    if self.CP.flags & HondaFlags.BOSCH_ALT_BRAKE:
      ret.brakePressed = cp.vl["BRAKE_MODULE"]["BRAKE_PRESSED"] != 0
    else:
      powertrain_data = cp.vl["POWERTRAIN_DATA"]
      # brake switch has shown some single time step noise, so only considered when
      # switch is on for at least 2 consecutive CAN samples
      # brake switch rises earlier than brake pressed but is never 1 when in park
      brake_switch_vals = cp.vl_all["POWERTRAIN_DATA"]["BRAKE_SWITCH"]
      if len(brake_switch_vals):
        brake_switch = powertrain_data["BRAKE_SWITCH"] != 0
        if len(brake_switch_vals) > 1:
          self.brake_switch_prev = brake_switch_vals[-2] != 0
        self.brake_switch_active = brake_switch and self.brake_switch_prev
        self.brake_switch_prev = brake_switch
      ret.brakePressed = (powertrain_data["BRAKE_PRESSED"] != 0) or self.brake_switch_active

    self.pcm_acc_active = cp.vl["POWERTRAIN_DATA"]["ACC_STATUS"] != 0
    ret.cruiseState.enabled = self.pcm_acc_active and not (self.keep_pcm_acc and not self.CP.passive)
    ret.cruiseState.available = bool(cp.vl[self.car_state_scm_msg]["MAIN_ON"])

    if self.CP.flags & HondaFlags.BOSCH:
      # TODO: find the radarless AEB_STATUS bit and make sure ACCEL_COMMAND is correct to enable AEB alerts
      if not (self.CP.flags & HondaFlags.BOSCH_RADARLESS):
        ret.stockAeb = (not self.CP.openpilotLongitudinalControl) and bool(cp.vl["ACC_CONTROL"]["AEB_STATUS"] and cp.vl["ACC_CONTROL"]["ACCEL_COMMAND"] < -1e-5)
    else:
      # a Nidec hybrid's stock brake is in COMPUTER_BRAKE_HYBRID
      stock_brake_signal = "COMPUTER_BRAKE_HYBRID" if self.CP.flags & HondaFlags.HYBRID else "COMPUTER_BRAKE"
      ret.stockAeb = bool(cp_cam.vl["BRAKE_COMMAND"]["AEB_REQ_1"] and cp_cam.vl["BRAKE_COMMAND"][stock_brake_signal] > 1e-5)

    self.acc_hud = False
    self.lkas_hud = False
    if not (self.CP.flags & HondaFlags.BOSCH):
      ret.stockFcw = cp_cam.vl["BRAKE_COMMAND"]["FCW"] != 0
      self.acc_hud = cp_cam.vl["ACC_HUD"]
      self.stock_brake = cp_cam.vl["BRAKE_COMMAND"]
    if self.CP.flags & HondaFlags.BOSCH_RADARLESS or self.CP.carFingerprint == CAR.HONDA_ACCORD_11G:
      self.lkas_hud = cp_cam.vl["LKAS_HUD"]

    if self.CP.flags & HondaFlags.HAS_BSM:
      # BSM messages are on B-CAN, requires a panda forwarding B-CAN messages to CAN 0
      # more info here: https://github.com/commaai/openpilot/pull/1867
      self.body_valid = cp_body.can_valid
      if self.body_valid_prev and not self.body_valid:
        carlog.warning("B-CAN body harness not valid; blind spot monitoring and B-CAN turn signals disabled")
      self.body_valid_prev = self.body_valid
      if self.body_valid:
        ret.leftBlindspot = cp_body.vl["BSM_STATUS_LEFT"]["BSM_ALERT"] == 1
        ret.rightBlindspot = cp_body.vl["BSM_STATUS_RIGHT"]["BSM_ALERT"] == 1
        self.hazard_on = bool(cp_body.vl["TURN_LAMP_STATUS"]["HAZARD_LAMP"])
      else:
        # fail closed: a harness dropout must not report clear blind spots, so lane changes are
        # blocked as if both sides were occupied until the body messages come back
        ret.leftBlindspot = True
        ret.rightBlindspot = True
      # the BCM KWP reply is event-driven (only after a command), so it is registered with a
      # nan frequency and a missing reply never times the body parser out
      resp_ts = cp_body.ts_nanos["BCM_KWP_RESP"]["RESP_CODE"]
      if resp_ts > self.bcm_kwp_resp_ts:
        self.bcm_kwp_resp = int(cp_body.vl["BCM_KWP_RESP"]["RESP_CODE"])
        self.bcm_kwp_resp_ts = resp_ts
      else:
        self.bcm_kwp_resp = None

    ret.buttonEvents = [
      *create_button_events(self.cruise_buttons, prev_cruise_buttons, BUTTONS_DICT),
      *create_button_events(self.cruise_setting, prev_cruise_setting, SETTINGS_BUTTONS_DICT),
    ]

    # The TSR byte has explicit speed-sign codes 97..113 and 125 for unavailable.
    # A parser's default zero has no timestamp and is never evidence of absence.
    source = cp if self.CP.flags & HondaFlags.BOSCH and not self.CP.flags & (HondaFlags.BOSCH_RADARLESS | HondaFlags.BOSCH_CANFD) else cp_cam
    timestamp, expiry = parser_expiry(source, "CAMERA_MESSAGES", "SPEED_LIMIT_SIGN")
    if timestamp > self.dashboard_limit.observation.observed_ns:
      raw = int(source.vl["CAMERA_MESSAGES"]["SPEED_LIMIT_SIGN"])
      status, speed = honda_sign(raw)
      self.dashboard_limit.update(timestamp, status, speed, valid_until_ns=expiry)

    return ret

  def get_can_parsers(self, CP):
    dbc_name = DBC[CP.carFingerprint][Bus.pt]
    has_tsr = "CAMERA_MESSAGES" in CANDBC(dbc_name).name_to_msg
    on_pt = CP.flags & HondaFlags.BOSCH and not CP.flags & (HondaFlags.BOSCH_RADARLESS | HondaFlags.BOSCH_CANFD)
    pt_messages = [("CAMERA_MESSAGES", math.nan)] if has_tsr and on_pt else []
    if CP.flags & HondaFlags.GAS_INTERCEPTOR:
      pt_messages.append(("GAS_SENSOR", 50))
    if EpsCalStatus(CP).enabled:
      pt_messages.append((EPS_CAL_STATUS_MSG, math.nan))   # optional: only switch-capable EPS builds send it
      pt_messages.append((EPS_LINEAR_ANGLE_MSG, math.nan))  # optional: only linear-angle builds (0x0C on) send it
    if eps_limit_diag_parsed(CP):
      pt_messages.append((EPS_LIMIT_DIAG_MSG, math.nan))    # optional: only the telemetry EPS firmware sends it
    if ti_qualified(CP):
      pt_messages += ti_can_messages()
    parsers = {
      Bus.pt: CANParser(dbc_name, pt_messages, CanBus(CP).pt),
      Bus.cam: CANParser(dbc_name, [("CAMERA_MESSAGES", math.nan)] if has_tsr and not on_pt else [], CanBus(CP).camera),
    }
    if CP.flags & HondaFlags.GAS_INTERCEPTOR:
      parsers[Bus.pt].message_states[0x201].ignore_checksum = True
      parsers[Bus.pt].message_states[0x201].ignore_counter = True
    if CP.flags & HondaFlags.HAS_BSM:
      # BCM_KWP_RESP is event-driven and TURN_LAMP_STATUS has an unknown rate: nan frequencies keep
      # them from timing the parser out, so body validity depends only on the periodic BSM messages
      parsers[Bus.body] = CANParser(DBC[CP.carFingerprint][Bus.body],
                                    [("BCM_KWP_RESP", math.nan), ("TURN_LAMP_STATUS", math.nan)], CanBus(CP).radar)
    if ssv3_qualified(CP) and not ti_qualified(CP):
      parsers[SSV3_PARSER_BUS] = ssv3_can_parser(CP, dbc_name)
    elif ssv3_latch_parsed(CP):
      # angle mode: only SS_STATUS, advisory (never invalid, never timed out: no board is fine)
      parsers[SSV3_PARSER_BUS] = Ssv3Parser(dbc_name, [(SS_STATUS_MSG, math.nan)], CanBus(CP).pt)

    return parsers
