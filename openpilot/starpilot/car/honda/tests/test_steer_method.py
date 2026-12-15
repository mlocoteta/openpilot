"""accord-combined: HondaSteerMethod -> the board / angle params each source branch reads (starpilot/car/honda/steer_method.py)."""
import pytest

from openpilot.starpilot.car.honda import steer_method as sm


class FakeParams:
  def __init__(self, values=None, broken=()):
    self.values = dict(values or {})
    self.broken = set(broken)
    self.writes = []

  def get(self, key, **_):
    if key in self.broken:
      raise OSError("unreadable")
    return self.values.get(key)

  def get_bool(self, key, **_):
    value = self.get(key)
    return value in (True, b"1", "1")

  def put(self, key, value, block=False):
    self.writes.append((key, value))
    self.values[key] = value

  def put_bool(self, key, value, block=False):
    self.writes.append((key, bool(value)))
    self.values[key] = b"1" if value else b"0"


@pytest.mark.parametrize("raw, expected", [
  (None, None), (b"", None), ("  ", None), (b"ti", "ti"), ("SSV3", "ssv3"), (b" angle\n", "angle"),
  (b"torque", sm.METHOD_INVALID), ("auto", sm.METHOD_INVALID),
])
def test_parse(raw, expected):
  assert sm.parse(raw) == expected


@pytest.mark.parametrize("legacy, expected", [
  ({}, "ssv3"),
  ({"TorqueInterceptorEnabled": b"1"}, "ti"),
  ({"HondaAccordT2FAngleEps": b"1"}, "angle"),
  ({"HondaAccordT2FAngleEps": b"1", "TorqueInterceptorEnabled": b"1"}, "angle"),   # the declared angle EPS wins
])
def test_unset_defaults_to_the_install_time_setup_and_is_stored(legacy, expected):
  params = FakeParams(legacy)
  assert sm.sync_at_start(params) == expected
  assert params.values[sm.PARAM] == expected
  assert sm.requested(params) == expected


@pytest.mark.parametrize("method", sm.METHODS)
def test_sync_writes_the_source_branch_params(method):
  params = FakeParams({sm.PARAM: method.encode(), "TorqueInterceptorEnabled": b"1", "HondaAccordT2FAngleEps": b"1",
                       "AccordSteeringBoard": b"auto", "HondaMepsAngleMode": b"0"})
  assert sm.sync_at_start(params) == method
  assert params.get_bool("TorqueInterceptorEnabled") == (method == "ti")
  assert params.get_bool("HondaAccordT2FAngleEps") == (method == "angle")
  assert sm._text(params.values["AccordSteeringBoard"]) == ("ti" if method == "ti" else "auto")
  if method == "angle":
    assert params.get_bool("HondaMepsAngleMode")
  else:
    assert params.values["HondaMepsAngleMode"] == b"0"   # untouched outside angle


def test_sync_is_idempotent():
  params = FakeParams({sm.PARAM: b"ti"})
  sm.sync_at_start(params)
  params.writes.clear()
  sm.sync_at_start(params)
  assert params.writes == []


@pytest.mark.parametrize("values, broken", [({sm.PARAM: b"torque"}, ()), ({}, (sm.PARAM,))])
def test_unknown_or_unreadable_method_turns_every_board_off(values, broken):
  params = FakeParams({**values, "TorqueInterceptorEnabled": b"1", "HondaAccordT2FAngleEps": b"1"}, broken=broken)
  assert sm.sync_at_start(params) == sm.METHOD_INVALID
  assert not params.get_bool("TorqueInterceptorEnabled")
  assert not params.get_bool("HondaAccordT2FAngleEps")
  assert sm.requested(params) == sm.METHOD_INVALID


def test_head_unit_board_switch_records_the_method():
  from openpilot.starpilot.galaxy import hud_writes
  params = FakeParams({sm.PARAM: b"ti", "TorqueInterceptorEnabled": b"1"})
  hud_writes.write_board(params, "ssv3")
  assert params.values[sm.PARAM] == "ssv3"
  assert sm.sync_at_start(params) == "ssv3"
  assert not params.get_bool("TorqueInterceptorEnabled")


def test_card_syncs_before_reading_the_board_params():
  # card must write the method's params before VehicleStartupPreferences.read and the angle pre-create hook read them
  from pathlib import Path
  source = (Path(__file__).resolve().parents[4] / "selfdrive" / "car" / "card.py").read_text()
  sync = source.index("sync_honda_steer_method(self.params)")
  assert sync < source.index("VehicleStartupPreferences.read(self.params")
  assert sync < source.index("prepare_meps_angle_mode(cp, self.params)")
