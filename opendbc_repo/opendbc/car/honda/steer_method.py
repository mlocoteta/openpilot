"""9G Accord steering-method guard (accord-combined-7.1.0, openpilot starpilot/car/honda/steer_method.py picks the method).

The method in effect is read off CarParams (cp_method): the angle bit (HondaFlags.MEPS_ANGLE_MODE) = angle, the TI bit
(ti_qualified) = ti, the SSV3 path (ssv3_qualified) = ssv3. card hands the guard the method the owner asked for
(HondaSteerMethod). The guard turns every mismatch into "nothing steers, and the alert says why" (CarState steer
faults; card publishes `fault` through eps_fault_text, which names it in the steering-unavailable alert):

  requested != in effect, or an unknown HondaSteerMethod   steerFaultPermanent for the drive
  ssv3 in effect, no SSV3 board on the bus (no 0x208 SS_STATUS and no 0x190 STEER_STATUS for NO_BOARD_FRAMES)
                                                            steerFaultTemporary while it lasts
  ssv3 in effect, the board reports ANGLE_MODE_LATCHED      steerFaultTemporary while it lasts (build 6 latched LKAS off
                                                            after an angle drive in this power cycle: it ignores 0xE4)
  ti in effect, TI not answering (carstate TiPresence / TI lockout)  text only: carstate already faults steering

It never changes a CAN frame: what each method sends is its source branch's code. The panda bits make a mismatch unable
to send the other methods' frames anyway (honda.h honda_nidec_init).
"""
from opendbc.car import structs
from opendbc.car.honda.values import CAR, HondaFlags

TI = "ti"
SSV3 = "ssv3"
ANGLE = "angle"
METHODS = (TI, SSV3, ANGLE)
NO_BOARD_FRAMES = 300          # carState updates (100 Hz): 3 s without any SSV3 frame
SS_STATUS = "SS_STATUS"


def cp_method(CP) -> str | None:
  """The steering method CarParams describe on the 9G Accord, None on any other car / a passive or dashcam CP."""
  if CP.carFingerprint != CAR.HONDA_ACCORD_9G or CP.passive or CP.dashcamOnly or CP.notCar:
    return None
  if int(CP.flags) & HondaFlags.MEPS_ANGLE_MODE:
    return ANGLE
  from opendbc.car.honda.torque_interceptor import ti_qualified
  if ti_qualified(CP):
    return TI
  from opendbc.car.honda.ssv3 import ssv3_qualified
  if ssv3_qualified(CP):
    return SSV3
  return None


def describe(method: str | None) -> str:
  return {TI: "TI", SSV3: "SSV3", ANGLE: "angle EPS"}.get(method or "", str(method))


class SteerMethodGuard:
  def __init__(self, CP):
    self.method = cp_method(CP)
    self.enabled = self.method is not None
    self.requested: str | None = None   # set by card (HondaSteerMethod); None = not told (replay, tests): hardware checks only
    self.frames_without_board = 0
    self.fault = ""                     # this update's reason, "" = fine
    self.permanent = False

  def set_requested(self, requested) -> None:
    self.requested = requested

  def update(self, ret: structs.CarState, cp_pt=None, cp_ssv3=None, ti_missing: bool = False) -> str:
    self.fault, self.permanent = "", False
    if not self.enabled:
      return ""
    req = self.requested
    if req is not None and req not in METHODS:
      self.fault, self.permanent = f"Unknown steering method '{req}': set HondaSteerMethod to ti, ssv3 or angle", True
    elif req is not None and req != self.method:
      self.fault, self.permanent = (f"Steering method mismatch: {describe(req)} selected, car started as {describe(self.method)}"
                                    ": restart the car"), True
    elif self.method == SSV3:
      board = False
      latched = False
      if cp_ssv3 is not None:
        board = bool(cp_ssv3.vl_all[SS_STATUS]["VERSION_NUM"])
        try:
          latched = bool(cp_ssv3.vl[SS_STATUS]["ANGLE_MODE_LATCHED"])
        except KeyError:
          latched = False
      if cp_pt is not None:
        board = board or bool(cp_pt.vl_all["STEER_STATUS"]["STEER_STATUS"])
      self.frames_without_board = 0 if board else self.frames_without_board + 1
      if self.frames_without_board >= NO_BOARD_FRAMES:
        self.fault = "SSV3 board not detected: steering is off (HondaSteerMethod ssv3)"
      elif latched:
        self.fault = "SSV3 latched off by an angle drive: restart the car to steer with the SSV3"
    elif self.method == TI and ti_missing:
      self.fault = "TI board not answering: steering is off (HondaSteerMethod ti)"
    if self.fault:
      if self.permanent:
        ret.steerFaultPermanent = True
      else:
        ret.steerFaultTemporary = True
    return self.fault
