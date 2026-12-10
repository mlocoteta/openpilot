"""Steering command low-pass (T2F Accord, angle mode): smooths actuators.steeringAngleDeg before AngleModeSender turns it
into the 0xE4 angle target, at the 100 Hz control rate.

Why: the command is a 20 Hz staircase from the model plus re-engage ramps; its >4 Hz content (route 0000004e, 2x
multiplier: 0.3 deg RMS in steady driving, several degrees in the tight low-speed turns) is effort the EPS loop turns into
current ripple, which the torque multiplier amplifies. The wheel itself carries ~0.2 deg there, so the content above the
control bandwidth is not tracked anyway.

Design: 2nd-order Butterworth low-pass, bilinear transform with the cutoff prewarped, direct form I (state in degrees, so a
cutoff change keeps the state and never steps the output). Default cutoff DEFAULT_HZ (4 Hz; 3 Hz until 12-10): -10 dB at 6.8 Hz, -30 dB at
the 20 Hz staircase, ~56 ms group delay at 0.5-1 Hz (lagd's learned lateral delay absorbs a constant delay). No gain scheduling by
steering angle or speed: one fixed linear filter.

State: reset to the measured wheel angle (steady state: x1 = x2 = y1 = y2 = wheel) on every frame the sender did not steer
the previous frame, so on engage the filter starts at the wheel and the first target has no step (the sender also starts at
the wheel). While the switch is off the state follows the raw command, so turning it on mid-drive does not step either.

It only shapes the desired angle: AngleModeSender still clamps it to the angle limit and walks the sent angle within its
rate / acceleration / EPS-jump / panda-jerk steps, so no panda or EPS limit is touched (a Butterworth step overshoots
~4 %, inside that clamp).

Operator files (read once a second by openpilot, starpilot/car/honda/modified_eps.py):
  LOWPASS_FLAG     absent or anything but "0" = on; "0" = off (the raw command goes to the sender, today's behaviour)
  LOWPASS_HZ_FLAG  cutoff in Hz; absent = DEFAULT_HZ; a finite number > 0 is clamped to [HZ_MIN, HZ_MAX]; anything else
                   = DEFAULT_HZ
"""
import math

from opendbc.car import DT_CTRL

LOWPASS_FLAG = "/data/HondaEpsCmdLowpass"
LOWPASS_HZ_FLAG = "/data/HondaEpsCmdLowpassHz"
DEFAULT_HZ = 4.0
HZ_MIN, HZ_MAX = 1.0, 10.0


def parse_on(text: str | None) -> bool:
  """Kill switch content: None (absent) -> on; "0" -> off; anything else (incl. unreadable '') -> on."""
  return text is None or text.strip() != "0"


def parse_hz(text: str | None) -> float:
  if text is None:
    return DEFAULT_HZ
  try:
    value = float(text.strip())
  except ValueError:
    return DEFAULT_HZ
  if not math.isfinite(value) or value <= 0.0:
    return DEFAULT_HZ
  return min(max(value, HZ_MIN), HZ_MAX)


def butter2(fc_hz: float, dt: float = DT_CTRL) -> tuple[tuple[float, float, float], tuple[float, float]]:
  """(b0, b1, b2), (a1, a2) of the discrete 2nd-order Butterworth low-pass (unity DC gain), same as
  scipy.signal.butter(2, fc, fs=1/dt)."""
  k = math.tan(math.pi * fc_hz * dt)
  q = math.sqrt(2.0)
  norm = 1.0 / (1.0 + q * k + k * k)
  b0 = k * k * norm
  return (b0, 2.0 * b0, b0), (2.0 * (k * k - 1.0) * norm, (1.0 - q * k + k * k) * norm)


class CmdLowpass:
  def __init__(self, hz: float = DEFAULT_HZ):
    self.hz = None
    self.b, self.a = (1.0, 0.0, 0.0), (0.0, 0.0)
    self.set_hz(hz)
    self.x1 = self.x2 = self.y1 = self.y2 = 0.0
    self.out = 0.0
    self.on = True

  def set_hz(self, hz: float) -> None:
    hz = min(max(float(hz), HZ_MIN), HZ_MAX)
    if hz != self.hz:
      self.hz = hz
      self.b, self.a = butter2(hz)

  def reset(self, angle: float) -> None:
    self.x1 = self.x2 = self.y1 = self.y2 = self.out = float(angle)

  def update(self, desired_deg: float, measured_deg: float, steering_prev: bool, on: bool = True,
             hz: float = DEFAULT_HZ) -> float:
    """The command for the sender this frame. steering_prev: the sender steered (DRIVE) on the previous frame; False
    resets the state to the wheel, so each engage starts at the measured angle."""
    self.on = bool(on)
    self.set_hz(hz)
    x = float(desired_deg)
    if not math.isfinite(x):
      self.reset(measured_deg)
      return x
    if not on:
      self.reset(x)            # follow the raw command: switching on mid-drive starts from it, no step
      return x
    if not steering_prev:
      self.reset(measured_deg)
    b0, b1, b2 = self.b
    a1, a2 = self.a
    y = b0 * x + b1 * self.x1 + b2 * self.x2 - a1 * self.y1 - a2 * self.y2
    self.x2, self.x1 = self.x1, x
    self.y2, self.y1 = self.y1, y
    self.out = y
    return y
