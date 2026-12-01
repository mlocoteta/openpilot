"""LKAS-armed latch with the master Always On Lateral setting off.

Honda classic Bosch with openpilot longitudinal: with the master setting off and the LKAS button mapped
to the AOL toggle, an LKAS press arms the latch and a second press disarms it. Cruise SET never arms, so
without a press the brake ends lateral and longitudinal together. With the master setting on, or on any
other vehicle, nothing changes.
"""
import pytest

from opendbc.car.honda.values import CAR, HondaFlags
from opendbc.car.structs import car
from openpilot.starpilot import feature_runtime
from openpilot.starpilot.aol.intent import AolSettings, read_settings, vehicle_settings
from openpilot.starpilot.aol.policy import AolVehiclePolicy
from openpilot.starpilot.car.honda.aol import create_intent, policy_for

LKAS = car.CarState.ButtonEvent.Type.lkas
SET = car.CarState.ButtonEvent.Type.decelCruise


class SavedParams:
  def __init__(self, root, **values):
    self.root = root
    for key, value in values.items():
      if value is not None:
        (root / key).write_bytes(value)

  def get_param_path(self, key=''):
    return str(self.root / key)

  def get(self, key, **_kwargs):
    path = self.root / key
    return path.read_bytes() if path.exists() else None

  def get_bool(self, key):
    return self.get(key) == b'1'


def accord(*, longitudinal=True, experience=0):
  cp = car.CarParams.new_message()
  cp.carFingerprint = str(CAR.HONDA_ACCORD)
  cp.brand = 'honda'
  cp.flags = int(CAR.HONDA_ACCORD.config.flags) | int(HondaFlags.BOSCH_ALT_BRAKE)
  cp.openpilotLongitudinalControl = longitudinal
  cp.pcmCruise = not longitudinal
  cp.alternativeExperience = experience
  cp.transmissionType = car.CarParams.TransmissionType.cvt
  cp.fingerprintSource = car.CarParams.FingerprintSource.fw
  config = cp.init('safetyConfigs', 1)
  config[0].safetyModel = car.CarParams.SafetyModel.hondaBosch
  config[0].safetyParam = (3 if longitudinal else 1) | (2080 if longitudinal and experience == 32 else 0)
  return cp.as_reader()


def lkas_mapped(*, enabled=True, arm_only=True):
  return AolSettings(enabled, 0.0, 9, 0, (0, 0, 0), (0, 0, 0), default_physical_buttons=False,
                     lkas_arm_requested=arm_only, lkas_arm_only=arm_only)


class Drive:
  """card.py order: intent.update(), then observe_full_engagement(), every 100 Hz frame."""

  def __init__(self, settings):
    self.intent = create_intent(accord(experience=32), settings)
    self.ns = 1_000_000_000
    self.engaged = False
    self.available = True
    self.idle()

  def step(self, events=()):
    self.ns += 10_000_000
    state = car.CarState.new_message()
    state.canValid = True
    state.cruiseState.available = self.available
    state.gearShifter = car.CarState.GearShifter.drive
    state.vEgo = 15.0
    if events:
      state.buttonEvents = [car.CarState.ButtonEvent(type=button, pressed=pressed) for button, pressed in events]
    state = state.as_reader()
    self.intent.update(state, now_ns=self.ns, standard_enabled=self.engaged, fault_active=False)
    self.intent.observe_full_engagement(state, enabled=self.engaged, active=self.engaged, source_ns=self.ns,
                                        observation_valid=True, now_ns=self.ns, fault_active=False)

  def idle(self, frames=50):
    for _ in range(frames):
      self.step()

  def lkas(self, held_frames=8):
    # Route 0000007c: one press is a 2-3 frame pulse of SCM_BUTTONS at 25 Hz.
    self.step([(LKAS, True)])
    self.idle(held_frames - 1)
    self.step([(LKAS, False)])
    self.idle()

  def engage(self):
    self.step([(SET, True)])
    self.engaged = True
    self.step([(SET, False)])
    self.idle(200)

  def brake(self):
    self.engaged = False
    self.idle(200)

  @property
  def steering(self):
    # aol/runtime.py decide_axes: not pauseLateral and (standard lateral or allowedLatch).
    return not self.intent.pause_lateral and (self.engaged or self.intent.allowed_latch)

  @property
  def state(self):
    return self.intent.allowed_latch, self.intent.pause_lateral, self.steering


@pytest.mark.parametrize('master, lkas, pause, requested, enabled', [
  (None, b'9', None, True, False),
  (b'0', b'9', None, True, False),
  (b'1', b'9', None, False, True),
  (b'0', b'0', None, False, False),
  (b'0', b'3', None, False, False),
  (None, None, None, False, False),
  (b'2', b'9', None, False, False),      # unreadable master value never requests the latch
  (b'0', b'9', b'bad', False, False),    # invalid brake-pause speed keeps AOL off, as before
])
def test_saved_request_needs_explicit_off_and_lkas_toggle(tmp_path, master, lkas, pause, requested, enabled):
  settings = read_settings(SavedParams(tmp_path, AlwaysOnLateral=master, LKASButtonControl=lkas, PauseAOLOnBrake=pause))
  assert (settings.lkas_arm_requested, settings.enabled, settings.lkas_arm_only) == (requested, enabled, False)


def test_only_a_supporting_vehicle_policy_admits_the_request():
  saved = AolSettings(False, 0.0, 9, 0, (0, 0, 0), (0, 0, 0), default_physical_buttons=False, lkas_arm_requested=True)
  assert vehicle_settings(saved, AolVehiclePolicy()) is saved
  assert vehicle_settings(saved, None) is saved
  assert vehicle_settings(saved, AolVehiclePolicy(lkas_arm_when_off=True, lkas_button_supported=False)) is saved
  admitted = vehicle_settings(saved, AolVehiclePolicy(lkas_arm_when_off=True))
  assert (admitted.enabled, admitted.lkas_arm_only, admitted.lkas_action) == (True, True, 9)

  master_on = AolSettings(True, 0.0, 9, 0, (0, 0, 0), (0, 0, 0), default_physical_buttons=False)
  assert vehicle_settings(master_on, AolVehiclePolicy(lkas_arm_when_off=True)) is master_on
  unmapped = AolSettings(False, 0.0, 0, 0, (0, 0, 0), (0, 0, 0))
  assert vehicle_settings(unmapped, AolVehiclePolicy(lkas_arm_when_off=True)) is unmapped


def test_policy_is_limited_to_classic_bosch_with_openpilot_longitudinal():
  assert policy_for(accord()).lkas_arm_when_off
  assert policy_for(accord(experience=32)).lkas_arm_when_off
  assert not policy_for(accord(longitudinal=False)).lkas_arm_when_off
  assert not AolVehiclePolicy().lkas_arm_when_off


def test_runtime_admission_follows_the_vehicle_policy(tmp_path):
  off_mapped = SavedParams(tmp_path / 'a', AlwaysOnLateral=b'0', LKASButtonControl=b'9') if (tmp_path / 'a').mkdir() is None else None
  off_plain = SavedParams(tmp_path / 'b', AlwaysOnLateral=b'0', LKASButtonControl=b'0') if (tmp_path / 'b').mkdir() is None else None
  # The request without CarParams is unchanged: no other vehicle starts the AOL runtime from this mapping.
  assert not feature_runtime.requested(off_mapped, 'aol')
  assert feature_runtime.enabled(off_mapped, accord(), 'aol', {})
  assert not feature_runtime.enabled(off_plain, accord(), 'aol', {})
  assert not feature_runtime.enabled(off_mapped, accord(longitudinal=False), 'aol', {})


def test_without_a_press_set_never_arms_and_the_brake_ends_steering():
  drive = Drive(lkas_mapped())
  assert drive.state == (False, False, False)
  drive.engage()
  assert drive.state == (False, False, True)
  drive.brake()
  assert drive.state == (False, False, False)
  drive.engage()
  assert drive.state == (False, False, True)


def test_lkas_press_arms_and_steering_survives_the_brake():
  drive = Drive(lkas_mapped())
  drive.lkas()
  assert drive.state == (True, False, True)
  drive.engage()
  drive.brake()
  assert drive.state == (True, False, True)


def test_second_press_disarms_and_stays_disarmed_through_set():
  drive = Drive(lkas_mapped())
  drive.lkas()
  drive.lkas()
  assert drive.state == (False, False, False)
  drive.engage()
  assert drive.state == (False, False, True)
  drive.brake()
  assert drive.state == (False, False, False)


def test_press_while_engaged_arms_without_interrupting_cruise_steering():
  drive = Drive(lkas_mapped())
  drive.engage()
  drive.lkas()
  assert drive.state == (True, False, True)
  drive.brake()
  assert drive.state == (True, False, True)
  drive.lkas()
  assert drive.state == (False, False, False)


def test_disarming_while_engaged_keeps_cruise_steering_until_the_brake():
  drive = Drive(lkas_mapped())
  drive.lkas()
  drive.engage()
  drive.lkas()
  assert drive.state == (False, False, True)
  drive.brake()
  assert drive.state == (False, False, False)


def test_short_pulses_toggle_once_each_and_main_off_disarms():
  drive = Drive(lkas_mapped())
  drive.lkas(held_frames=4)
  assert drive.intent.allowed_latch
  for _ in range(10):
    drive.lkas()
  assert drive.intent.allowed_latch
  drive.available = False
  drive.idle()
  assert drive.state == (False, False, False)
  drive.available = True
  drive.idle()
  assert drive.state == (False, False, False)
  drive.lkas()
  assert drive.state == (True, False, True)


def test_master_setting_on_keeps_the_existing_behaviour():
  drive = Drive(lkas_mapped(arm_only=False))
  drive.engage()
  assert drive.state == (True, False, True)       # full engagement arms
  drive.brake()
  assert drive.state == (True, False, True)
  drive.engage()
  drive.lkas()
  assert drive.state == (False, True, False)      # the press pauses steering while cruise stays on
  drive.brake()
  drive.engage()
  assert drive.state == (True, False, True)       # the next engagement arms again


def test_master_setting_off_without_admission_ignores_the_button():
  drive = Drive(lkas_mapped(enabled=False, arm_only=False))
  for _ in range(5):
    drive.lkas()
  assert drive.state == (False, False, False)


class WireSource:
  """Stand-in SubMaster holding one published intent."""

  def __init__(self, latched, *, alive=True):
    from openpilot.starpilot.aol.wire import INTENT_SERVICE, IntentState, encode_intent
    intent = IntentState(producerSessionId='s' * 32, sequence=1, carStateLogMonoTime=1, observedMonoTime=1,
                         validUntilMonoTime=2, allowedLatch=latched, pauseLateral=False, pauseLongitudinal=False,
                         settingsQualified=True, lateralArmed=latched)
    self.data = {INTENT_SERVICE: encode_intent(intent)}
    self.seen = self.valid = {INTENT_SERVICE: True}
    self.alive = {INTENT_SERVICE: alive}

  def __getitem__(self, service):
    return self.data[service]


def test_notice_reads_the_latch_only_in_the_lkas_armed_mode():
  from openpilot.starpilot.aol.latch_notice import latch_state
  assert latch_state(WireSource(True), lkas_mapped()) is True
  assert latch_state(WireSource(False), lkas_mapped()) is False
  assert latch_state(WireSource(True), lkas_mapped(arm_only=False)) is None   # master setting on: no notice
  assert latch_state(WireSource(True), None) is None
  assert latch_state(WireSource(True, alive=False), lkas_mapped()) is None
  assert latch_state(object(), lkas_mapped()) is None


def test_notice_announces_each_change_once_for_three_seconds():
  from openpilot.starpilot.aol.latch_notice import DISABLED_TEXT, ENABLED_TEXT, NOTICE_NS, LatchNotice
  notice = LatchNotice()
  second = 1_000_000_000
  assert notice.observe(False, second) is None                   # the first known state is silent
  assert notice.observe(False, 2 * second) is None
  shown = notice.observe(True, 3 * second)
  assert (shown.alert_text_1, shown.alert_text_2, shown.alert_type) == (ENABLED_TEXT, '', 'alwaysOnLateralLatch/warning')
  assert notice.observe(True, 3 * second + NOTICE_NS - 1).alert_text_1 == ENABLED_TEXT
  assert notice.observe(True, 3 * second + NOTICE_NS) is None
  assert notice.observe(False, 10 * second).alert_text_1 == DISABLED_TEXT
  assert notice.observe(True, 11 * second).alert_text_1 == ENABLED_TEXT   # a quick second press replaces the text
  assert notice.observe(True, 20 * second) is None


def test_notice_stays_silent_across_unknown_state():
  from openpilot.starpilot.aol.latch_notice import LatchNotice
  notice = LatchNotice()
  second = 1_000_000_000
  assert notice.observe(True, second) is None
  assert notice.observe(None, 2 * second) is None
  assert notice.observe(False, 3 * second) is None               # unknown in between: not announced as a change
  assert notice.observe(True, 4 * second) is not None
  assert notice.observe(None, 5 * second) is None                # and an unknown state ends a running notice
