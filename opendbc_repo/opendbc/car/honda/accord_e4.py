"""2016-17 Accord (HONDA_ACCORD_9G, Nidec) on the modified EPS that takes STEERING_CONTROL 0xE4 over CAN: ANGLE mode.

Branch accord-e4-angle: accord-e4 (torque mode) moved onto Biscuit-Labs Honda-ATM-Angle-Testing, with openpilot doing
angle control. EPS firmware 39990-T2F-L310 (app image header, dump 2026-12-04; also reported as "+T2F+L310").
Steering only; the pedal and brake long code of the 9G is unchanged.

How the angle reaches the EPS: a NATIVE angle frame, the modified-EPS protocol v3 frame the ATM branch already sends to
the angle-loop EPS builds (meps/protocol.py, hondacan._create_steering_control_v3). The ATM branch has no openpilot-side
angle-to-torque layer; its angle paths all hand the target to an angle loop inside the EPS firmware. So this car steers
only if the EPS firmware reads this frame and closes the angle loop itself (firmware trace item (a)). On a torque-map
firmware the frame is inert (request bit 0) and nothing steers.

Nothing on this car sends 0xE4 except openpilot: the stock camera drives LKAS over its serial link. openpilot sends it
on the powertrain bus (comma bus 0, the car side of the harness), where the EPS lives.

Every frame assumption is a constant here, so a firmware-trace result is a one-line change:

  Frame            every control frame (100 Hz), continuous. Steering: byte 2 = 0x4C (DRIVE: bits 3:2 = 3 mark an
                   angle frame, bit 6 set, request bit 7 = 0), bytes 0-1 the target. Not steering: byte 2 = 0x0D
                   (STANDBY), target 0. Byte 3 always 0. Honda counter/checksum from the packer.
                   The request bit is 0 on every frame: the SSV3 still in the camera<->EPS serial link forwards only
                   `request && torque` (ssv3.py), so it never turns the target into serial torque.
  E4_ANGLE_RAW_PER_DEG  -10: bytes 0-1 = round(-10 x carState.steeringAngleDeg), i.e. the 0x156 STEER_ANGLE raw value
                   (0.1 deg/bit, Honda sign: + raw = right). +10 flips it (panda checks against 0x156, so flip there too).
  E4_STEER_ANGLE_MAX    400 deg target clamp (panda: 500).
  E4_MAX_ANGLE_RATE     1.0 deg per frame (100 deg/s) on top of the 3.6 m/s^3 jerk limit (panda: the jerk step,
                   capped by the ATM per-frame jump table, 4 deg/frame below 5 m/s .. 1 deg/frame from 15 m/s).
  Engage gate      E4_MIN_STEER_SPEED 5 km/h: the EPS's own gate (DAT_270ED = 5), as on accord-e4.
  Override         E4_RELEASE_ON_DRIVER_PRESS True: STANDBY while the driver steers (0x190 torque over threshold).
  Readiness        none: the EPS sends no 0x6A4 status we know of, so DRIVE goes out whenever lateral is active.
"""
import math

from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.lateral import AngleSteeringLimitsVM, apply_steer_angle_limits_vm
from opendbc.car.vehicle_model import VehicleModel
from opendbc.car import structs
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags

E4_ANGLE_RAW_PER_DEG = -10.0
E4_STEER_ANGLE_MAX = 400.0
E4_MAX_ANGLE_RATE = 1.0
E4_MIN_STEER_SPEED = 5. * CV.KPH_TO_MS
# GUESS (trace item: override): the EPS angle loop may not yield to the driver, so openpilot sends STANDBY while
# carState.steeringPressed (0x190 driver torque > STEER_THRESHOLD 30) and re-seeds the target from the wheel after.
# False = the EPS owns the override law (as on the ATM build 0x15 EPS).
E4_RELEASE_ON_DRIVER_PRESS = True
E4_SAFETY_PARAM = int(HondaSafetyFlags.ACCORD_E4)
# GUESS: the angle loop's lag, the ATM value for the 10th-gen Accord angle-loop EPS (CarControllerParams
# .ANGLE_STEER_ACTUATOR_DELAY). lagd learns the rest.
E4_STEER_ACTUATOR_DELAY = 0.15

# EPS firmware ids, both spellings (the EPS may not answer a UDS version read at all; 7.0 picks the 9G in the
# vehicle picker, so nothing is gated on these).
E4_EPS_FW = (b'39990-T2F-L310\x00\x00', b'39990+T2F+L310\x00\x00')


class E4AngleParams:
  STEER_STEP = 1  # 100 Hz
  ANGLE_LIMITS = AngleSteeringLimitsVM(E4_STEER_ANGLE_MAX, MAX_ANGLE_RATE=E4_MAX_ANGLE_RATE)


def is_e4_eps_fw(fw_version: bytes) -> bool:
  v = bytes(fw_version).rstrip(b"\x00")
  return v.replace(b"+", b"-").endswith(b"T2F-L310")


def e4_car(cp) -> bool:
  return bool(cp.carFingerprint == CAR.HONDA_ACCORD_9G and int(cp.flags) & HondaFlags.EPS_E4)


def apply_e4_car_params(ret) -> None:
  """interface._get_params, 9G with EPS_E4: angle control, panda E4 angle rule, EPS engage gate."""
  ret.steerControlType = structs.CarParams.SteerControlType.angle
  ret.safetyConfigs[-1].safetyParam |= E4_SAFETY_PARAM
  ret.steerActuatorDelay = E4_STEER_ACTUATOR_DELAY
  ret.minSteerSpeed = E4_MIN_STEER_SPEED
  # as the other angle cars: the onroad torque bar's lateral-acceleration scale (the torque fit's value means nothing here)
  from opendbc.car.lateral import MAX_LATERAL_ACCEL
  ret.maxLateralAccel = MAX_LATERAL_ACCEL


class E4AngleSender:
  """The 0xE4 angle target, every frame: the standard vehicle-model angle limiter (3.0 m/s^2 accel, 3.6 m/s^3 jerk,
  E4_MAX_ANGLE_RATE), seeded from the wheel while not steering, so the first target equals the measured angle."""

  def __init__(self, CP):
    self.VM = VehicleModel(CP)
    self.apply_angle_last = None

  def update(self, lat_active: bool, desired_deg: float, steering_angle_deg: float, v_ego_raw: float):
    """Returns (target deg, 0xE4 bytes 0-1 raw, steering). raw is 0 and steering False while not active."""
    steering_angle = float(steering_angle_deg)
    last = steering_angle if self.apply_angle_last is None else self.apply_angle_last
    self.apply_angle_last = apply_steer_angle_limits_vm(float(desired_deg), last, v_ego_raw, steering_angle,
                                                        lat_active, E4AngleParams, self.VM)
    if not lat_active:
      return self.apply_angle_last, 0, False
    raw = math.floor(E4_ANGLE_RAW_PER_DEG * self.apply_angle_last + 0.5)
    return self.apply_angle_last, int(raw), True
