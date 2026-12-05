"""Startup choice for the Honda angle-mode EPS build (opendbc car/honda/honda_meps_angle_mode.py).

HondaMepsAngleMode (Night Star / Galaxy row "Angle Mode", default on) is read once, in card's pre-create hook, before
the car interface, its controller and the first CarParams exist: steerControlType cannot change while driving, so a
change takes effect at the next car start. Unreadable setting -> the default (on).

The Clarity is the same as the rest of the fleet: the setting only applies on an angle image ('+' in both part-number
separator slots, 39990+TRW+A020), which apply_angle_mode checks; a torque PTM image (',') keeps torque mode whatever
the setting says.

An EPS that cannot be queried (the 9th-gen Accord's T2F EPS, no CAN diagnostics) has no firmware version to read: the
owner declares the angle image with HondaAccordT2FAngleEps (default off), and the 0x6A4 build interlock still decides
whether anything steers.
"""
from opendbc.car.honda.honda_meps_angle_mode import ANGLE_MODE_PARAM, DECLARED_EPS_PARAM, apply_angle_mode, declare_angle_eps

DEFAULT = True


def requested(params) -> bool:
  try:
    value = params.get(ANGLE_MODE_PARAM, return_default=True)
  except Exception:   # unknown key (params library not rebuilt), unreadable file
    return DEFAULT
  return DEFAULT if value is None else bool(value)


def declared(params) -> bool:
  try:
    return bool(params.get(DECLARED_EPS_PARAM, return_default=True))
  except Exception:   # unknown key (params library not rebuilt), unreadable file: not declared (default off)
    return False


def prepare(cp, params):
  return apply_angle_mode(declare_angle_eps(cp, declared(params)), requested(params))
