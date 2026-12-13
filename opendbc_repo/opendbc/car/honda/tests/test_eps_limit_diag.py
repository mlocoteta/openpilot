"""0x6A5 (meps/limit_diag.py): the T2F Accord EPS telemetry frame as 8 raw u8 signals (V13-BOOST fork interface spec
2026-12-13: the old EPS_LIMIT_DIAG DBC layout is obsolete, every field is decoded in Python). CANParser validates no checksum
or counter on it, it is optional (absent = no fault, no parser invalidity, nothing changes), and when present CarState keeps
every frame of the batch with its CAN time; steering, carState and the 0xE4 frames are the same with or without it. The
legacy DIAG decoder stays for old rlogs."""
import pytest

from opendbc.can import CANParser
from opendbc.can.dbc import DBC as CANDBC
from opendbc.car import Bus
from opendbc.car.honda.carstate import eps_limit_diag_parsed
from opendbc.car.honda.meps.limit_diag import ADDR, MSG, RAW, decode, decode_angle_out, peak_magnitude
from opendbc.car.honda.meps import telemetry as T
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_cal_status import v4
from opendbc.car.honda.tests.test_rdx_angle_mode import Car
from opendbc.car.honda.values import CAR, DBC

ACCORD_DBC = DBC[CAR.HONDA_ACCORD_9G][Bus.pt]

CASES = [bytes(8), bytes(range(1, 9)), bytes([0xFF] * 8), bytes([3, 1, 0x05, 0, 0x7F, 0xFF, 77, 0x91]),
         bytes([0x80, 0x7F, 0x01, 0xFE, 0x12, 0xAC, 0, 0x90])]


def parse(frames, dbc=ACCORD_DBC):
  cp = CANParser(dbc, [(MSG, float("nan"))], 0)
  out = []
  for i, dat in enumerate(frames):
    cp.update([(1_000_000_000 + i * 4_000_000, [(ADDR, dat, 0)])])
    out.append(dict(cp.vl[MSG]))
  return cp, out


def test_dbc_has_exactly_eight_raw_bytes():
  msg = CANDBC(ACCORD_DBC).name_to_msg[MSG]
  assert msg.address == 0x6A5 and msg.size == 8 and MSG == "EPS_TELEMETRY"
  assert sorted(msg.sigs) == sorted(RAW)
  for name in RAW:
    s = msg.sigs[name]
    assert (s.size, s.is_signed, s.factor, s.offset) == (8, False, 1, 0) and s.calc_checksum is None
  assert "EPS_LIMIT_DIAG" not in CANDBC(ACCORD_DBC).name_to_msg


@pytest.mark.parametrize("dat", CASES)
def test_raw_bytes_round_trip_and_python_decode(dat):
  _, (vl,) = parse([dat])
  assert bytes(int(vl[k]) for k in RAW) == dat
  d = T.decode_6a5_v12(dat)
  assert d["mode"] == T.tag_mode(dat[7])


def test_no_checksum_or_counter_validation():
  # repeated and jumping bytes are all accepted (a Honda COUNTER would reject these)
  frames = [bytes([n, 0, 0, 0, 0, 0, 0, c]) for n, c in enumerate([5, 5, 5, 9, 200, 3, 3])]
  cp, vls = parse(frames)
  assert [int(v["B0"]) for v in vls] == list(range(len(frames)))
  assert cp.can_valid


def test_absent_frame_never_invalidates_the_parser():
  cp = CANParser(ACCORD_DBC, [(MSG, float("nan"))], 0)
  for i in range(300):   # 3 s of other traffic, no 0x6A5
    cp.update([(1_000_000_000 + i * 10_000_000, [(0x1A3, bytes(8), 0)])])
  assert cp.can_valid and not cp.bus_timeout


def test_legacy_diag_decoder_for_old_rlogs():
  b = bytes([0x01, 0x02, 0x80, 0x00, 0x1F, 0x80, 0x00, 0x07])
  d = decode(b)
  assert d["DELIVERED_TORQUE"] == 0x0102 and d["IQ_PEAK"] == -32768 and d["LIMIT_OVERLOAD"] == 1 and d["FAULT_CODE"] == 1
  assert d["EC2A_PEAK"] == -32768 and d["FRAME_COUNTER"] == 7
  assert peak_magnitude(-32768) == 32768 and peak_magnitude(-5) == 5


def test_angle_out_decoder_matches_the_status_frame():
  for out in (0, 1234, -1234, 32767, -32768):
    assert decode_angle_out(v4(out=out)) == out


def test_every_platform_dbc_importing_meps_angle_v2_has_it_clarity_does_not():
  assert 0x6A5 in CANDBC(ACCORD_DBC).addr_to_msg
  assert MSG not in CANDBC(DBC[CAR.HONDA_CLARITY][Bus.pt]).name_to_msg   # its own inline 0x6A2/0x6A4; never parsed there


# --- CarState: the 9th-gen Accord angle car (same harness as test_accord9g_angle_mode) ---

class TeleCar(Car):
  """The V13 EPS: two 0x6A5 frames per 10 ms frame (~246 Hz is 2-3) next to 0x6A2 / 0x6A4."""
  def __init__(self, *a, tele=True, **kw):
    super().__init__(*a, **kw)
    self.tele, self.n = tele, 0

  def frames(self):
    out = super().frames()
    if self.tele:
      for _ in range(2):
        out.append((ADDR, bytes([self.n & 0xFF, 1, 2, 3, 4, 5, 6, 0x91]), self.bus.pt))
        self.n += 1
    return out


def drive(car, n=60):
  out = []
  for i in range(n):
    cs, dat, ok, target = car.step(i > 10, 2.0)
    out.append((cs.steerFaultTemporary, cs.steeringAngleDeg, dat, ok))
  return out


def test_accord_parses_it_only_as_an_optional_message():
  ci = accord()
  assert eps_limit_diag_parsed(ci.CP)
  assert ci.CS.eps_limit_diag.enabled
  assert ci.can_parsers[Bus.pt].message_states[0x6A5].ignore_alive   # frequency nan: never required, never timed out


def test_same_steering_with_or_without_the_frame():
  base, tele = TeleCar(accord(), wheel=-3.0, tele=False), TeleCar(accord(), wheel=-3.0)
  a, b = drive(base), drive(tele)
  assert [x[:2] + x[3:] for x in a] == [x[:2] + x[3:] for x in b]
  assert not any(f for f, *_ in a[8:])
  assert not base.ci.CS.eps_limit_diag.present


def test_carstate_keeps_every_frame_of_the_batch():
  car = TeleCar(accord(), wheel=-3.0)
  drive(car, 40)
  d = car.ci.CS.eps_limit_diag
  assert d.present and d.frame_counter == 0x91 and d.tag_layout
  assert [f[0] for _, f in d.batch] == [(car.n - 2) & 0xFF, (car.n - 1) & 0xFF]
  assert all(f[1:] == bytes([1, 2, 3, 4, 5, 6, 0x91]) for _, f in d.batch)
  assert d.raw == d.batch[-1][1]
