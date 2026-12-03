"""7V2: Honda 9G Accord with the Serial Steering V2 (SSV2) board on StarPilot 7.0.

Port of starpilot-2017-accord-ssv2-dom's test_honda_ssv2.py (6.x) to the 7.0 car API, plus the 7.0-only
interactions: the TI / SSV3 paths of the accord-7.0 series stay off, stock AOL stays off (its panda EPS check
reads a 5-byte 0x190 on bus 0, which this car doesn't have), and the TI-car pedal numbers stay stock.
"""
import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import STD_CARGO_KG, Bus, gen_empty_fingerprint, scale_tire_stiffness, structs
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda.hondacan import CanBus, honda_checksum
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.serial_steering import apply_ssv2_steer_torque_limits
from opendbc.car.honda.values import CAR, DBC, SSV2_DBC, SSV2_LIMITS, STEER_THRESHOLD, CarControllerParams, HondaFlags, \
                                     HondaSafetyFlags, get_pt_dbc

STEER_STATUS = 0x190
STEERING_CONTROL = 0xE4
LKAS_HUD = 0x33D


def ssv2_fingerprint(pedal=True, steer_status_len=4, bus=2):
  fingerprint = gen_empty_fingerprint()
  for b in (0, 2):
    fingerprint[b].update({0x158: 8, 0x17C: 8, 0x1A6: 8})
  if pedal:
    fingerprint[0][0x201] = 6
  if steer_status_len is not None:
    fingerprint[bus][STEER_STATUS] = steer_status_len
  return fingerprint


def get_cp(fingerprint=None, pedal=True):
  return CarInterface.get_params(CAR.HONDA_ACCORD_9G, fingerprint or ssv2_fingerprint(pedal), [], False, False, False)


class TestSSV2Platform:
  @pytest.mark.parametrize("steer_status_len,bus", [(4, 2), (5, 0), (None, 0)])
  def test_9g_is_always_ssv2(self, steer_status_len, bus):
    # the fingerprint can't tell the boards apart; on this branch the 9G always runs the SSV2 path
    CP = get_cp(ssv2_fingerprint(steer_status_len=steer_status_len, bus=bus))
    assert CP.flags & HondaFlags.SERIAL_STEERING_V2
    assert get_pt_dbc(CP) == SSV2_DBC

  def test_other_hondas_never_ssv2(self):
    for car in (CAR.HONDA_CIVIC, CAR.ACURA_MDX_3G, CAR.HONDA_ODYSSEY, CAR.HONDA_ACCORD, CAR.HONDA_CRV_5G):
      CP = CarInterface.get_params(car, ssv2_fingerprint(), [], False, False, False)
      assert not CP.flags & HondaFlags.SERIAL_STEERING_V2, car
      assert get_pt_dbc(CP) == DBC[car][Bus.pt]
      assert CanBus(CP).steer == CanBus(CP).lkas

  def test_buses(self):
    CAN = CanBus(get_cp())
    assert CAN.steer == CAN.camera == 2
    assert CAN.lkas == CAN.pt == 0  # LKAS_HUD stays on the car side


class TestSSV2Params:
  def test_tune(self):
    CP = get_cp()
    assert CP.lateralTuning.which() == "pid"
    assert list(CP.lateralTuning.pid.kpV) == pytest.approx([0.4, 0.3])
    assert list(CP.lateralTuning.pid.kiV) == pytest.approx([0., 0.])
    assert list(CP.lateralTuning.pid.kpBP) == pytest.approx([0., 20.])
    assert list(CP.lateralTuning.pid.kiBP) == pytest.approx([0., 20.])
    assert CP.lateralTuning.pid.kf == pytest.approx(0.00006)
    assert CP.steerActuatorDelay == pytest.approx(0.3)
    assert CP.steerLimitTimer == pytest.approx(0.8)

  def test_old_chassis_numbers(self):
    # sunnypilot_SSV2 077d7091e16 ACCORD_NIDEC_4_CYL: mass 3279 lb + STD_CARGO_KG, wheelbase 2.75,
    # centerToFront 0.39 of the wheelbase, steerRatio 13.66, tire_stiffness_factor 0.8467
    CP = get_cp()
    assert CP.mass == pytest.approx(3279. * CV.LB_TO_KG + STD_CARGO_KG)
    assert CP.wheelbase == pytest.approx(2.75)
    assert CP.centerToFront == pytest.approx(2.75 * 0.39)
    assert CP.steerRatio == pytest.approx(13.66)
    assert CP.tireStiffnessFactor == pytest.approx(0.8467)
    front, rear = scale_tire_stiffness(CP.mass, CP.wheelbase, CP.centerToFront, 0.8467)
    assert CP.tireStiffnessFront == pytest.approx(front)
    assert CP.tireStiffnessRear == pytest.approx(rear)

  def test_old_limits(self):
    # the effective LKAS_LIMITS class of sunnypilot_SSV2 077d7091e16, and STEER_THRESHOLD 30
    L = SSV2_LIMITS
    assert (L.STEER_MAX, L.STEER_DELTA_UP, L.STEER_DELTA_DOWN) == (239, 5, 9)
    assert (L.STEER_DRIVER_ALLOWANCE, L.STEER_DRIVER_MULTIPLIER, L.STEER_DRIVER_FACTOR) == (25, 18, 1)
    assert STEER_THRESHOLD[CAR.HONDA_ACCORD_9G] == 30

  def test_steer_max(self):
    params = CarControllerParams(get_cp())
    assert params.STEER_MAX == SSV2_LIMITS.STEER_MAX
    assert params.STEER_LOOKUP == params.STEER_LOOKUP_V == [-239, 0, 239]

  @pytest.mark.parametrize("pedal,word", [(True, 36), (False, 4)])
  def test_safety_params(self, pedal, word):
    # SSV2 adds no safety param: the bus 2 steering rule is part of the plain Nidec TX lists.
    # 36 = NIDEC_ALT | GAS_INTERCEPTOR (pedal 9G), 4 = NIDEC_ALT.
    CP = get_cp(pedal=pedal)
    assert CP.safetyConfigs[0].safetyParam == word
    assert bool(CP.flags & HondaFlags.GAS_INTERCEPTOR) == pedal

  def test_pedal_long_delay_kept(self):
    # 6.x SSV2 kept LongitudinalActuatorDelay 0.30 (49a59da7d8); 7.0 carries it in CarParams
    assert get_cp().longitudinalActuatorDelay == pytest.approx(0.30)


class TestSSV2ExcludesTiAndSsv3:
  @pytest.mark.parametrize("requested", [True, False])
  def test_torque_interceptor_never_selected(self, requested):
    from opendbc.car.honda.torque_interceptor import TI_SAFETY_PARAM, apply_torque_interceptor, ti_qualified, ti_supported
    CP = get_cp()
    before = (CP.safetyConfigs[0].safetyParam, CP.steerActuatorDelay, CP.lateralTuning.which())
    apply_torque_interceptor(CP, requested)
    assert not ti_supported(CP) and not ti_qualified(CP)
    assert not CP.safetyConfigs[0].safetyParam & TI_SAFETY_PARAM
    # no SSV3 or TI lateral tune is layered over the SSV2 tune
    assert (CP.safetyConfigs[0].safetyParam, CP.steerActuatorDelay, CP.lateralTuning.which()) == before

  def test_ssv3_path_off(self):
    from opendbc.car.honda.ssv3 import ssv3_qualified
    CP = get_cp()
    assert not ssv3_qualified(CP)
    ci = CarInterface(CP)
    assert ci.CC.ti is None and ci.CC.ssv3 is None
    assert ci.CS.ti is None and ci.CS.ssv3 is None and ci.CS.ti_presence is None

  def test_stock_aol_not_qualified(self):
    # The panda's Honda stock-AOL mode (548) checks a 5-byte STEER_STATUS on bus 0 for the EPS state. The SSV2
    # car's STEER_STATUS is 4 bytes on bus 2, so that word would block every engagement; the car side never
    # qualifies for it and the word stays 36.
    from opendbc.car.honda.stock_aol import qualified
    CP = get_cp()
    CP.alternativeExperience = 32
    assert not qualified(CP) and not qualified(CP, marked_only=True)
    assert not CP.safetyConfigs[0].safetyParam & HondaSafetyFlags.NIDEC_PEDAL_AOL

  def test_ti_car_pedal_numbers_stock(self):
    from opendbc.car.honda.cruise_brake_deadband import eligible
    from opendbc.car.honda.nidec_brake_scale import NIDEC_ACCEL_PER_UNIT
    CP = get_cp()
    ci = CarInterface(CP)
    assert ci.CC.nidec_interceptor is not None
    assert not ci.CC.nidec_interceptor.guarded
    assert ci.CC.cruise_brake_deadband is None
    assert ci.CC.brake_accel_per_unit == NIDEC_ACCEL_PER_UNIT
    assert not eligible(CP)


class TestSSV2Limits:
  L = SSV2_LIMITS

  def test_rate_up_and_down(self):
    assert apply_ssv2_steer_torque_limits(239, 0, 0, self.L) == self.L.STEER_DELTA_UP
    assert apply_ssv2_steer_torque_limits(-239, 0, 0, self.L) == -self.L.STEER_DELTA_UP
    assert apply_ssv2_steer_torque_limits(0, 200, 0, self.L) == 200 - self.L.STEER_DELTA_DOWN
    assert apply_ssv2_steer_torque_limits(0, -200, 0, self.L) == -200 + self.L.STEER_DELTA_DOWN
    # crossing zero is limited to DELTA_UP on the far side
    assert apply_ssv2_steer_torque_limits(-239, 3, 0, self.L) == -self.L.STEER_DELTA_UP

  def test_max(self):
    last = 0
    for _ in range(200):
      last = apply_ssv2_steer_torque_limits(1000, last, 0, self.L)
    assert last == self.L.STEER_MAX

  @pytest.mark.parametrize("driver", [0, 10, 25, 30, 35, 38, 40, 100, 256])
  def test_driver_window_is_symmetric(self, driver):
    results = {apply_ssv2_steer_torque_limits(cmd * 239, cmd * 239, sgn * driver, self.L) * cmd
               for cmd in (1, -1) for sgn in (1, -1)}
    assert len(results) == 1
    allowed = results.pop()
    expected = max(0, min(self.L.STEER_MAX, self.L.STEER_MAX - (driver - self.L.STEER_DRIVER_ALLOWANCE) * self.L.STEER_DRIVER_MULTIPLIER))
    # starting at the max, one frame can only drop by DELTA_DOWN
    assert allowed == max(expected, self.L.STEER_MAX - self.L.STEER_DELTA_DOWN)

  def test_driver_torque_fades_to_zero(self):
    last = 239
    for _ in range(100):
      last = apply_ssv2_steer_torque_limits(239, last, 40, self.L)
    assert last == 0


# ---- whole CarInterface: parsers, CarState, CarController ----

class Drive:
  """The pedal 9G's car-side traffic (no 0x190 on bus 0) plus the SSV2 board's 4-byte STEER_STATUS on bus 2,
  10 ms per step, through the whole CarInterface. One packer per bus so the counters run on."""

  def __init__(self):
    self.cp = get_cp()
    self.ci = CarInterface(self.cp)
    self.pt_packer = CANPacker(DBC[CAR.HONDA_ACCORD_9G][Bus.pt])
    self.board_packer = CANPacker(SSV2_DBC)
    self.tick = 0

  def frames(self, *, status=0, fatal=0, driver=0, board=True):
    from opendbc.car.honda.tests.test_nidec_interceptor import source_frames
    frames = [f for f in source_frames(self.cp, self.pt_packer, self.tick, sensor=True) if f[0] != STEER_STATUS]
    if board:
      frames.append(self.board_packer.make_can_msg("STEER_STATUS", 2, {
        "STEER_STATUS": status, "LIN_INTERFACE_FATAL_ERROR": fatal, "STEER_TORQUE_SENSOR": driver}))
    return frames

  def step(self, torque=0.0, lat_active=True, **frame_kw):
    t = 1_000_000_000 + self.tick * 10_000_000
    cs = self.ci.update([(t, self.frames(**frame_kw))])
    cc = structs.CarControl(latActive=lat_active, enabled=lat_active)
    cc.actuators.torque = torque
    actuators, sends = self.ci.apply(cc.as_reader(), t)
    self.tick += 1
    return cs, actuators, sends


def decode_e4(sends):
  steer = [m for m in sends if m[0] == STEERING_CONTROL]
  assert len(steer) == 1, steer
  addr, dat, bus = steer[0]
  assert len(dat) == 5
  assert dat[-1] & 0xF == honda_checksum(addr, None, bytearray(dat))
  return bus, int.from_bytes(dat[0:2], "big", signed=True), bool(dat[2] & 0x80), (dat[4] >> 4) & 0x3


class TestSSV2Controller:
  def test_bus_sign_ramp_and_max(self):
    d = Drive()
    torques = []
    for _ in range(60):
      _, _, sends = d.step(1.0)
      bus, torque, request, _ = decode_e4(sends)
      assert bus == 2 and request
      torques.append(torque)
    # positive (left) openpilot torque is negative on CAN, ramped by DELTA_UP to the max
    assert torques[0] == -SSV2_LIMITS.STEER_DELTA_UP
    assert all(b - a == -SSV2_LIMITS.STEER_DELTA_UP for a, b in zip(torques, torques[1:], strict=False) if b > -SSV2_LIMITS.STEER_MAX)
    assert torques[-1] == -SSV2_LIMITS.STEER_MAX
    assert min(torques) >= -SSV2_LIMITS.STEER_MAX

  def test_counter(self):
    d = Drive()
    counters = [decode_e4(d.step(0.5)[2])[3] for _ in range(8)]
    assert all((b - a) % 4 == 1 for a, b in zip(counters, counters[1:], strict=False))

  def test_zero_torque_clears_request(self):
    _, torque, request, _ = decode_e4(Drive().step(0.0)[2])
    assert torque == 0 and not request

  def test_lat_inactive_resets_ramp(self):
    d = Drive()
    for _ in range(60):
      d.step(1.0)
    _, torque, request, _ = decode_e4(d.step(1.0, lat_active=False)[2])
    assert torque == 0 and not request
    # after a one-frame drop the board gets a fresh ramp, not a step back to the old torque
    assert decode_e4(d.step(1.0)[2])[1] == -SSV2_LIMITS.STEER_DELTA_UP

  @pytest.mark.parametrize("driver", [60, -60])
  def test_driver_override_fades(self, driver):
    d = Drive()
    for _ in range(60):
      d.step(1.0)
    for _ in range(40):
      _, _, sends = d.step(1.0, driver=driver)
    assert decode_e4(sends)[1] == 0

  def test_lkas_hud_stays_on_car_bus(self):
    d = Drive()
    hud_buses = set()
    for _ in range(30):
      hud_buses |= {m[2] for m in d.step(1.0)[2] if m[0] == LKAS_HUD}
    assert hud_buses == {0}

  def test_reported_torque(self):
    d = Drive()
    for _ in range(60):
      d.step(1.0)
    _, actuators, _ = d.step(1.0)
    assert actuators.torque == pytest.approx(1.0)
    assert actuators.torqueOutputCan == -SSV2_LIMITS.STEER_MAX


class TestSSV2CarState:
  def test_layout(self):
    packer = CANPacker(SSV2_DBC)
    parser = CANParser(SSV2_DBC, [("STEER_STATUS", 100)], 2)
    frames = [(int(i * 1e7), [packer.make_can_msg("STEER_STATUS", 2, {"STEER_TORQUE_SENSOR": -42, "STEER_STATUS": 3,
                                                                       "LIN_INTERFACE_FATAL_ERROR": 1, "COUNTER": i % 4})])
              for i in range(10)]
    parser.update(frames)
    assert parser.can_valid
    vl = parser.vl["STEER_STATUS"]
    assert (vl["STEER_TORQUE_SENSOR"], vl["STEER_STATUS"], vl["LIN_INTERFACE_FATAL_ERROR"]) == (-42, 3, 1)

  def test_bad_checksum_rejected(self):
    packer = CANPacker(SSV2_DBC)
    parser = CANParser(SSV2_DBC, [("STEER_STATUS", 100)], 2)
    addr, dat, bus = packer.make_can_msg("STEER_STATUS", 2, {"STEER_TORQUE_SENSOR": 10, "COUNTER": 1})
    parser.update([(0, [(addr, bytes(dat[:-1]) + bytes([dat[-1] ^ 0x01]), bus)])])
    assert parser.vl["STEER_STATUS"]["STEER_TORQUE_SENSOR"] == 0

  @pytest.mark.parametrize("status,fatal,temporary,permanent", [
    (0, 0, False, False),     # normal
    (3, 0, False, False),     # low speed lockout
    (4, 0, False, False),     # no torque alert 2
    (2, 0, True, False),      # no torque alert 1
    (6, 0, True, False),      # tmp fault
    (11, 0, True, False),     # EPS fail for oversteer (not in the VAL table)
    (0, 1, False, True),      # LIN interface fatal error
  ])
  def test_faults_and_torque_from_bus_2(self, status, fatal, temporary, permanent):
    d = Drive()
    for _ in range(20):
      cs, _, _ = d.step(0.0, lat_active=False, status=status, fatal=fatal, driver=17)
    assert cs.steeringTorque == 17
    assert cs.steerFaultTemporary == temporary
    assert cs.steerFaultPermanent == permanent
    # the pt bus copy of STEER_STATUS is never registered (the car has none on bus 0)
    assert STEER_STATUS not in d.ci.can_parsers[Bus.pt].message_states

  def test_board_traffic_makes_can_valid(self):
    d = Drive()
    for _ in range(300):
      cs, _, _ = d.step(0.0, lat_active=False)
    assert cs.canValid

  def test_board_silent_is_can_invalid(self):
    # no SSV2 STEER_STATUS on bus 2: the parser times out and openpilot can't engage
    d = Drive()
    for _ in range(300):
      cs, _, _ = d.step(0.0, lat_active=False)
    assert cs.canValid
    for _ in range(300):
      cs, _, _ = d.step(0.0, lat_active=False, board=False)
    assert not cs.canValid
