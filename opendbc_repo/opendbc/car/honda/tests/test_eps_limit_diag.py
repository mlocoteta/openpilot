"""0x6A5 EPS_LIMIT_DIAG (DIAG angle EPS firmware, meps/limit_diag.py): the DBC decodes the spec's byte layout, CANParser
validates no checksum or counter on it, it is optional (absent = no fault, no parser invalidity, nothing changes), and
when present CarState only records and logs it; steering, carState and the 0xE4 frames are the same with or without it."""
import pytest

from opendbc.can import CANParser
from opendbc.can.dbc import DBC as CANDBC
from opendbc.car import Bus
from opendbc.car.carlog import carlog
from opendbc.car.honda.carstate import eps_limit_diag_parsed
from opendbc.car.honda.meps.limit_diag import ADDR, MSG, decode, decode_angle_out, peak_magnitude
from opendbc.car.honda.tests.test_accord9g_angle_mode import accord
from opendbc.car.honda.tests.test_eps_cal_status import v4
from opendbc.car.honda.tests.test_rdx_angle_mode import Car
from opendbc.car.honda.values import CAR, DBC

ACCORD_DBC = DBC[CAR.HONDA_ACCORD_9G][Bus.pt]


def frame(delivered=0, iq_peak=0, overload=0, divergence=0, saturation=0, fault=0, fault_code=0, ec2a_peak=0, counter=0):
  """Spec section 2.2, by hand: int16 BE 0-1 / 2-3 / 5-6, byte 4 latches (bits 0-3) | FAULT_CODE (7:4), byte 7 counter."""
  b = bytearray(8)
  b[0:2] = (delivered & 0xFFFF).to_bytes(2, "big")
  b[2:4] = (iq_peak & 0xFFFF).to_bytes(2, "big")
  b[4] = (overload & 1) | (divergence & 1) << 1 | (saturation & 1) << 2 | (fault & 1) << 3 | (fault_code & 0xF) << 4
  b[5:7] = (ec2a_peak & 0xFFFF).to_bytes(2, "big")
  b[7] = counter & 0xFF
  return bytes(b)


CASES = [
  dict(),
  dict(delivered=3840, iq_peak=1234, ec2a_peak=3840, counter=1),
  dict(delivered=-3840, iq_peak=32767, ec2a_peak=3000, counter=255),
  dict(delivered=-1, iq_peak=-32768, ec2a_peak=-32768, counter=128),      # the -32768 peak edge case
  dict(delivered=0x0102, iq_peak=0x0304, ec2a_peak=0x0506, counter=7),   # byte order: MSB first
  dict(overload=1, fault_code=1), dict(divergence=1, fault_code=2), dict(saturation=1, fault_code=3),
  dict(fault=1, fault_code=15), dict(overload=1, divergence=1, saturation=1, fault=1, fault_code=9),
]
KEYS = {"delivered": "DELIVERED_TORQUE", "iq_peak": "IQ_PEAK", "overload": "LIMIT_OVERLOAD", "divergence": "LIMIT_DIVERGENCE",
        "saturation": "LIMIT_SATURATION", "fault": "LIMIT_FAULT", "fault_code": "FAULT_CODE", "ec2a_peak": "EC2A_PEAK",
        "counter": "FRAME_COUNTER"}


def expected(case):
  return {sig: case.get(k, 0) for k, sig in KEYS.items()}


def parse(frames, dbc=ACCORD_DBC):
  cp = CANParser(dbc, [(MSG, float("nan"))], 0)
  out = []
  for i, dat in enumerate(frames):
    cp.update([(1_000_000_000 + i * 20_000_000, [(ADDR, dat, 0)])])
    out.append(dict(cp.vl[MSG]))
  return cp, out


@pytest.mark.parametrize("case", CASES)
def test_dbc_and_hand_decoder_match_the_spec_layout(case):
  _, (vl,) = parse([frame(**case)])
  assert {k: int(v) for k, v in vl.items()} == expected(case)
  assert decode(frame(**case)) == expected(case)


def test_minus_32768_peak_is_a_full_scale_magnitude():
  d = decode(frame(iq_peak=-32768, ec2a_peak=-32768))
  assert d["IQ_PEAK"] == d["EC2A_PEAK"] == -32768
  assert peak_magnitude(-32768) == 32768 and peak_magnitude(32767) == 32767 and peak_magnitude(-5) == 5


def test_no_checksum_or_counter_validation():
  msg = CANDBC(ACCORD_DBC).name_to_msg[MSG]
  assert msg.address == 0x6A5 and msg.size == 8
  assert all(s.type == 0 and s.calc_checksum is None for s in msg.sigs.values()), "0x6A5 has no Honda checksum/counter"
  # repeated and jumping FRAME_COUNTER and arbitrary bytes are all accepted (a Honda COUNTER would reject these)
  frames = [frame(delivered=n, counter=c) for n, c in enumerate([5, 5, 5, 9, 200, 3, 3])]
  cp, vls = parse(frames)
  assert [int(v["DELIVERED_TORQUE"]) for v in vls] == list(range(len(frames)))
  assert cp.can_valid


def test_absent_frame_never_invalidates_the_parser():
  cp = CANParser(ACCORD_DBC, [(MSG, float("nan"))], 0)
  for i in range(300):   # 3 s of other traffic, no 0x6A5
    cp.update([(1_000_000_000 + i * 10_000_000, [(0x1A3, bytes(8), 0)])])
  assert cp.can_valid and not cp.bus_timeout


def test_angle_out_decoder_matches_the_status_frame():
  for out in (0, 1234, -1234, 32767, -32768):
    assert decode_angle_out(v4(out=out)) == out


def test_every_platform_dbc_importing_meps_angle_v2_has_it_clarity_does_not():
  assert 0x6A5 in CANDBC(ACCORD_DBC).addr_to_msg
  assert MSG not in CANDBC(DBC[CAR.HONDA_CLARITY][Bus.pt]).name_to_msg   # its own inline 0x6A2/0x6A4; never parsed there


# --- CarState: the 9th-gen Accord angle car (same harness as test_accord9g_angle_mode) ---

class DiagCar(Car):
  """The DIAG firmware: 0x6A5 every other 10 ms frame (50 Hz) next to 0x6A2 / 0x6A4."""
  def __init__(self, *a, diag=True, skip=(), **kw):
    super().__init__(*a, **kw)
    self.diag, self.skip, self.n = diag, set(skip), 0

  def frames(self):
    out = super().frames()
    if self.diag and self.k % 2 == 1:
      if self.n not in self.skip:
        out.append((ADDR, frame(delivered=100 + self.n, iq_peak=-32768, overload=int(self.n >= 20), fault_code=int(self.n >= 20),
                                ec2a_peak=200, counter=self.n), self.bus.pt))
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


def test_same_steering_with_or_without_the_diag_frame():
  base, diag = DiagCar(accord(), wheel=-3.0, diag=False), DiagCar(accord(), wheel=-3.0)
  a, b = drive(base), drive(diag)
  assert a == b
  assert not any(f for f, *_ in a[8:])
  assert not base.ci.CS.eps_limit_diag.present


def test_carstate_keeps_the_last_frame_and_counts_drops():
  car = DiagCar(accord(), wheel=-3.0, skip={7, 8, 20})
  drive(car)
  d = car.ci.CS.eps_limit_diag
  assert d.present and d.frame_counter == car.n - 1
  assert d.delivered_torque == 100 + car.n - 1 and d.iq_peak == -32768 and d.ec2a_peak == 200
  assert d.latches == (1, 0, 0, 0) and d.fault_code == 1
  assert d.dropped == 3
  assert d.limited_by == d.angle_out - d.delivered_torque


def test_carlog_reports_first_frame_latch_changes_and_gaps(caplog):
  car = DiagCar(accord(), wheel=-3.0, skip={7})
  carlog.propagate = True
  try:
    with caplog.at_level("WARNING"):
      drive(car)
  finally:
    carlog.propagate = False
  lines = [r.getMessage() for r in caplog.records if "EPS_LIMIT_DIAG" in r.getMessage()]
  assert any("first frame" in s for s in lines)
  assert any("gap 1" in s for s in lines)
  assert any("latches overload" in s and "following_error" in s for s in lines)
  assert len(lines) == 3
