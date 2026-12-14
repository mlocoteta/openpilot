"""Driver-facing text for a modified-EPS interlock fault (eps_cal_status.EpsCalStatus.fault), or, when the interlock is
clean, a linear-angle fault (meps/linear_angle.LinearAngle.fault_reason).

Every interlock fault sets carState.steerFaultTemporary, which selfdrived shows as the generic "Steering Assist Temporarily
Unavailable". That says nothing about a firmware the openpilot build does not support. card publishes the specific text here
and selfdrived's steerTempUnavailable alert reads it, so the screen names the fault. No cereal, Params or native change: a
small file in /dev/shm shared by the two processes on the device. A missing, empty or stale (> MAX_AGE_S) file means the
generic text stays.

  card:       FaultTextPublisher.update(eps_cal_status, linear_angle)   every card cycle
  selfdrived: read_fault_text()                           when it builds the alert
"""
import os
import time

from opendbc.car.honda.meps.protocol import V3_BUILDS

FAULT_FILE = "/dev/shm/honda_eps_fault"
MAX_AGE_S = 2.0       # card refreshes while faulted every REFRESH_S; an older file is a dead card, not a live fault
REFRESH_S = 0.5
# REF_LATCHED 0 (meps/linear_angle.py "linear_angle_not_aligned"): after an EPS reset, or a start with the wheel turned, the
# build 0x15 EPS steers nothing until the wheel is within +-5.0 deg of centre and held nearly still (a firmware constant).
# The text names that recovery action, not a generic fault.
RECENTER_TEXT = "EPS needs recentering: straighten the wheel"
# interlock faults that an unlatched reference explains: the EPS reboot drops it to MODE 0 (inactive_mode) for ~0.3 s, and
# an unlatched loop neither runs nor faults usefully. Any other interlock fault (build, lost, no status) still wins.
_RECENTER_MASKS = ("", "inactive_mode", "loop_not_running", "angle_fault")


def describe(fault: str, build_id: int) -> str:
  """One short line for the alert's second row; "" for no fault."""
  if not fault:
    return ""
  name, _, rest = fault.partition(" ")
  why = rest.strip("() ")
  if name in ("unknown_build", "unsupported_build"):
    v3 = sorted(V3_BUILDS)
    if build_id < v3[0]:   # an older build (v1 / v2 telemetry, a prototype 0x0E-0x14): only the final build is supported
      return f"EPS firmware build {build_id:#04x} is not supported: flash build {v3[0]:#04x} or newer"
    return f"EPS firmware build {build_id:#04x} is newer than this openpilot: update openpilot"
  if name == "no_status":
    return "EPS firmware is not reporting (no 0x6A4)"
  if name == "lost":
    return "EPS firmware status lost"
  if name == "mode_not_built":
    return f"EPS build {build_id:#04x} has no torque mode: turn Angle Mode on"
  if name == "inactive_mode":
    return "EPS is not in angle mode yet: re-engage"
  if name == "angle_fault":
    return f"EPS angle fault: {why.lower() or 'unknown'}"
  if name == "loop_not_running":
    return f"EPS angle loop did not start: {why.lower() or 'unknown'}"
  if name == "linear_angle_mismatch":
    return "EPS angle disagrees with the steering angle sensor: waiting for the EPS to re-align"
  if name == "linear_angle_not_aligned":
    return RECENTER_TEXT
  if name == "linear_angle_lost":
    return "EPS linear angle lost (no 0x6A2)"
  if name == "no_linear_angle":
    return "EPS is not sending its linear angle (no 0x6A2)"
  return f"EPS interlock: {fault}"


def read_fault_text(path: str = FAULT_FILE, now: float | None = None) -> str:
  """selfdrived: the live fault text, "" when there is none."""
  try:
    st = os.stat(path)
    with open(path) as f:
      text = f.read().strip()
  except OSError:
    return ""
  now = time.time() if now is None else now
  return text if text and 0.0 <= now - st.st_mtime <= MAX_AGE_S else ""


class FaultTextPublisher:
  """card: writes the text on a change and refreshes it while the fault lasts; clears it with the fault. Never raises."""

  def __init__(self, path: str = FAULT_FILE, clock=time.monotonic):
    self.path, self.clock = path, clock
    self.text, self.written = "", None

  def update(self, eps_cal_status, linear_angle=None, override: str = "") -> None:
    """override: a T2F Accord V15 fork-side text that wins over the interlock's (the EPS went silent, or a stuck / arm
    hand-back holds the request off; meps/v15.py)."""
    fault = getattr(eps_cal_status, "fault", "") if getattr(eps_cal_status, "enabled", False) else ""
    la_fault = getattr(linear_angle, "fault_reason", "") if linear_angle is not None and getattr(linear_angle, "enabled", False) else ""
    if la_fault == "linear_angle_not_aligned" and fault.partition(" ")[0] in _RECENTER_MASKS:
      fault = la_fault   # an unlatched reference is the root cause; the recovery is the driver's (straighten the wheel)
    elif not fault:
      fault = la_fault   # otherwise the interlock's fault names the root cause first
    text = override or describe(fault, int(getattr(eps_cal_status, "build_id", 0)))
    now = self.clock()
    if text == self.text and (not text or (self.written is not None and now - self.written < REFRESH_S)):
      return
    self.text = text
    self._write(text, now)

  def _write(self, text: str, now: float) -> None:
    try:
      tmp = self.path + ".tmp"
      with open(tmp, "w") as f:
        f.write(text)
      os.replace(tmp, self.path)
      self.written = now
    except OSError:
      self.written = None   # /dev/shm unavailable (tests, a read-only box): the generic alert stays
