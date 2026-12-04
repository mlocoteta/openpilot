"""accord-e4-angle: Honda 9G Accord on the modified EPS that takes STEERING_CONTROL 0xE4 over CAN, ANGLE mode (accord_e4.py).

Platform/params, TI and SSV3 exclusion, and a whole-CarInterface drive: 0xE4 on bus 0 every frame as a protocol-v3 angle
frame (DRIVE 0x4C with the target while steering, STANDBY 0x0D otherwise, request bit never), Honda sign/counter/checksum,
the vehicle-model limiter seeded from the wheel, release on a driver press, and every frame checked against the panda's
E4 angle rule (libsafety, hondaNidec with the ACCORD_E4 bit, fed the same car traffic).
"""
import math

import pytest

from opendbc.can import CANPacker
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.honda import accord_e4
from opendbc.car.honda.hondacan import CanBus, honda_checksum
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.meps.protocol import V3_DRIVE, V3_STANDBY
from opendbc.car.honda.values import CAR, DBC, FW_QUERY_CONFIG, MODIFIED_EPS_FW, STEER_THRESHOLD, HondaFlags, HondaSafetyFlags
from opendbc.car.vehicle_model import VehicleModel, calc_slip_factor

STEER_STATUS = 0x190
STEERING_CONTROL = 0xE4
LKAS_HUD = 0x33D
E4_BIT = 2048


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
  def test_9g_is_always_e4_angle(self):
    CP = get_cp()
    assert CP.flags & HondaFlags.EPS_E4
    assert accord_e4.e4_car(CP)
    assert CP.steerControlType == structs.CarParams.SteerControlType.angle

  def test_other_hondas_never_e4(self):
    for car in (CAR.HONDA_CIVIC, CAR.ACURA_MDX_3G, CAR.HONDA_ODYSSEY, CAR.HONDA_ACCORD, CAR.HONDA_CRV_5G):
      CP = CarInterface.get_params(car, e4_fingerprint(), [], False, False, False)
      assert not CP.flags & HondaFlags.EPS_E4, car
      if CP.safetyConfigs[-1].safetyModel == structs.CarParams.SafetyModel.hondaNidec:
        assert not CP.safetyConfigs[-1].safetyParam & E4_BIT, car

  def test_steering_goes_to_bus_0(self):
    CAN = CanBus(get_cp())
    assert CAN.lkas == CAN.pt == 0

  def test_eps_fw_ids(self):
    import re
    for fw in (b'39990-T2F-L310\x00\x00', b'39990+T2F+L310\x00\x00'):
      assert fw in accord_e4.E4_EPS_FW
      assert fw not in MODIFIED_EPS_FW.get(CAR.HONDA_ACCORD_9G, ())
      assert accord_e4.is_e4_eps_fw(fw)
      assert FW_QUERY_CONFIG.fw_version_regex is None or re.match(FW_QUERY_CONFIG.fw_version_regex, fw), fw
    assert not accord_e4.is_e4_eps_fw(b'39990-T2F-A030\x00\x00')

  def test_eps_fw_does_not_change_anything(self):
    # the '+' spelling must not read as an unknown modified image (dashcam) on this branch either
    for fw in accord_e4.E4_EPS_FW:
      car_fw = [structs.CarParams.CarFw(ecu="eps", fwVersion=fw, address=0x18DA30F1, subAddress=0)]
      CP = get_cp(car_fw=car_fw)
      assert not CP.dashcamOnly and not CP.flags & HondaFlags.EPS_MODIFIED
      assert CP.safetyConfigs[0].safetyParam == get_cp().safetyConfigs[0].safetyParam


class TestE4Params:
  def test_angle_params(self):
    CP = get_cp()
    assert CP.steerActuatorDelay == pytest.approx(accord_e4.E4_STEER_ACTUATOR_DELAY)
    assert CP.minSteerSpeed == pytest.approx(5 * CV.KPH_TO_MS)
    assert CP.maxLateralAccel == pytest.approx(3.5886, abs=1e-3)

  def test_chassis_unchanged(self):
    CP = get_cp()
    assert CP.wheelbase == pytest.approx(2.78)
    assert CP.steerRatio == pytest.approx(17.5)
    assert STEER_THRESHOLD[CAR.HONDA_ACCORD_9G] == 30

  def test_panda_vehicle_model_matches(self):
    # honda_e4.h HONDA_E4_ANGLE_PARAMS
    CP = get_cp()
    assert calc_slip_factor(VehicleModel(CP)) == pytest.approx(-0.0006033389, rel=1e-6)
    import pathlib
    header = (pathlib.Path(__file__).parents[3] / "safety/modes/honda_e4.h").read_text()
    assert ".slip_factor = -0.0006033389," in header and ".steer_ratio = 17.5," in header and ".wheelbase = 2.78," in header

  @pytest.mark.parametrize("pedal,word", [(True, 36 | E4_BIT), (False, 4 | E4_BIT)])
  def test_safety_params(self, pedal, word):
    CP = get_cp(pedal=pedal)
    assert int(HondaSafetyFlags.ACCORD_E4) == E4_BIT
    assert CP.safetyConfigs[0].safetyParam == word
    assert not CP.safetyConfigs[0].safetyParam & (HondaSafetyFlags.TORQUE_INTERCEPTOR | HondaSafetyFlags.MEPS_ANGLE)

  def test_pedal_long_kept(self):
    from opendbc.car.honda.cruise_brake_deadband import eligible
    CP = get_cp()
    ci = CarInterface(CP)
    assert CP.longitudinalActuatorDelay == pytest.approx(0.30)
    assert ci.CC.nidec_interceptor is not None and ci.CC.nidec_interceptor.guarded and ci.CC.nidec_interceptor.learn
    assert ci.CC.cruise_brake_deadband is not None and eligible(CP)

  def test_e4_bit_only_strips_on_the_e4_car(self):
    from opendbc.car.honda.nidec_interceptor import qualified
    CP = get_cp()
    assert qualified(CP)
    CP.flags = int(CP.flags) & ~int(HondaFlags.EPS_E4)
    assert not qualified(CP)

  def test_stock_aol_word(self):
    from opendbc.car.honda.stock_aol import NIDEC_WORDS, qualified
    CP = get_cp()
    CP.alternativeExperience = 32
    CP.safetyConfigs[0].safetyParam = 548 | E4_BIT
    assert qualified(CP)
    assert 548 | E4_BIT in NIDEC_WORDS and 4 | E4_BIT in NIDEC_WORDS


class TestE4ExcludesTiAndSsv3:
  def test_ti_and_ssv3_paths_off(self):
    from opendbc.car.honda.ssv3 import ssv3_qualified
    from opendbc.car.honda.torque_interceptor import ti_qualified
    CP = get_cp()
    assert not ssv3_qualified(CP) and not ti_qualified(CP)
    ci = CarInterface(CP)
    assert ci.CC.ti is None and ci.CC.ssv3 is None and ci.CC.e4_angle is not None
    assert ci.CS.ti is None and ci.CS.ssv3 is None


# ---- whole CarInterface + panda ----

class Drive:
  """The pedal 9G's car-side traffic (5-byte 0x190 STEER_STATUS on bus 0), 10 ms per step, through the whole
  CarInterface; the same bus-0 traffic and every 0xE4 also go through libsafety with the car's safety word."""

  def __init__(self, safety=True, kph=30.):  # = source_frames' WHEEL_SPEEDS, so carState and panda see one speed
    self.cp = get_cp()
    self.ci = CarInterface(self.cp)
    self.packer = CANPacker(DBC[CAR.HONDA_ACCORD_9G][Bus.pt])
    self.status_packer = CANPacker(DBC[CAR.HONDA_ACCORD_9G][Bus.pt])
    self.tick = 0
    self.kph = kph
    self.safety = None
    if safety:
      from opendbc.safety.tests.libsafety import libsafety_py
      self.lib = libsafety_py
      self.safety = libsafety_py.libsafety
      assert self.safety.set_safety_hooks(int(structs.CarParams.SafetyModel.hondaNidec), int(self.cp.safetyConfigs[0].safetyParam)) == 0
      self.safety.init_tests()
      self.safety.set_timer(1_000_000)
      self.safety.set_controls_allowed(True)

  def frames(self, *, angle=0., driver=0):
    from opendbc.car.honda.tests.test_nidec_interceptor import source_frames
    frames = [f for f in source_frames(self.cp, self.packer, self.tick, sensor=True) if f[0] not in (STEER_STATUS, 0x156, 0x158)]
    frames.append(self.status_packer.make_can_msg("STEER_STATUS", 0, {"STEER_STATUS": 0, "STEER_TORQUE_SENSOR": driver}))
    # 0x156 / 0x158 built by hand with their own counters (packers for one DBC share counter state)
    ctr = self.tick & 3
    raw = int(round(-angle * 10)) & 0xFFFF   # STEER_ANGLE factor -0.1
    sensors = bytearray([raw >> 8, raw & 0xFF, 0, 0, 0, ctr << 4])
    sensors[5] |= honda_checksum(0x156, None, sensors)
    speed = int(round(self.kph * 100))
    engine = bytearray([speed >> 8, speed & 0xFF, 0, 0, 0, 0, 0, ctr << 4])
    engine[7] |= honda_checksum(0x158, None, engine)
    frames += [(0x156, bytes(sensors), 0), (0x158, bytes(engine), 0)]
    return frames

  def step(self, angle_des=0.0, lat_active=True, angle=0., driver=0):
    t = 1_000_000_000 + self.tick * 10_000_000
    frames = self.frames(angle=angle, driver=driver)
    if self.safety is not None:
      self.safety.set_timer(1_000_000 + self.tick * 10_000)
      for addr, dat, bus in frames:
        if bus == 0 and addr in (0x156, 0x158):
          self.safety.safety_rx_hook(self.lib.make_CANPacket(addr, bus, dat))  # the first frames may fail the counter check
    cs = self.ci.update([(t, frames)])
    cc = structs.CarControl(latActive=lat_active, enabled=lat_active)
    cc.actuators.steeringAngleDeg = angle_des
    actuators, sends = self.ci.apply(cc.as_reader(), t)
    self.tick += 1
    if self.safety is not None:
      for addr, dat, bus in sends:
        if addr == STEERING_CONTROL:
          assert self.safety.safety_tx_hook(self.lib.make_CANPacket(addr, bus, dat)), (self.tick, dat.hex())
    return cs, actuators, sends


def decode_e4(sends):
  steer = [m for m in sends if m[0] == STEERING_CONTROL]
  assert len(steer) == 1, steer
  addr, dat, bus = steer[0]
  assert len(dat) == 5
  assert dat[-1] & 0xF == honda_checksum(addr, None, bytearray(dat))
  assert dat[3] == 0
  assert not dat[2] & 0x80  # the request bit never: the SSV3 and a torque-map EPS ignore the frame
  return bus, int.from_bytes(dat[0:2], "big", signed=True), dat[2], (dat[4] >> 4) & 0x3


class TestE4Controller:
  def test_drive_and_standby(self):
    d = Drive()
    bus, target, b2, _ = decode_e4(d.step(10., lat_active=False)[2])
    assert bus == 0 and b2 == V3_STANDBY and target == 0
    bus, target, b2, _ = decode_e4(d.step(10.)[2])
    assert bus == 0 and b2 == V3_DRIVE

  def test_sign_and_units(self):
    # + steeringAngleDeg (left) is negative raw, 0.1 deg (the 0x156 STEER_ANGLE raw value, factor -0.1)
    d = Drive()
    targets = [decode_e4(d.step(2.0)[2])[1] for _ in range(100)]
    assert targets[-1] == -20
    assert all(t <= 0 for t in targets)
    d = Drive()
    assert [decode_e4(d.step(-2.0)[2])[1] for _ in range(100)][-1] == 20

  def test_first_target_is_the_wheel(self):
    d = Drive()
    for _ in range(3):
      d.step(0., lat_active=False, angle=-12.3)
    _, target, b2, _ = decode_e4(d.step(-12.3, angle=-12.3)[2])
    assert b2 == V3_DRIVE and target == 123

  def test_rate_limited(self):
    d = Drive()
    targets = [decode_e4(d.step(90.)[2])[1] for _ in range(50)]
    steps = [abs(b - a) for a, b in zip(targets, targets[1:], strict=False)]
    assert max(steps) <= accord_e4.E4_MAX_ANGLE_RATE * 10 + 1
    assert targets[-1] < 0

  def test_sent_every_frame_with_running_counter(self):
    d = Drive()
    counters = [decode_e4(d.step(1., lat_active=bool(i % 3))[2])[3] for i in range(12)]
    assert all((b - a) % 4 == 1 for a, b in zip(counters, counters[1:], strict=False))

  def test_driver_press_releases(self):
    assert accord_e4.E4_RELEASE_ON_DRIVER_PRESS
    d = Drive()
    for _ in range(20):
      d.step(5.)
    _, target, b2, _ = decode_e4(d.step(5., driver=200)[2])
    assert b2 == V3_STANDBY and target == 0
    _, target, b2, _ = decode_e4(d.step(5.)[2])
    assert b2 == V3_DRIVE and abs(target) <= 11  # re-seeded from the wheel (0 deg)

  def test_reported_angle(self):
    d = Drive()
    for _ in range(100):
      _, actuators, sends = d.step(3.)
    assert actuators.steeringAngleDeg == pytest.approx(3.)
    assert actuators.torque == 0. and actuators.torqueOutputCan == decode_e4(sends)[1] == -30

  def test_lkas_hud_on_car_bus(self):
    d = Drive()
    hud_buses = set()
    for _ in range(30):
      hud_buses |= {m[2] for m in d.step(1.0)[2] if m[0] == LKAS_HUD}
    assert hud_buses == {0}

  def test_panda_blocks_what_the_sender_never_sends(self):
    d = Drive()
    d.step(0.)
    for b2, target in ((0x80 | V3_DRIVE, 5), (0x0C, 0), (V3_STANDBY, 5)):
      dat = bytearray([(target >> 8) & 0xFF, target & 0xFF, b2, 0, 0])
      dat[4] = honda_checksum(STEERING_CONTROL, None, dat)
      assert not d.safety.safety_tx_hook(d.lib.make_CANPacket(STEERING_CONTROL, 0, bytes(dat)))


class TestE4CarState:
  def test_driver_torque_from_bus_0(self):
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
    assert math.isfinite(cs.steeringAngleDeg)
