"""accord-e4: Honda 9G Accord on the modified EPS that takes STEERING_CONTROL 0xE4 over CAN (accord_e4.py).

Platform/params, TI and SSV3 exclusion, and a whole-CarInterface drive: 0xE4 on bus 0 every frame, native units up to
3840, Honda sign/counter/checksum, request bit, rate limit, restart from 0 after a lat drop, and every frame checked
against the panda's E4 rule (libsafety, hondaNidec with the ACCORD_E4 bit).
"""
import pytest

from opendbc.can import CANPacker
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda import accord_e4
from opendbc.car.honda.hondacan import CanBus, honda_checksum
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR, DBC, FW_QUERY_CONFIG, MODIFIED_EPS_FW, STEER_THRESHOLD, CarControllerParams, HondaFlags, \
                                     HondaSafetyFlags

STEER_STATUS = 0x190
STEERING_CONTROL = 0xE4
LKAS_HUD = 0x33D
RATE = 3840 * CarControllerParams.STEER_DELTA_UP / 100  # counts per 10 ms frame


def e4_fingerprint(pedal=True):
  fingerprint = gen_empty_fingerprint()
  fingerprint[0].update({0x158: 8, 0x17C: 8, 0x1A6: 8, 0x18E: 3, STEER_STATUS: 5})
  fingerprint[2].update({0x33D: 5})
  if pedal:
    fingerprint[0][0x201] = 6
  return fingerprint


def get_cp(pedal=True, car_fw=()):
  return CarInterface.get_params(CAR.HONDA_ACCORD_9G, e4_fingerprint(pedal), list(car_fw), False, False, False)


class TestE4Platform:
  def test_9g_is_always_e4(self):
    CP = get_cp()
    assert CP.flags & HondaFlags.EPS_E4
    assert accord_e4.e4_car(CP)
    assert CP.steerControlType == structs.CarParams.SteerControlType.torque

  def test_other_hondas_never_e4(self):
    for car in (CAR.HONDA_CIVIC, CAR.ACURA_MDX_3G, CAR.HONDA_ODYSSEY, CAR.HONDA_ACCORD, CAR.HONDA_CRV_5G):
      CP = CarInterface.get_params(car, e4_fingerprint(), [], False, False, False)
      assert not CP.flags & HondaFlags.EPS_E4, car
      assert not CP.safetyConfigs[-1].safetyParam & HondaSafetyFlags.ACCORD_E4, car

  def test_steering_goes_to_bus_0(self):
    CAN = CanBus(get_cp())
    assert CAN.lkas == CAN.pt == 0

  def test_eps_fw_ids(self):
    for fw in (b'39990-T2F-L310\x00\x00', b'39990+T2F+L310\x00\x00'):
      assert fw in accord_e4.E4_EPS_FW
      assert fw not in MODIFIED_EPS_FW.get(CAR.HONDA_ACCORD_9G, ())
      assert accord_e4.is_e4_eps_fw(fw)
      assert FW_QUERY_CONFIG.fw_version_regex is None or __import__("re").match(FW_QUERY_CONFIG.fw_version_regex, fw), fw
    assert not accord_e4.is_e4_eps_fw(b'39990-T2F-A030\x00\x00')

  def test_eps_fw_does_not_change_anything(self):
    # neither spelling has a ',', so the EPS answering never sets EPS_MODIFIED or dashcamOnly
    for fw in accord_e4.E4_EPS_FW:
      car_fw = [structs.CarParams.CarFw(ecu="eps", fwVersion=fw, address=0x18DA30F1, subAddress=0)]
      CP = get_cp(car_fw=car_fw)
      assert not CP.dashcamOnly and not CP.flags & HondaFlags.EPS_MODIFIED
      assert CP.safetyConfigs[0].safetyParam == get_cp().safetyConfigs[0].safetyParam


class TestE4Params:
  def test_torque_tune(self):
    CP = get_cp()
    assert CP.lateralTuning.which() == "torque"
    assert CP.lateralTuning.torque.latAccelFactor == pytest.approx(accord_e4.E4_LAT_ACCEL_FACTOR)
    assert CP.lateralTuning.torque.friction == pytest.approx(accord_e4.E4_FRICTION)
    assert CP.steerActuatorDelay == pytest.approx(accord_e4.E4_STEER_ACTUATOR_DELAY)

  def test_min_steer_speed_is_eps_gate(self):
    assert get_cp().minSteerSpeed == pytest.approx(5 * CV.KPH_TO_MS)

  def test_chassis_unchanged(self):
    # the 9G platform numbers Mat's car runs today
    CP = get_cp()
    assert CP.wheelbase == pytest.approx(2.78)
    assert CP.steerRatio == pytest.approx(17.5)
    assert STEER_THRESHOLD[CAR.HONDA_ACCORD_9G] == 30

  def test_steer_max_native_no_scaling(self):
    params = CarControllerParams(get_cp())
    assert params.STEER_MAX == 3840
    assert params.STEER_LOOKUP == [-3840, 0, 3840]
    assert params.STEER_LOOKUP_V == [-3840, 0, 3840]
    assert accord_e4.E4_TORQUE_SCALE == 1  # Build 1; Build 2 (6x) is flagged, not implemented
    assert params.STEER_STEP == 1  # every frame, 100 Hz

  @pytest.mark.parametrize("pedal,word", [(True, 36 | 16384), (False, 4 | 16384)])
  def test_safety_params(self, pedal, word):
    CP = get_cp(pedal=pedal)
    assert CP.safetyConfigs[0].safetyParam == word
    assert not CP.safetyConfigs[0].safetyParam & HondaSafetyFlags.TORQUE_INTERCEPTOR

  def test_pedal_long_kept(self):
    # Mat's car keeps the accord-7.0 pedal/brake numbers (same car as the TI build)
    from opendbc.car.honda.cruise_brake_deadband import eligible
    CP = get_cp()
    ci = CarInterface(CP)
    assert CP.longitudinalActuatorDelay == pytest.approx(0.30)
    assert ci.CC.nidec_interceptor is not None and ci.CC.nidec_interceptor.guarded
    assert ci.CC.cruise_brake_deadband is not None and eligible(CP)

  def test_e4_bit_only_strips_on_the_e4_car(self):
    from opendbc.car.honda.nidec_interceptor import qualified
    CP = get_cp()
    assert qualified(CP)
    CP.flags = int(CP.flags) & ~int(HondaFlags.EPS_E4)
    assert not qualified(CP)  # any other car with the bit set is not a pedal word

  def test_stock_aol_word(self):
    from opendbc.car.honda.stock_aol import NIDEC_WORDS, qualified
    CP = get_cp()
    CP.alternativeExperience = 32
    CP.safetyConfigs[0].safetyParam = 548 | 16384
    assert qualified(CP)
    assert 548 | 16384 in NIDEC_WORDS and 4 | 16384 in NIDEC_WORDS


class TestE4ExcludesTiAndSsv3:
  @pytest.mark.parametrize("requested", [True, False])
  def test_torque_interceptor_never_selected(self, requested):
    from opendbc.car.honda.torque_interceptor import TI_SAFETY_PARAM, apply_torque_interceptor, ti_qualified, ti_supported
    CP = get_cp()
    before = (CP.safetyConfigs[0].safetyParam, CP.steerActuatorDelay, CP.lateralTuning.torque.latAccelFactor,
              CP.lateralTuning.torque.friction)
    apply_torque_interceptor(CP, requested)
    assert not ti_supported(CP) and not ti_qualified(CP)
    assert not CP.safetyConfigs[0].safetyParam & TI_SAFETY_PARAM
    after = (CP.safetyConfigs[0].safetyParam, CP.steerActuatorDelay, CP.lateralTuning.torque.latAccelFactor,
             CP.lateralTuning.torque.friction)
    assert after == before

  def test_ssv3_path_off(self):
    from opendbc.car.honda.ssv3 import ssv3_qualified
    CP = get_cp()
    assert not ssv3_qualified(CP)
    ci = CarInterface(CP)
    assert ci.CC.ti is None and ci.CC.ssv3 is None
    assert ci.CS.ti is None and ci.CS.ssv3 is None and ci.CS.ti_presence is None


# ---- whole CarInterface + panda ----

class Drive:
  """The pedal 9G's car-side traffic (5-byte 0x190 STEER_STATUS on bus 0, as on the car today), 10 ms per step,
  through the whole CarInterface; every 0xE4 is also run through libsafety with the car's safety word."""

  def __init__(self, safety=True):
    self.cp = get_cp()
    self.ci = CarInterface(self.cp)
    self.packer = CANPacker(DBC[CAR.HONDA_ACCORD_9G][Bus.pt])
    self.status_packer = CANPacker(DBC[CAR.HONDA_ACCORD_9G][Bus.pt])  # own counter for the replaced 0x190
    self.tick = 0
    self.safety = None
    if safety:
      from opendbc.safety.tests.libsafety import libsafety_py
      self.safety = libsafety_py.libsafety
      self.safety.set_safety_hooks(int(structs.CarParams.SafetyModel.hondaNidec), int(self.cp.safetyConfigs[0].safetyParam))
      self.safety.init_tests()
      self.safety.set_controls_allowed(True)

  def frames(self, *, status=0, driver=0):
    from opendbc.car.honda.tests.test_nidec_interceptor import source_frames
    frames = [f for f in source_frames(self.cp, self.packer, self.tick, sensor=True) if f[0] != STEER_STATUS]
    frames.append(self.status_packer.make_can_msg("STEER_STATUS", 0, {"STEER_STATUS": status, "STEER_TORQUE_SENSOR": driver}))
    return frames

  def step(self, torque=0.0, lat_active=True, **frame_kw):
    t = 1_000_000_000 + self.tick * 10_000_000
    cs = self.ci.update([(t, self.frames(**frame_kw))])
    cc = structs.CarControl(latActive=lat_active, enabled=lat_active)
    cc.actuators.torque = torque
    actuators, sends = self.ci.apply(cc.as_reader(), t)
    self.tick += 1
    if self.safety is not None:
      from opendbc.safety.tests.libsafety import libsafety_py
      for addr, dat, bus in sends:
        if addr == STEERING_CONTROL:
          assert self.safety.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, dat)), (self.tick, dat.hex())
    return cs, actuators, sends


def decode_e4(sends):
  steer = [m for m in sends if m[0] == STEERING_CONTROL]
  assert len(steer) == 1, steer
  addr, dat, bus = steer[0]
  assert len(dat) == 5
  assert dat[-1] & 0xF == honda_checksum(addr, None, bytearray(dat))
  assert dat[2] & 0x0F == 0  # no SSV3 option bits
  assert dat[3] == 0
  return bus, int.from_bytes(dat[0:2], "big", signed=True), bool(dat[2] & 0x80), (dat[4] >> 4) & 0x3


class TestE4Controller:
  def test_bus_sign_ramp_and_max(self):
    d = Drive()
    torques = []
    for _ in range(60):
      bus, torque, request, _ = decode_e4(d.step(1.0)[2])
      assert bus == 0 and request
      torques.append(torque)
    # positive (left) openpilot torque is negative on CAN (Honda: STEER_TORQUE > 0 = right), ramped at the Honda rate
    assert -RATE - 1 <= torques[0] < 0
    assert all(abs(b - a) <= RATE + 1 for a, b in zip(torques, torques[1:], strict=False))
    assert torques[-1] == -3840

  def test_right_is_positive(self):
    d = Drive()
    for _ in range(60):
      _, _, sends = d.step(-1.0)
    assert decode_e4(sends)[1] == 3840

  def test_small_demand_reaches_the_wire(self):
    # 0.002 of full scale = 7 counts; nothing below one count is lost to a dead zone in our code
    d = Drive()
    _, torque, request, _ = decode_e4(d.step(0.002)[2])
    assert request and torque == -7

  def test_sent_every_frame_with_running_counter(self):
    d = Drive()
    counters = [decode_e4(d.step(0.5, lat_active=bool(i % 3))[2])[3] for i in range(12)]
    assert all((b - a) % 4 == 1 for a, b in zip(counters, counters[1:], strict=False))

  def test_not_steering_is_zero_without_request(self):
    _, torque, request, _ = decode_e4(Drive().step(1.0, lat_active=False)[2])
    assert torque == 0 and not request

  def test_lat_drop_restarts_from_zero(self):
    d = Drive()
    for _ in range(60):
      d.step(1.0)
    _, torque, request, _ = decode_e4(d.step(1.0, lat_active=False)[2])
    assert torque == 0 and not request
    # re-engage ramps from 0 (the panda rejects a step back to the old torque)
    assert -RATE - 1 <= decode_e4(d.step(1.0)[2])[1] < 0

  def test_lkas_hud_on_car_bus(self):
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
    assert actuators.torqueOutputCan == -3840


class TestE4CarState:
  def test_driver_torque_and_faults_from_bus_0(self):
    d = Drive(safety=False)
    for _ in range(20):
      cs, _, _ = d.step(0.0, lat_active=False, driver=-17)
    assert cs.steeringTorque == -17
    assert not cs.steerFaultTemporary and not cs.steerFaultPermanent

  def test_can_valid_with_car_traffic(self):
    d = Drive(safety=False)
    for _ in range(300):
      cs, _, _ = d.step(0.0, lat_active=False)
    assert cs.canValid
