import numpy as np
from opendbc.car import ACCEL_MAX_TAKEOFF

from opendbc.can import CANPacker
from opendbc.car import Bus, DT_CTRL, rate_limit, make_tester_present_msg, structs
from opendbc.car.honda import hondacan
from opendbc.car.honda.accord_mvl_stock import AccordMvlStock, qualified as mvl_stock_qualified
from opendbc.car.honda.modified_civic_steering import ModifiedCivicSteering
from opendbc.car.honda.cruise_brake_deadband import CruiseBrakeDeadband
from opendbc.car.honda.nidec_brake_scale import NIDEC_ACCEL_PER_UNIT, nidec_brake_accel_per_unit
from opendbc.car.honda.nidec_interceptor import NidecInterceptor, create_command, qualified as interceptor_qualified
from opendbc.car.honda.bosch_longitudinal import BoschLongitudinal, qualified as bosch_long_qualified
from opendbc.car.honda.torque_interceptor import TI_LIMITS, TorqueInterceptor, create_ti_steering_control, ti_qualified
from opendbc.car.honda.ssv3 import Ssv3Controller, ssv3_qualified, ssv3_steer_command
from opendbc.car.honda.values import CAR, CruiseButtons, HondaFlags, CarControllerParams, SSV2_LIMITS
from opendbc.car.honda.serial_steering import apply_ssv2_steer_torque_limits
from opendbc.car.interfaces import CarControllerBase

VisualAlert = structs.CarControl.HUDControl.VisualAlert
LongCtrlState = structs.CarControl.Actuators.LongControlState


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
    self.ti = TorqueInterceptor(CP) if ti_qualified(CP) else None
    # Accord 9G pedal long: hold the friction brake off at a steady cruise (set-speed brake taps). card.py feeds it the
    # plan (starpilot/car/honda/cruise_brake_caller.py); None on every other car.
    self.cruise_brake_deadband = (CruiseBrakeDeadband() if self.nidec_interceptor is not None and
                                  CP.carFingerprint == CAR.HONDA_ACCORD_9G and
                                  not (CP.flags & HondaFlags.SERIAL_STEERING_V2) else None)
    # 9G SSV3 board: firmware-3 option bits in 0xE4, only once firmware 3 is seen (opendbc/car/honda/ssv3.py).
    # Never on the TI path (0xE4 carries zero torque there).
    self.ssv3 = Ssv3Controller() if ssv3_qualified(CP) and self.ti is None else None
    self.ssv3_last_nonzero = 0
    # 7V2: SSV2 serial-steering board on the camera bus (opendbc/car/honda/serial_steering.py). Never with TI/SSV3:
    # ti_supported / ssv3_qualified are False for this flag.
    self.ssv2 = bool(CP.flags & HondaFlags.SERIAL_STEERING_V2)
    self.ssv2_apply_torque_last = 0
    self.tja_control = bool(CP.flags & HondaFlags.BOSCH_TJA_CONTROL)
    self.modified_civic_steering = (ModifiedCivicSteering() if CP.carFingerprint == CAR.HONDA_CIVIC_BOSCH and
                                    CP.flags & HondaFlags.EPS_MODIFIED and not CP.passive and not CP.dashcamOnly and not CP.notCar else None)

    # m/s^2 per friction brake unit: 3.6 on the Accord 9G (6.x F06 brake half), stock 4.8 on every other Nidec.
    # Friction brake only: the pedal interceptor and the PCM speed target keep the stock 4.8 brake term.
    # 7V2: stock 4.8 on the SSV2 car (3.6 was measured on the TI car; 6.x SSV2 branch b3bd71b4d).
    self.brake_accel_per_unit = (NIDEC_ACCEL_PER_UNIT if CP.flags & (HondaFlags.BOSCH | HondaFlags.SERIAL_STEERING_V2) else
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

  def update(self, CC, CS, now_nanos):
    # The TI command is not the 0xE4 lookup codec the projection observer models.
    # The SSV2 board limits are not that codec either (own driver-torque window and rate limits in board units).
    _projection = self.learning_projection_observer if self.ti is None and not self.ssv2 else None
    if _projection is not None:
      _projection.begin(CC.actuators.torque, self.frame)
    actuators = CC.actuators
    hud_control = CC.hudControl
    hud_v_cruise = hud_control.setSpeed / CS.v_cruise_factor if hud_control.speedVisible else 255
    if (hud_control.speedVisible and self.CP.carFingerprint == CAR.HONDA_ACCORD_9G and
        not CS.is_metric and not CS.dynamic_v_cruise_units):
      # Dash label only: the 9G cluster rounds kph -> mph up, so "70" must be sent as 112, not 113 (6.x F06).
      hud_v_cruise = hondacan.imperial_cluster_cruise_kph(hud_control.setSpeed)
    pcm_cancel_cmd = CC.cruiseControl.cancel
    if self.bosch_longitudinal is not None:
      self.bosch_longitudinal.observe_orientation(CC.orientationNED)
    if self.nidec_interceptor is not None:
      self.nidec_interceptor.observe_orientation(CC.orientationNED)
      self.nidec_interceptor.tick(self.frame)

    if CC.longActive:
      accel = actuators.accel
      gas, brake = compute_gas_brake(actuators.accel, CS.out.vEgo, self.CP)
      friction_brake = brake
      if self.brake_accel_per_unit != NIDEC_ACCEL_PER_UNIT:
        friction_brake = float(compute_gb_honda_nidec(actuators.accel, CS.out.vEgo, self.brake_accel_per_unit)[1])
    else:
      accel = 0.0
      gas, brake = 0.0, 0.0
      friction_brake = 0.0

    # *** rate limit steer ***
    if _projection is not None:
      _projection.capture_honda(self.modified_civic_steering, CS)
    torque_cmd = self.modified_civic_steering.update(CC, CS) if self.modified_civic_steering is not None else actuators.torque
    limited_torque = rate_limit(torque_cmd, self.last_torque, -self.params.STEER_DELTA_DOWN * DT_CTRL,
                                self.params.STEER_DELTA_UP * DT_CTRL)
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
    steer_request = CC.latActive
    if self.ssv2:
      # SSV2 limits torque in board units against the driver torque (replaces the normalized rate limit)
      apply_torque, steer_request = self._ssv2_steer(torque_cmd, CS.out.steeringTorque, CC.latActive)
      self.last_torque = -apply_torque / self.params.STEER_MAX

    # Send CAN commands
    can_sends = []

    # tester present - w/ no response (keeps radar disabled)
    if self.CP.flags & HondaFlags.BOSCH and not (self.CP.flags & HondaFlags.BOSCH_RADARLESS) and self.CP.openpilotLongitudinalControl:
      if self.frame % 10 == 0:
        can_sends.append(make_tester_present_msg(0x18DAB0F1, 1, suppress_response=True))

    # Send steering command. On the TI path 0xE4 carries zero torque (request still follows latActive) and
    # the torque goes to the TI board on 0x249; an SSV3 that is also fitted gets the zero torque and keeps
    # the EPS in LKAS-off. No SSV3 option bits on this path (self.ssv3 is None).
    if self.ti is not None:
      ti_apply_steer, ti_option = self.ti.update(CC, CS, torque_cmd)
      can_sends.append(hondacan.create_steering_control(self.packer, self.CAN, 0, CC.latActive, self.tja_control))
      can_sends.append(create_ti_steering_control(self.packer, ti_apply_steer, ti_option))
    else:
      can_sends.append(hondacan.create_steering_control(self.packer, self.CAN, apply_torque, steer_request, self.tja_control))
    if self.ssv3 is not None:
      self.ssv3.apply(can_sends, CS, self.CAN.lkas)
    if _projection is not None:
      _projection.emit('honda.STEERING_CONTROL', apply_torque, CC.latActive, can_sends[-1])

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
          apply_brake = np.clip(self.brake_last - wind_brake, 0.0, 1.0)
          if self.cruise_brake_deadband is not None:
            brake_limit = self.cruise_brake_deadband.update(
              CC.longActive and actuators.longControlState == LongCtrlState.pid, CS.out.vEgo, accel, float(apply_brake),
              2 * DT_CTRL)
            if brake_limit is not None:
              # the pedal still follows accel (it closes on its own), only the friction brake is held off
              apply_brake = min(apply_brake, brake_limit)
          apply_brake = int(np.clip(apply_brake * self.params.NIDEC_BRAKE_MAX, 0, self.params.NIDEC_BRAKE_MAX - 1))
          pump_on, self.last_pump_ts = brake_pump_hysteresis(apply_brake, self.apply_brake_last, self.last_pump_ts, ts)

          pcm_override = True
          can_sends.append(hondacan.create_brake_command(self.packer, self.CAN, apply_brake, pump_on,
                                                         pcm_override, pcm_cancel_cmd, alert_fcw, CS.stock_brake))
          self.apply_brake_last = apply_brake
          self.brake = apply_brake / self.params.NIDEC_BRAKE_MAX
          if self.nidec_interceptor is not None:
            command = self.nidec_interceptor.update(CC, CS, gas, brake, wind_brake, apply_brake)
            can_sends.append(create_command(self.packer, command, (self.frame // 2) % 16))

    # Send dashboard UI commands.
    if self.frame % 10 == 0:
      if self.CP.openpilotLongitudinalControl:
        # On Nidec, this also controls longitudinal positive acceleration
        can_sends.append(hondacan.create_acc_hud(self.packer, self.CAN.pt, self.CP, CC.enabled, pcm_speed, pcm_accel,
                                                 hud_control, hud_v_cruise, CS.is_metric, CS.acc_hud))

      steering_available = CS.out.cruiseState.available and CS.out.vEgo > max(self.params.STEER_GLOBAL_MIN_SPEED, self.CP.minSteerSpeed)
      can_sends.extend(hondacan.create_lkas_hud(self.packer, self.CAN.lkas, self.CP, hud_control, CC.latActive,
                                                steering_available, alert_steer_required, CS.lkas_hud))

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
    if self.ti is not None:
      # Report the real limited TI command so steer_limited_by_safety sees what the car got.
      new_actuators.torque = ti_apply_steer / TI_LIMITS.TI_STEER_MAX
      new_actuators.torqueOutputCan = ti_apply_steer
    else:
      new_actuators.torque = self.last_torque
      new_actuators.torqueOutputCan = apply_torque

    self.frame += 1
    if _projection is not None:
      _projection.finish(new_actuators.torque)
    return new_actuators, can_sends

  def _ssv2_steer(self, torque_cmd: float, driver_torque: float, lat_active: bool) -> tuple[int, bool]:
    """SSV2 board torque and request flag, in CAN reference (positive when steering right)."""
    if not lat_active:
      # the frame carries zero torque anyway; restart the rate limit from zero on re-engage
      self.ssv2_apply_torque_last = 0
      return 0, False

    apply_torque = int(np.interp(torque_cmd * self.params.STEER_MAX, self.params.STEER_LOOKUP, self.params.STEER_LOOKUP_V))
    apply_torque = apply_ssv2_steer_torque_limits(apply_torque, self.ssv2_apply_torque_last, driver_torque, SSV2_LIMITS)
    self.ssv2_apply_torque_last = apply_torque
    # as in the 2023 SSV2 code, the request bit is only set while the torque is non-zero
    return -apply_torque, apply_torque != 0
