"""A Nidec Honda found on normal bus 0 is fingerprinted there, without switching panda CAN1 to the OBD port.

The all-brand OBD scan costs the Fit and the Clarity a ~35k-error CAN1 burst and a latched interruptRateCan2 panda fault,
which blocks every Nidec configuration panda_faults.py does not list (Biscuit-Labs#149). StarPilot testing (4363daf5)
reads a Nidec car on bus 0 only; this is that path.
"""
from unittest.mock import patch

import pytest

from opendbc.car import car_helpers, structs
from opendbc.car.can_definitions import CanData
from opendbc.car.honda.discovery import NIDEC_BUS0_LAYOUTS, nidec_bus0_topology
from opendbc.car.honda.hondacan import honda_checksum
from opendbc.car.honda.values import CAR
from opendbc.car.vin import VIN_UNKNOWN


def frame(bus, address, length, counter=0):
  dat = bytearray(length)
  dat[-1] = (counter & 0x3) << 4
  dat[-1] |= honda_checksum(address, None, dat)
  return CanData(address, bytes(dat), bus)


def layout_frames(layout, counter=0):
  return [frame(bus, address, length, counter) for (bus, address), length in layout.items()]


# The Fit tester's bus-0 answers (EPS = the 0x15 angle image), Biscuit-Labs#149
FIT_FW = [
  structs.CarParams.CarFw(ecu='fwdRadar', fwVersion=b'36161-T5R-A520\x00\x00', address=0x18dab0f1, subAddress=0, bus=0, brand='honda'),
  structs.CarParams.CarFw(ecu='eps', fwVersion=b'39990+T5R+C030\x00\x00', address=0x18da30f1, subAddress=0, bus=0, brand='honda'),
  structs.CarParams.CarFw(ecu='vsa', fwVersion=b'57114-T5R-L220\x00\x00', address=0x18da28f1, subAddress=0, bus=0, brand='honda'),
  structs.CarParams.CarFw(ecu='srs', fwVersion=b'77959-T5R-A230\x00\x00', address=0x18da53f1, subAddress=0, bus=0, brand='honda'),
]


@pytest.mark.parametrize('layout', NIDEC_BUS0_LAYOUTS)
def test_both_nidec_scm_layouts_are_recognised(layout):
  assert nidec_bus0_topology([layout_frames(layout)])


@pytest.mark.parametrize('layout', NIDEC_BUS0_LAYOUTS)
@pytest.mark.parametrize('defect', ('missing', 'length', 'checksum'))
def test_incomplete_or_corrupt_bus0_is_not_nidec(layout, defect):
  for key in layout:
    rows = [f for f in layout_frames(layout) if (f.src, f.address) != key]
    if defect == 'length':
      rows.append(frame(key[0], key[1], layout[key] + 2))  # +1 would turn a 6-byte 0x18F into the other alt layout
    elif defect == 'checksum':
      bad = frame(key[0], key[1], layout[key])
      rows.append(CanData(bad.address, bad.dat[:-1] + bytes([bad.dat[-1] ^ 0x1]), bad.src))
    assert not nidec_bus0_topology([rows]), (key, defect)


class FitBus:
  """The Fit's bus-0 traffic (Nidec alt SCM layout: 0x1A6 + 0x156, 7-byte 0x18F)."""
  def __init__(self):
    self.clock = 10.
    self.counter = 0
    self.switches = []
    self.sent = []

  def recv(self, wait_for_one=False):
    self.clock += .01
    self.counter += 1
    return [layout_frames(NIDEC_BUS0_LAYOUTS[1], self.counter)]

  def send(self, rows):
    self.sent.extend(rows)


def discover(fw):
  bus = FitBus()
  with patch.dict(car_helpers.os.environ, {'FINGERPRINT': '', 'SKIP_FW_QUERY': '', 'DISABLE_FW_CACHE': ''}), \
       patch.object(car_helpers.time, 'monotonic', side_effect=lambda: bus.clock), \
       patch.object(car_helpers.time, 'sleep', side_effect=lambda seconds: setattr(bus, 'clock', bus.clock + seconds)), \
       patch.object(car_helpers, 'get_vin', return_value=(-1, -1, VIN_UNKNOWN)) as vin, \
       patch.object(car_helpers, 'get_fw_versions', return_value=fw) as normal, \
       patch.object(car_helpers, 'get_present_ecus', return_value=set()) as present, \
       patch.object(car_helpers, 'get_fw_versions_ordered', return_value=[]) as full:
    result = car_helpers.fingerprint(bus.recv, bus.send, bus.switches.append, None)
  return result, bus, vin, normal, present, full


def test_fit_is_fingerprinted_on_bus0_without_obd_multiplexing():
  (candidate, _, _, car_fw, source, exact), bus, vin, normal, present, full = discover(FIT_FW)
  assert candidate == CAR.HONDA_FIT and source == structs.CarParams.FingerprintSource.fw and exact
  assert any(fw.ecu == 'eps' and fw.fwVersion == b'39990+T5R+C030\x00\x00' for fw in car_fw)
  assert bus.switches and set(bus.switches) == {False}, 'panda CAN1 must never be switched to the OBD port'
  vin.assert_called_once()
  assert vin.call_args.args[2] == (0,)
  normal.assert_called_once()
  assert normal.call_args.kwargs == {'query_brand': 'honda', 'query_bus': 0}
  present.assert_not_called()
  full.assert_not_called()


def test_nidec_without_one_exact_match_falls_back_to_the_full_scan():
  _, bus, _, normal, present, full = discover([])
  normal.assert_called_once()
  assert True in bus.switches, 'without a single exact Nidec match the OBD scan still runs'
  present.assert_called_once()
  full.assert_called_once()
