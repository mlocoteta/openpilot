import tempfile
import unittest

from opendbc.car import structs
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR
from openpilot.common.params import Params
from openpilot.starpilot.galaxy.settings import AuthorityContext, SettingsChanged, SettingsGateway


def angle_vehicle(car=CAR.HONDA_CLARITY, fw_version=b'39990-TRW,A020\x00\x00'):
  from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode
  return apply_angle_mode(vehicle(car, fw_version), True)


def vehicle(car=CAR.HONDA_CLARITY, fw_version=b'39990-TRW,A020\x00\x00'):
  car_fw = [structs.CarParams.CarFw(ecu=structs.CarParams.Ecu.eps, fwVersion=fw_version, address=0x18DA30F1, subAddress=0)]
  cp = CarInterface.get_params(car, {0: {}, 1: {}, 2: {}}, car_fw, False, False, False)
  cp.carFw = car_fw
  return cp


class TestNightStarSettings(unittest.TestCase):
  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.params = Params(temporary.name)
    self.use(angle_vehicle(), parked=False)   # a Clarity in angle mode

  def use(self, cp, *, parked):
    self.context = AuthorityContext(parked, cp, cp.to_bytes())
    self.gateway = SettingsGateway(self.params, self, clock=lambda: 100.0)

  def sample(self) -> AuthorityContext:
    return self.context

  def page(self, page='night_star'):
    return self.gateway.page(page, 'session', b'generation')

  def labels(self):
    return [row['label'] for row in self.page()['rows']]

  def set(self, label, value=None, direction=0):
    page = self.page()
    index = next(i for i, row in enumerate(page['rows']) if row['label'] == label)
    intent = self.gateway.preview(page['view'], index, direction, 'session', b'generation', value=value)
    return self.gateway.confirm(intent['intent'], 'session', b'generation')

  def test_the_hub_links_the_page(self):
    self.assertIn('Night Star', {row['label'] for row in self.page('hub')['rows']})

  def test_angle_mode_rows_have_no_override_or_controller_rows(self):
    labels = self.labels()
    # the EPS owns the override law in angle mode and the HondaEPS controller is gone: only the angle-mode rows are left
    self.assertEqual(labels[:2], ['Steering Angle Rate Limit', 'Minimum Steer Speed'])
    self.assertEqual(labels[-1], 'Disable Seatbelt Check')
    self.assertFalse({'Override Start Torque', 'Override End Torque', 'Override Fade Up', 'Override Fade Down',
                      'Torque During Override', 'Assist During Override', 'Honda EPS Controller'} & set(labels))
    self.assertFalse(any('Filter' in label or 'Scale' in label for label in labels))

  def test_settings_are_live_onroad(self):
    self.assertTrue(self.set('Minimum Steer Speed', '3'))
    self.assertEqual(self.params.get('HondaMinSteerSpeed'), 3)
    self.assertTrue(self.set('Steering Angle Rate Limit', '120'))
    self.assertEqual(self.params.get('HondaEpsAngleRateLimit'), 120)
    self.assertTrue(self.set('Disable Seatbelt Check', 'On'))
    self.assertTrue(self.params.get_bool('DisableSeatbeltCheck'))

  def test_off_grid_saved_rate_limit_steps_from_where_it_is(self):
    self.params.put('HondaEpsAngleRateLimit', 119, block=True)
    row = next(row for row in self.page()['rows'] if row['label'] == 'Steering Angle Rate Limit')
    self.assertEqual(row['value'], '119')
    self.assertTrue(self.set('Steering Angle Rate Limit', direction=1))   # the Clarity saved 119, off the 10 grid
    self.assertEqual(self.params.get('HondaEpsAngleRateLimit'), 129)

  def test_the_rate_limit_stops_at_the_eps_slew_limit(self):
    # the Clarity EPS's own reference slew limit is about 170 deg/s: nothing above it is offered
    row = next(row for row in self.page()['rows'] if row['label'] == 'Steering Angle Rate Limit')
    self.assertEqual((row['minimum'], row['maximum']), (0.0, 170.0))
    with self.assertRaises(SettingsChanged):
      self.set('Steering Angle Rate Limit', '180')
    self.assertTrue(self.set('Steering Angle Rate Limit', '170'))
    self.assertEqual(self.params.get('HondaEpsAngleRateLimit'), 170)

  def test_an_old_saved_rate_limit_above_the_ceiling_reads_as_the_ceiling(self):
    self.params.put('HondaEpsAngleRateLimit', 1000, block=True)
    row = next(row for row in self.page()['rows'] if row['label'] == 'Steering Angle Rate Limit')
    self.assertEqual(row['value'], '170')
    self.assertTrue(row['available'])

  def test_angle_mode_is_hidden_until_the_eps_announces_an_angle_build(self):
    # the Angle Mode default is "on": the row must not follow it, or a stock / torque PTM Clarity would be offered it
    self.use(vehicle(), parked=False)   # a Clarity in torque mode (no angle build announced yet)
    self.assertNotIn('Angle Mode', self.labels())
    self.params.put_bool('HondaMepsAngleMode', True, block=True)
    self.assertNotIn('Angle Mode', self.labels())
    self.params.put_bool('HondaMepsAngleMode', False, block=True)
    self.assertNotIn('Angle Mode', self.labels())
    self.params.put_bool('HondaAngleEpsAnnounced', True, block=True)    # card saw a layout-4 V3 build on 0x6A4
    self.assertIn('Angle Mode', self.labels())
    self.params.put_bool('HondaMepsAngleMode', True, block=True)
    self.assertIn('Angle Mode', self.labels())                         # the row stays so it can be switched off
    self.params.put_bool('HondaAngleEpsAnnounced', False, block=True)  # cleared: the EPS went back to a stock / PTM image
    self.assertNotIn('Angle Mode', self.labels())

  def test_angle_mode_row_is_shown_while_the_car_runs_angle_mode(self):
    from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode
    self.use(apply_angle_mode(vehicle(), True), parked=True)
    self.assertIn('Angle Mode', self.labels())

  def test_clarity_has_angle_mode_on_by_default(self):
    self.params.put_bool('HondaAngleEpsAnnounced', True, block=True)
    row = next(row for row in self.page()['rows'] if row['label'] == 'Angle Mode')
    self.assertEqual((row['value'], row.get('default_value', 'On')), ('On', 'On'))
    self.assertTrue(self.set('Angle Mode', 'Off'))
    self.assertFalse(self.params.get_bool('HondaMepsAngleMode'))

  def test_angle_mode_is_clarity_only(self):
    self.use(vehicle(CAR.HONDA_CIVIC_BOSCH, b'39990-TBA,C020\x00\x00'), parked=True)
    self.assertNotIn('Angle Mode', self.labels())

  def test_angle_mode_row_follows_the_angle_image(self):
    # a profile car (RDX, Fit) offers Angle Mode only on its angle image ('+'); with angle mode off that image runs its stock
    # torque mode (EPS_MODIFIED cleared), so the page offers the switch back on and none of the torque-EPS rows
    from opendbc.car.honda.honda_meps_angle_mode import apply_angle_mode
    rdx_on = apply_angle_mode(vehicle(CAR.ACURA_RDX_3G, b'39990+TJB+A220\x00\x00'), True)
    self.use(rdx_on, parked=True)
    self.assertIn('Angle Mode', self.labels())
    # build 0x15 owns the override law: every override row is a torque-mode setting and would do nothing, so none is offered
    labels = self.labels()
    self.assertIn('Minimum Steer Speed', labels)
    self.assertFalse({'Override Start Torque', 'Override End Torque', 'Override Fade Up', 'Override Fade Down',
                      'Torque During Override', 'Assist During Override'} & set(labels))
    for car, fw in ((CAR.ACURA_RDX_3G, b'39990+TJB+A220\x00\x00'), (CAR.HONDA_FIT, b'39990+T5R+C030\x00\x00')):
      self.use(apply_angle_mode(vehicle(car, fw), False), parked=True)
      self.assertEqual(self.labels()[:1], ['Angle Mode'], car)
      self.assertNotIn('Override Start Torque', self.labels(), car)
    self.use(vehicle(CAR.ACURA_RDX_3G, b'39990-TJB,A220\x00\x00'), parked=True)   # torque PTM image
    self.assertNotIn('Angle Mode', self.labels())

  def test_the_steer_rate_limiter_has_no_rows(self):
    labels = self.labels()
    self.assertFalse([label for label in labels if 'Rate Limiter' in label or label.startswith('Rate Limit ')])

  def test_angle_cars_get_the_angle_rows(self):
    self.use(angle_vehicle(CAR.HONDA_CIVIC_BOSCH, b'39990+TBA+C020\x00\x00'), parked=True)
    labels = self.labels()
    self.assertNotIn('Honda EPS Controller', labels)
    self.assertEqual(labels[0], 'Steering Angle Rate Limit')

  def test_a_clarity_in_torque_mode_has_no_angle_rows(self):
    # the comma image with no angle build announced steers as a stock EPS: no rate limit, no minimum steer speed, no override rows
    self.use(vehicle(), parked=True)
    self.assertEqual(self.labels(), ['Steering Prediction Time', 'Disable Seatbelt Check'])   # the Clarity's lookahead row stays

  def test_other_cars_see_only_the_seatbelt_check(self):
    self.use(vehicle(fw_version=b'39990-TRW-A010\x00\x00'), parked=True)   # a stock Clarity EPS
    self.assertEqual(self.labels(), ['Disable Seatbelt Check'])


if __name__ == "__main__":
  unittest.main()
