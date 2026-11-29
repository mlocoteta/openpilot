"""Timing the Honda angle mode keeps from the Clarity work: vfn's 0.1 s model-curvature smoothing.

modeld low-passes the model's curvature over LAT_SMOOTH_SECONDS and adds the same time to the delay it tells the model and
controlsd (every runner's action reads modeld's LAT_SMOOTH_SECONDS). 7.0 runs upstream's 0.0 (for action-head models that
smooth internally); the angle-mode EPS was tuned with vfn's 0.1 s, so an angle-mode Honda takes it.
"""
from opendbc.car.honda.values import HondaFlags

LAT_SMOOTH_SECONDS = 0.1


def lateral_smooth_seconds(CP, default: float) -> float:
  """controlsd, modeld: the model-curvature smoothing (and the matching delay) for this car."""
  return LAT_SMOOTH_SECONDS if (CP.brand == "honda" and bool(CP.flags & HondaFlags.MEPS_ANGLE_MODE)) else default
