"""SSV3 board firmware build 6 angle latch, seen from the T2F Accord's angle-mode CarController.

The SSV3 board (between the camera and the EPS's serial LKAS line) latches "LKAS off" for the rest of its power cycle on
the first 0xE4 with a valid checksum, byte 2 = 0x4C (DRIVE) and byte 3 = 0x00, and reports it in SS_STATUS (CAN 520, bus 0,
10 Hz) byte 1 bit 5 (ANGLE_MODE_LATCHED). A DRIVE frame with byte 3 = 0xA0 | code never latches it, so with the multiplier
on the board kept passing the camera's LKAS through for the whole drive. Report: openpilot-rebase-maintenance
reports/2026-12-06-ssv3-build6-angle-latch.md.

So before any multiplier code (or telemetry burst) the DRIVE frames carry byte 3 = 0x00 until `ready`:
  - the board reports the latch (fresh SS_STATUS with ANGLE_MODE_LATCHED = 1), and
  - at least HOLD_S of DRIVE frames with byte 3 = 0x00 went out since the latch was last seen clear
No SS_STATUS at all this drive (no board, or a board that does not report): ready after HOLD_S of 0x00 DRIVE frames.
SS_STATUS present but the bit clear (an older board build, or a board watchdog reset that cleared the latch): not ready,
the multiplier stays at 1x (reason "ssv3_unlatched"). A board that stops reporting after it was seen: not ready either.
"""
from opendbc.car import DT_CTRL

SS_STATUS_MSG = "SS_STATUS"
HOLD_S = 2.0
STALE_S = 0.5     # SS_STATUS is 10 Hz: five missed frames


class Ssv3AngleLatch:
  def __init__(self):
    self.seen = False         # any SS_STATUS this drive
    self.latched = False      # last reported ANGLE_MODE_LATCHED
    self.age_s = 1e9          # since the last SS_STATUS
    self.zero_drive_s = 0.0   # DRIVE time with byte 3 = 0x00 since the latch was last seen clear
    self.ready = False
    self.logs: list[str] = []

  def observe(self, new_frame: bool, latched: bool) -> None:
    """carstate side, every frame: new_frame = a new SS_STATUS arrived, latched = its ANGLE_MODE_LATCHED."""
    if new_frame:
      self.age_s = 0.0
      if not self.seen:
        self.seen = True
        self.logs.append(f"SSV3 status seen: angle latch {int(latched)}")
      elif latched != self.latched:
        self.logs.append(f"SSV3 angle latch {int(self.latched)} -> {int(latched)}")
      if self.latched and not latched:
        self.zero_drive_s = 0.0
      self.latched = latched
    else:
      self.age_s += DT_CTRL

  def update(self, drive_zero: bool) -> bool:
    """CarController, after the frame's byte 3 is known: drive_zero = this frame went out DRIVE with byte 3 = 0x00."""
    if drive_zero:
      self.zero_drive_s += DT_CTRL
    held = self.zero_drive_s >= HOLD_S - 1e-6
    if not self.seen:
      ready = held
    else:
      ready = held and self.latched and self.age_s <= STALE_S
    if ready != self.ready:
      why = ("no SSV3 status" if not self.seen else f"latch {int(self.latched)}, status age {self.age_s:.2f} s")
      self.logs.append(f"SSV3 angle latch {'ready' if ready else 'not ready'}: {why}, 0x00 DRIVE {self.zero_drive_s:.2f} s")
      self.ready = ready
    return ready
