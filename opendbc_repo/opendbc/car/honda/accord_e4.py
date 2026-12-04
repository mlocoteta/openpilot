"""2016-17 Accord (HONDA_ACCORD_9G, Nidec) on the modified EPS that takes STEERING_CONTROL 0xE4 over CAN.

EPS firmware 39990-T2F-L310 (app image header, dump 2026-12-04; also reported as "+T2F+L310"). The EPS is a
pure torque map and openpilot closes the loop: torque mode, never angle. Steering only; the pedal and brake
long code of the 9G is unchanged.

Nothing on this car sends 0xE4 except openpilot: the stock camera drives LKAS over its serial link, so there is
no camera 0xE4 to relay or block. openpilot sends it on the powertrain bus (comma bus 0, the car side of the
harness), where the EPS lives (its 0x18E and the 0x6A8/0x6A9 dump protocol are on bus 0).

Every assumption about the frame is a constant here, so a firmware-trace result is a one-line change:

  E4_TORQUE_SIGN   +1: Honda convention, STEER_TORQUE > 0 = steer right (openpilot torque > 0 = left, so the
                   controller sends -torque). -1 flips it. Panda is symmetric, no change needed there.
  E4_STEER_MAX     3840 = DBC STEER_TORQUE range = the firmware's internal clamp (stock ceiling). Panda:
                   HONDA_E4_MAX_STEER in opendbc/safety/modes/honda_e4.h must match.
  E4_TORQUE_SCALE  1 (Build 1, native units). Build 2 (6x torque) is NOT implemented: it needs this, E4_STEER_MAX
                   and the panda HONDA_E4_MAX_STEER / HONDA_E4_MAX_RATE raised together.
  Rate             every control frame (CarControllerParams.STEER_STEP = 1 -> 100 Hz), continuous, also while not
                   steering (torque 0, request 0).
  Counter/checksum Honda standard from the packer (DBC STEERING_CONTROL COUNTER bits 36-37, CHECKSUM bits 32-35,
                   hondacan.honda_checksum). Byte 2 bits 0-3 (the SSV3 option bits) are always 0 here.
  Request bit      STEER_TORQUE_REQUEST = CC.latActive (hondacan.create_steering_control).
  Engage gate      E4_MIN_STEER_SPEED 5 km/h: the EPS's own gate (DAT_270ED = 5).
"""
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda.values import CAR, HondaFlags, HondaSafetyFlags

E4_STEER_MAX = 3840
E4_TORQUE_SIGN = 1
E4_TORQUE_SCALE = 1  # Build 1. Build 2 (6x) flagged only, see module docstring.
E4_MIN_STEER_SPEED = 5. * CV.KPH_TO_MS
E4_SAFETY_PARAM = int(HondaSafetyFlags.ACCORD_E4)

# Initial torque tune. GUESS: the SSV3 values (opendbc/car/honda/ssv3.py, fitted on Mat's car over the SSV3 drives
# 2026-11-15..17), assuming 0xE4 3840 on this EPS = the SSV3's 240 = the stock serial LKAS ceiling, i.e. the same
# normalized torque. torqued learns from here (its +-30 % LAF / +-50 % friction windows).
E4_LAT_ACCEL_FACTOR = 1.9
E4_FRICTION = 0.15
E4_STEER_ACTUATOR_DELAY = 0.30

# EPS firmware ids, both spellings (the EPS may not answer a UDS version read at all; 7.0 picks the 9G in the
# vehicle picker, so nothing is gated on these).
E4_EPS_FW = (b'39990-T2F-L310\x00\x00', b'39990+T2F+L310\x00\x00')


def is_e4_eps_fw(fw_version: bytes) -> bool:
  v = bytes(fw_version).rstrip(b"\x00")
  return v.replace(b"+", b"-").endswith(b"T2F-L310")


def e4_car(cp) -> bool:
  return bool(cp.carFingerprint == CAR.HONDA_ACCORD_9G and int(cp.flags) & HondaFlags.EPS_E4)


def apply_e4_car_params(ret) -> None:
  """interface._get_params, 9G with EPS_E4: safety bit, torque tune, EPS engage gate."""
  ret.safetyConfigs[-1].safetyParam |= E4_SAFETY_PARAM
  if ret.lateralTuning.which() != 'torque':
    ret.lateralTuning.init('torque')
  ret.lateralTuning.torque.latAccelFactor = E4_LAT_ACCEL_FACTOR
  ret.lateralTuning.torque.friction = E4_FRICTION
  ret.steerActuatorDelay = E4_STEER_ACTUATOR_DELAY
  ret.minSteerSpeed = E4_MIN_STEER_SPEED
