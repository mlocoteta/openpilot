import json
from pathlib import Path
import unittest
from unittest.mock import patch

from opendbc.car.can_definitions import CanData
from opendbc.car import fw_versions


def recorded_frames():
  fixture = json.loads((Path(__file__).parent / 'testdata/bosch_normal_discovery.json').read_text())
  return [CanData(f['address'], bytes.fromhex(f['data']), f['bus']) for f in fixture['frames']]


class TestHondaNormalDiscovery(unittest.TestCase):
  # accord-e4-angle-fleet: car_helpers keeps Biscuit's Honda-only discovery (Nidec bus 0, no classic-Bosch normal-bus
  # probe), so upstream's classic-Bosch startup and generic-layout fingerprint tests are not carried here.
  def test_incomplete_or_invalid_traffic_cannot_select_honda(self):
    from opendbc.car.honda.discovery import normal_bus_topology
    frames = recorded_frames()
    self.assertTrue(normal_bus_topology([frames]))
    for index, frame in enumerate(frames):
      with self.subTest(index=index):
        others = frames[:index] + frames[index + 1:]
        self.assertFalse(normal_bus_topology([others]))
        for bad in (CanData(frame.address, frame.dat[:-1], frame.src),
                    CanData(frame.address, frame.dat, frame.src + 128),
                    CanData(frame.address, frame.dat, 0),
                    CanData(frame.address, frame.dat[:-1] + bytes([frame.dat[-1] ^ 1]), frame.src)):
          self.assertFalse(normal_bus_topology([[*others, bad]]))
    self.assertFalse(normal_bus_topology([]))
    self.assertFalse(normal_bus_topology([frames + [CanData(frames[0].address, b'', frames[0].src)]]))

  def test_normal_query_filter_executes_live_honda_pt_requests(self):
    switches, buses = [], []

    class Query:
      def __init__(self, send, recv, bus, *args):
        buses.append(bus)

      def get_data(self, timeout):
        return {}

    with patch.object(fw_versions, 'IsoTpParallelQuery', Query):
      fw_versions.get_fw_versions(lambda wait_for_one=False: [], lambda frames: None, switches.append,
                                  query_brand='honda', normal_bus_only=True)
    self.assertIn(1, buses)
    self.assertTrue(switches)
    self.assertFalse(any(switches))
