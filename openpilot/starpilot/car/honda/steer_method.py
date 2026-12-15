"""9G Accord steering method (accord-combined-7.1.0): one param picks how openpilot steers the car.

  HondaSteerMethod = "ti" | "ssv3" | "angle"   (PERSISTENT STRING, read once at car start, before any CarParams exist)

  ti     Torque Interceptor board on 0x249 (accord-ti-7.1.0's TI path). 0xE4 carries zero torque.
  ssv3   SSV3 serial-steering board: torque 0xE4 with the board's option bits (accord-ti-7.1.0's SSV3 path).
  angle  T2F angle-mode EPS (V15-CHOPSRC fork, accord-e4-angle-lowspeed-7.1.0): 0xE4 angle frames, protocol v3.

Each method is carried by the params its source branch already reads, so the steering code is unchanged:

  method  TorqueInterceptorEnabled  AccordSteeringBoard  HondaAccordT2FAngleEps  HondaMepsAngleMode
  ti      1                         "ti" (forced)        0                       (untouched)
  ssv3    0                         "auto"               0                       (untouched)
  angle   0                         "auto"               1                       1

sync_at_start() writes those before card reads them (card.py, before VehicleStartupPreferences.read and the angle
pre-create hook). The TI is forced ("ti", not "auto"): with method ti a missing TI fails safe (steerFaultTemporary +
"TI board not answering", nothing steers) instead of the source branch's automatic fallback to the SSV3 on the next
start, which would steer with a method the owner did not pick.

Unset (first start after installing this branch): the method is derived from the legacy params, i.e. whatever the car
was set up for at install time (T2F angle EPS declared -> angle, else TI switch on -> ti, else ssv3), and stored.
An unreadable or unknown value is a mismatch: METHOD_INVALID, every board param off (no TI bit, no angle bit, so the
panda allows neither 0x249 nor angle frames), and carstate raises a permanent steering fault with the reason
(opendbc honda/steer_method.py). Only the 9G Accord is affected; on any other car the params are never read.

The head unit's live board switch (galaxy hud_writes.write_board / board_switch) records the new board here too.
"""
from openpilot.common.swaglog import cloudlog

PARAM = "HondaSteerMethod"
TI = "ti"
SSV3 = "ssv3"
ANGLE = "angle"
METHODS = (TI, SSV3, ANGLE)
METHOD_INVALID = "invalid"

TI_PARAM = "TorqueInterceptorEnabled"
BOARD_PARAM = "AccordSteeringBoard"
DECLARED_EPS_PARAM = "HondaAccordT2FAngleEps"
ANGLE_MODE_PARAM = "HondaMepsAngleMode"


def _text(value) -> str:
  if isinstance(value, bytes):
    value = value.decode("ascii", "replace")
  return (value or "").strip().lower()


def parse(value) -> str | None:
  """'ti' / 'ssv3' / 'angle'; None for unset/empty; METHOD_INVALID for anything else."""
  text = _text(value)
  if not text:
    return None
  return text if text in METHODS else METHOD_INVALID


def legacy_method(params) -> str:
  """The method the legacy params describe (the car's setup before this branch)."""
  try:
    if params.get_bool(DECLARED_EPS_PARAM):
      return ANGLE
    if params.get_bool(TI_PARAM):
      return TI
  except Exception:
    cloudlog.exception("steer_method: legacy params unreadable")
  return SSV3


def requested(params) -> str:
  """The configured method, METHOD_INVALID when the param can not be read or holds an unknown value; unset -> legacy."""
  try:
    method = parse(params.get(PARAM))
  except Exception:
    cloudlog.exception("steer_method: HondaSteerMethod unreadable")
    return METHOD_INVALID
  return legacy_method(params) if method is None else method


def legacy_values(method: str) -> dict:
  """The legacy params that carry `method` (see the module table)."""
  if method == TI:
    return {TI_PARAM: True, BOARD_PARAM: TI, DECLARED_EPS_PARAM: False}
  if method == SSV3:
    return {TI_PARAM: False, BOARD_PARAM: "auto", DECLARED_EPS_PARAM: False}
  if method == ANGLE:
    return {TI_PARAM: False, BOARD_PARAM: "auto", DECLARED_EPS_PARAM: True, ANGLE_MODE_PARAM: True}
  # invalid: neither board nor the angle EPS; carstate faults steering with the reason
  return {TI_PARAM: False, BOARD_PARAM: SSV3, DECLARED_EPS_PARAM: False}


def _write(params, values: dict) -> None:
  for key, value in values.items():
    if isinstance(value, bool):
      if params.get_bool(key) != value:
        params.put_bool(key, value)
    elif _text(params.get(key)) != value:
      params.put(key, value)


def sync_at_start(params) -> str:
  """card start: resolve the method (storing a derived default) and write the legacy params that carry it.
  Returns the method (or METHOD_INVALID). Never raises."""
  try:
    stored = parse(params.get(PARAM))
  except Exception:
    cloudlog.exception("steer_method: HondaSteerMethod unreadable")
    stored = METHOD_INVALID
  method = stored
  if stored is None:
    method = legacy_method(params)
    try:
      params.put(PARAM, method)
      cloudlog.warning(f"steer_method: HondaSteerMethod unset, defaulting to the current setup: {method}")
    except Exception:
      cloudlog.exception("steer_method: could not store the derived method")
  try:
    _write(params, legacy_values(method))
  except Exception:
    cloudlog.exception("steer_method: could not write the legacy params")
  cloudlog.warning(f"steer_method: {method}")
  return method


def record_board(params, board: str, block: bool = False) -> None:
  """Head-unit board switch (ti <-> ssv3): the method follows the board, so the next start keeps it."""
  if board in (TI, SSV3):
    params.put(PARAM, board, block=block)
