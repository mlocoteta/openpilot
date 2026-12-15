"""Head-unit next-start writes: POST /api/hud/steeringBoard (9G TI/SSV3), POST /api/hud/openpilotEnabled (datalogger),
their refusals / no-lock-out rules (galaxy/hud_writes.py) and the /api/hud steeringBoard / openpilotEnabled objects."""

import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
from openpilot.starpilot.galaxy.server import make_server
from openpilot.starpilot.galaxy import hud_writes

NOW = 1794000000.0
DAY = 86400
OFFROAD = 'Used when openpilot starts'
STAGED = 'Saved: applies at next start'


class FakeParams:
  """Shared store; the server builds a new Params() per request. Values as 7.0 Params.get returns them (typed)."""
  values = {}
  writes = []
  unreadable = set()

  def get(self, key):
    if key in FakeParams.unreadable:
      raise OSError(key)
    return FakeParams.values.get(key)

  def get_bool(self, key):
    if key in FakeParams.unreadable:
      raise OSError(key)
    return bool(FakeParams.values.get(key))

  def put(self, key, value, block=False):
    FakeParams.values[key] = value
    FakeParams.writes.append((key, value))

  def put_bool(self, key, value, block=False):
    FakeParams.values[key] = value
    FakeParams.writes.append((key, value))

  def remove(self, key):
    FakeParams.values.pop(key, None)
    FakeParams.writes.append((key, None))


def parked(**extra):
  FakeParams.values = {'IsOffroad': True, 'IsEngaged': False, 'TorqueInterceptorEnabled': True, 'AccordSteeringBoard': 'auto',
                       'OpenpilotEnabledToggle': True, **extra}
  FakeParams.writes = []
  FakeParams.unreadable = set()


class HudWritesServerTest(unittest.TestCase):
  def setUp(self):
    parked(AccordSteeringBoardSeen={'ti': NOW - DAY, 'ssv3': NOW - DAY, 'ssv3Firmware': 3})
    self.gap = mock.patch.object(hud_writes, 'WRITE_GAP_S', 0.0)
    self.gap.start()
    self.wall = mock.patch.object(hud_writes, '_wall', return_value=NOW)
    self.wall.start()
    # no card in most tests: galaxy waits SWITCH_WAIT_S for its answer, then stages
    self.wait = mock.patch.multiple(hud_writes, SWITCH_WAIT_S=0.3, SWITCH_POLL_S=0.01)
    self.wait.start()
    self.directory = tempfile.TemporaryDirectory()
    owner = GalaxyAccessOwner(Path(self.directory.name) / 'access')
    self.server = make_server(port=0, owner=owner)
    self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    self.thread.start()
    status, _, headers = self.req('GET', '/api/auth/session')
    self.assertEqual(status, 200)
    self.cookie = headers['Set-Cookie'].split(';', 1)[0]
    fake = types.ModuleType('openpilot.common.params'); fake.Params = FakeParams
    self.patch = mock.patch.dict(sys.modules, {'openpilot.common.params': fake})
    self.patch.start()

  def tearDown(self):
    self.patch.stop(); self.gap.stop(); self.wall.stop(); self.wait.stop()
    self.server.shutdown(); self.thread.join(2); self.server.server_close(); self.directory.cleanup()

  def req(self, method, path, body=None, cookie=None):
    c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
    try:
      h = {'Cookie': cookie} if cookie else {}
      if method == 'POST': h['Origin'] = f'http://127.0.0.1:{self.server.server_port}'   # Galaxy mutations: same-origin only
      data = None
      if body is not None:
        data = json.dumps(body).encode(); h['Content-Type'] = 'application/json'; h['Content-Length'] = str(len(data))
      c.request(method, path, body=data, headers=h)
      r = c.getresponse()
      return r.status, r.read(), dict(r.getheaders())
    finally:
      c.close()

  def board(self, board):
    status, body, _ = self.req('POST', '/api/hud/steeringBoard', {'board': board}, self.cookie)
    return status, json.loads(body)

  def enabled(self, value):
    status, body, _ = self.req('POST', '/api/hud/openpilotEnabled', {'enabled': value}, self.cookie)
    return status, json.loads(body)

  # ---- steeringBoard
  def test_auth_required(self):
    self.assertEqual(self.req('POST', '/api/hud/steeringBoard', {'board': 'ssv3'})[0], 401)
    self.assertEqual(self.req('POST', '/api/hud/openpilotEnabled', {'enabled': False})[0], 401)
    self.assertEqual(FakeParams.writes, [])

  def test_offroad_writes_params(self):
    self.assertEqual(self.board('ssv3'), (200, {'applied': 'now', 'board': 'ssv3', 'reason': OFFROAD}))
    self.assertEqual(self.board('ti'), (200, {'applied': 'now', 'board': 'ti', 'reason': OFFROAD}))
    self.assertEqual(FakeParams.writes, [
      ('AccordSteeringBoardPrevious', 'ti'), ('TorqueInterceptorEnabled', False), ('AccordSteeringBoard', 'auto'),
      ('HondaSteerMethod', 'ssv3'),   # accord-combined: the steering method follows the board
      ('AccordSteeringBoardPrevious', 'ssv3'), ('TorqueInterceptorEnabled', True), ('AccordSteeringBoard', 'auto'),
      ('HondaSteerMethod', 'ti')])

  def test_400_unknown_board(self):
    for bad in ({'board': 'TI'}, {'board': 'eps'}, {'board': 1}, {}, {'key': 'TorqueInterceptorEnabled', 'value': 1}):
      self.assertEqual(self.req('POST', '/api/hud/steeringBoard', bad, self.cookie)[0], 400, bad)
    self.assertEqual(FakeParams.writes, [])

  def test_onroad_write_without_card_is_staged_not_live(self):
    for offroad in (False, None):   # onroad, or IsOffroad missing (manager not up / unknown); no card answers
      parked(AccordSteeringBoardSeen={'ti': NOW - DAY, 'ssv3': NOW - DAY, 'ssv3Firmware': 3})
      FakeParams.values['IsOffroad'] = offroad
      self.assertEqual(self.board('ssv3'), (200, {'applied': 'after_disengage', 'board': 'ssv3', 'staged': True,
                                                  'reason': STAGED}), offroad)
      self.assertEqual(self.enabled(False), (200, {'applied': 'next_start', 'enabled': False, 'staged': True}), offroad)
      self.assertEqual(FakeParams.values['AccordSteeringBoardPending'], 'ssv3')
      self.assertEqual(FakeParams.values['OpenpilotEnabledPending'], '0')
      self.assertNotIn('AccordSteeringBoardSwitch', FakeParams.values)    # request taken back
      self.assertNotIn('TorqueInterceptorEnabled', [w[0] for w in FakeParams.writes])
      self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], True)    # live params untouched
      self.assertIs(FakeParams.values['OpenpilotEnabledToggle'], True)

  def test_engaged_write_is_staged(self):
    FakeParams.values['IsEngaged'] = True
    self.assertEqual(self.board('ssv3')[1].get('staged'), True)
    self.assertEqual(self.enabled(False)[1].get('staged'), True)
    self.assertEqual(FakeParams.values['AccordSteeringBoardPending'], 'ssv3')
    self.assertEqual(FakeParams.values['OpenpilotEnabledPending'], '0')
    self.assertNotIn('TorqueInterceptorEnabled', [w[0] for w in FakeParams.writes])

  def test_reenable_onroad_is_staged(self):
    parked(OpenpilotEnabledToggle=False); FakeParams.values['IsOffroad'] = False
    self.assertEqual(self.enabled(True), (200, {'applied': 'next_start', 'enabled': True, 'staged': True}))
    self.assertEqual(FakeParams.values['OpenpilotEnabledPending'], '1')
    self.assertIs(FakeParams.values['OpenpilotEnabledToggle'], False)

  def test_staged_applied_on_offroad(self):
    FakeParams.values['IsOffroad'] = False
    self.board('ssv3'); self.enabled(False)
    self.assertEqual(hud_writes.apply_pending(FakeParams()), [])           # still onroad: nothing
    self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], True)
    FakeParams.values['IsOffroad'] = True; FakeParams.values['IsEngaged'] = True
    self.assertEqual(hud_writes.apply_pending(FakeParams()), [])           # stale engaged flag: wait
    FakeParams.values['IsEngaged'] = False
    self.assertEqual(hud_writes.apply_pending(FakeParams()), ['AccordSteeringBoardPending', 'OpenpilotEnabledPending'])
    self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], False)
    self.assertEqual(FakeParams.values['AccordSteeringBoard'], 'auto')
    self.assertEqual(FakeParams.values['AccordSteeringBoardPrevious'], 'ti')
    self.assertIs(FakeParams.values['OpenpilotEnabledToggle'], False)
    self.assertNotIn('AccordSteeringBoardPending', FakeParams.values)      # cleared
    self.assertNotIn('OpenpilotEnabledPending', FakeParams.values)
    self.assertEqual(hud_writes.apply_pending(FakeParams()), [])           # idempotent

  def test_pending_applier_step(self):
    FakeParams.values['IsOffroad'] = False
    self.board('ssv3')
    applier = hud_writes.PendingApplier(FakeParams)
    applier.step(); self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], True)
    FakeParams.values['IsOffroad'] = True
    applier.step(); self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], False)

  def test_offroad_write_supersedes_staged(self):
    FakeParams.values['IsOffroad'] = False
    self.board('ssv3'); self.enabled(False)
    FakeParams.values['IsOffroad'] = True
    self.assertEqual(self.board('ti'), (200, {'applied': 'now', 'board': 'ti', 'reason': OFFROAD}))
    self.assertEqual(self.enabled(True), (200, {'applied': 'next_start', 'enabled': True}))
    self.assertNotIn('AccordSteeringBoardPending', FakeParams.values)
    self.assertNotIn('OpenpilotEnabledPending', FakeParams.values)
    self.assertEqual(hud_writes.apply_pending(FakeParams()), [])
    self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], True)

  def test_staged_switch_back_allowed(self):
    # TI last seen 40 days ago, now configured SSV3: onroad switch to TI still staged (previous / last drive board)
    parked(AccordSteeringBoardSeen={'ti': NOW - 40 * DAY, 'ssv3': NOW, 'ssv3Firmware': 3}, TorqueInterceptorEnabled=False,
           AccordSteeringBoardPrevious='ti')
    FakeParams.values['IsOffroad'] = False
    self.assertEqual(self.board('ti'), (200, {'applied': 'after_disengage', 'board': 'ti', 'staged': True, 'reason': STAGED}))
    parked(AccordSteeringBoardSeen={'ti': None, 'ssv3': NOW, 'ssv3Firmware': 3}, TorqueInterceptorEnabled=False)
    FakeParams.values['IsOffroad'] = False
    self.assertEqual(self.board('ti')[0], 409)     # board not fitted: refused onroad too
    self.assertEqual(FakeParams.writes, [])

  def test_unreadable_stages(self):
    for key in ('IsOffroad', 'IsEngaged'):
      FakeParams.unreadable = {key}
      self.assertEqual(self.board('ssv3')[1].get('staged'), True, key)
      self.assertEqual(self.enabled(False)[1].get('staged'), True, key)
    self.assertNotIn('TorqueInterceptorEnabled', [w[0] for w in FakeParams.writes])

  def test_409_absent_board(self):
    FakeParams.values['AccordSteeringBoardSeen'] = {'ti': NOW - DAY, 'ssv3': None, 'ssv3Firmware': None}
    status, body = self.board('ssv3')
    self.assertEqual(status, 409); self.assertIn('SSV3', body['error']); self.assertEqual(body['applied'], 'refused')
    FakeParams.values['AccordSteeringBoardSeen'] = {'ti': NOW - DAY, 'ssv3': NOW - 31 * DAY, 'ssv3Firmware': 2}   # too old
    self.assertEqual(self.board('ssv3')[0], 409)
    FakeParams.values.pop('AccordSteeringBoardSeen')   # no record at all: refuse
    self.assertEqual(self.board('ssv3')[0], 409)
    self.assertEqual(FakeParams.writes, [])
    FakeParams.values['AccordSteeringBoardSeen'] = {'ti': None, 'ssv3': NOW - 29 * DAY, 'ssv3Firmware': 2}
    self.assertEqual(self.board('ssv3')[0], 200)

  def test_429_one_write_per_5_s(self):
    self.patch.stop()   # make_server's own settings owner must see the real Params module
    with mock.patch.object(hud_writes, 'WRITE_GAP_S', 5.0):
      owner = GalaxyAccessOwner(Path(self.directory.name) / 'access2')
      server = make_server(port=0, owner=owner)
      thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
      thread.start()
    self.patch.start()
    try:
      self.server, saved = server, self.server
      status, _, headers = self.req('GET', '/api/auth/session')
      self.cookie = headers['Set-Cookie'].split(';', 1)[0]
      FakeParams.values['AccordSteeringBoardSeen'] = {'ti': None, 'ssv3': None}
      FakeParams.values['TorqueInterceptorEnabled'] = False
      self.assertEqual(self.board('ti')[0], 409)                 # refusals don't use up the window
      FakeParams.values['AccordSteeringBoardSeen'] = {'ti': NOW - DAY, 'ssv3': NOW - DAY}
      FakeParams.values['TorqueInterceptorEnabled'] = True
      self.assertEqual(self.board('ssv3')[0], 200)
      self.assertEqual(self.board('ti')[0], 429)
      self.assertEqual(self.enabled(False)[0], 200)              # separate window per setting
      self.assertEqual(self.enabled(True)[0], 429)
      self.assertEqual(len([w for w in FakeParams.writes if w[0] == 'TorqueInterceptorEnabled']), 1)
    finally:
      self.server = saved
      server.shutdown(); thread.join(2); server.server_close()

  def test_switch_back_to_ti_after_ssv3_only_drives(self):
    # TI drives recorded the TI 40 days ago; then the car was switched to SSV3 and only SSV3 drives followed (the TI
    # never talks there, so the record never moves). Switching back to the TI must still work.
    FakeParams.values['AccordSteeringBoardSeen'] = {'ti': NOW - 40 * DAY, 'ssv3': NOW - DAY, 'ssv3Firmware': 3}
    self.assertEqual(self.board('ssv3')[0], 200)
    self.assertEqual(FakeParams.values['AccordSteeringBoardPrevious'], 'ti')
    self.assertEqual(self.board('ti'), (200, {'applied': 'now', 'board': 'ti', 'reason': OFFROAD}))
    # also with no Previous record (switched on the comma's own UI): the last drive's board counts
    parked(AccordSteeringBoardSeen={'ti': None, 'ssv3': NOW, 'ssv3Firmware': 3}, TorqueInterceptorEnabled=False)
    with mock.patch.object(hud_writes, 'last_drive_board', return_value='ti'):
      self.assertEqual(self.board('ti')[0], 200)
    parked(AccordSteeringBoardSeen={'ti': None, 'ssv3': NOW, 'ssv3Firmware': 3}, TorqueInterceptorEnabled=False)
    self.assertEqual(self.board('ti')[0], 409)   # never fitted, never configured: refused
    self.assertEqual(self.board('ssv3')[0], 200)  # the configured board is always fine

  def test_ti_recorded_within_30_days(self):
    parked(AccordSteeringBoardSeen={'ti': NOW - 29 * DAY, 'ssv3': NOW, 'ssv3Firmware': 3}, TorqueInterceptorEnabled=False)
    self.assertEqual(self.board('ti')[0], 200)

  # ---- live switch: galaxy -> running card (board_switch.BoardSwitch) -> answer
  def run_card(self, running='ti', CS=None, CC=None):
    from openpilot.starpilot.car.honda import board_switch as bs
    from openpilot.starpilot.car.honda.tests.test_board_switch import cp, cs, cc
    patch = mock.patch.multiple(bs, DWELL_S=0.05, POLL_FRAMES=1)
    patch.start(); self.addCleanup(patch.stop)
    card = bs.BoardSwitch(cp(running), FakeParams())
    stop = threading.Event()
    def loop():
      while not stop.is_set():
        card.update(CS or cs(), CC or cc(), True)
        stop.wait(0.005)
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    self.addCleanup(lambda: (stop.set(), thread.join(1)))
    stop.wait(0.1)   # dwell met before the request
    return bs

  def onroad(self):
    FakeParams.values['IsOffroad'] = False

  def test_live_switch_applies_now(self):
    self.onroad()
    bs = self.run_card('ti')
    status, body = self.board('ssv3')
    self.assertEqual((status, body['applied'], body['board']), (200, 'now', 'ssv3'))
    self.assertEqual(body['reason'], 'Switching, about 10 s')
    self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], False)
    self.assertIs(FakeParams.values[bs.CYCLE_PARAM], True)               # controlled onroad re-init
    self.assertNotIn('AccordSteeringBoardPending', FakeParams.values)    # nothing staged
    self.assertNotIn(bs.SWITCH_PARAM, FakeParams.values)

  def test_live_switch_refused_while_engaged(self):
    from openpilot.starpilot.car.honda.tests.test_board_switch import cc
    self.onroad(); FakeParams.values['IsEngaged'] = True
    bs = self.run_card('ti', CC=cc(enabled=True, lat=True))
    status, body = self.board('ssv3')
    self.assertEqual(status, 409)
    self.assertEqual(body, {'applied': 'refused', 'board': 'ssv3', 'reason': bs.REFUSE_ENGAGED, 'error': bs.REFUSE_ENGAGED})
    self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], True)
    self.assertNotIn(bs.CYCLE_PARAM, FakeParams.values)
    self.assertNotIn('AccordSteeringBoardPending', FakeParams.values)    # refused, not queued

  def test_live_switch_refused_while_moving(self):
    from openpilot.starpilot.car.honda.tests.test_board_switch import cs
    self.onroad()
    bs = self.run_card('ti', CS=cs(8.0))
    status, body = self.board('ssv3')
    self.assertEqual((status, body['applied'], body['reason']), (409, 'refused', bs.REFUSE_MOVING))
    self.assertIs(FakeParams.values['TorqueInterceptorEnabled'], True)

  def test_live_switch_same_board(self):
    self.onroad()
    bs = self.run_card('ssv3')
    FakeParams.values['TorqueInterceptorEnabled'] = False
    self.assertEqual(self.board('ssv3'), (200, {'applied': 'now', 'board': 'ssv3', 'reason': 'already active'}))
    self.assertNotIn(bs.CYCLE_PARAM, FakeParams.values)

  # ---- openpilotEnabled
  def test_datalogger_disable_then_enable(self):
    self.assertEqual(self.enabled(False), (200, {'applied': 'next_start', 'enabled': False}))
    self.assertIs(FakeParams.values['OpenpilotEnabledToggle'], False)
    self.assertEqual(self.enabled(True), (200, {'applied': 'next_start', 'enabled': True}))
    self.assertIs(FakeParams.values['OpenpilotEnabledToggle'], True)
    self.assertEqual(FakeParams.writes, [('OpenpilotEnabledToggle', False), ('OpenpilotEnabledToggle', True)])

  def test_disable_refusals(self):
    for bad in ({'enabled': 'false'}, {'enabled': 0}, {}, {'enabled': None}):
      self.assertEqual(self.req('POST', '/api/hud/openpilotEnabled', bad, self.cookie)[0], 400, bad)
    self.assertEqual(FakeParams.writes, [])

  def test_reenable_never_locked_out_offroad(self):
    # stale IsEngaged, no board record, no CarParams: turning openpilot back on only needs offroad
    parked(OpenpilotEnabledToggle=False, IsEngaged=True)
    FakeParams.unreadable = {'IsEngaged', 'AccordSteeringBoardSeen', 'CarParamsPersistent'}
    self.assertEqual(self.enabled(True), (200, {'applied': 'next_start', 'enabled': True}))
    FakeParams.values['IsOffroad'] = False
    FakeParams.values['OpenpilotEnabledToggle'] = False
    self.assertEqual(self.enabled(True)[1].get('staged'), True)   # while driving: staged, not live
    self.assertIs(FakeParams.values['OpenpilotEnabledToggle'], False)

  def test_commalink_allowlist(self):
    from openpilot.starpilot.commalink.daemon import Allow
    import inspect
    src = inspect.getsource(Allow)
    self.assertIn('"/api/hud/steeringBoard"', src)
    self.assertIn('"/api/hud/openpilotEnabled"', src)


class SteeringBoardHudTest(unittest.TestCase):
  def test_board_frames(self):
    from openpilot.starpilot.galaxy.hud import board_frames
    F = types.SimpleNamespace
    batches = [[F(src=0, address=0x24A, dat=bytes(8)), F(src=2, address=0x208, dat=bytes([0x42, 0, 0]))],
               [F(src=0, address=0x190, dat=bytes(5)), F(src=0, address=0x208, dat=bytes([0x43, 0x00, 0x16]))]]
    self.assertEqual(board_frames(batches), (True, True, 3))
    self.assertEqual(board_frames([[F(src=0, address=0x190, dat=bytes(4))]]), (False, False, None))

  def test_object(self):
    from openpilot.starpilot.galaxy.hud import empty, steering_board, TI_SAFETY_PARAM
    def cp(param, passive=False):
      return types.SimpleNamespace(brand='honda', passive=passive,
                                   safetyConfigs=[types.SimpleNamespace(safetyModel='hondaNidec', safetyParam=param)])
    on_ti = steering_board(cp(548 | TI_SAFETY_PARAM), False, 'auto', {'ti': True, 'ssv3': True, 'version': 3}, None, NOW)
    self.assertEqual(on_ti, {'configured': 'ssv3', 'active': 'ti', 'tiPresent': True, 'ssv3Present': True, 'ssv3Firmware': 3,
                             'tiLastSeen': None, 'ssv3LastSeen': None, 'staged': None, 'pendingRestart': True,
                             'liveSwitch': True})
    same = steering_board(cp(548), False, '', {'ssv3': True}, None, NOW)
    self.assertEqual((same['active'], same['pendingRestart'], same['tiPresent'], same['ssv3Firmware']), ('ssv3', False, False, None))
    self.assertEqual(steering_board(cp(548), True, 'ssv3', {}, None, NOW)['configured'], 'ssv3')
    unknown = steering_board(None, None, None, None)
    self.assertEqual((unknown['configured'], unknown['active'], unknown['pendingRestart']), (None, None, False))
    self.assertTrue(empty()['steeringBoardWrite'])
    self.assertIsNone(empty()['steeringBoard'])

  def test_staged_blocks(self):
    from openpilot.starpilot.galaxy.hud import steering_board, openpilot_enabled
    cp = types.SimpleNamespace(brand='honda', passive=False, safetyConfigs=[types.SimpleNamespace(safetyModel='hondaNidec', safetyParam=548)])
    b = steering_board(cp, False, 'auto', {}, None, NOW, staged='ti')
    self.assertEqual((b['configured'], b['active'], b['staged'], b['pendingRestart']), ('ssv3', 'ssv3', 'ti', True))
    self.assertIsNone(steering_board(cp, False, 'auto', {}, None, NOW, staged='bogus')['staged'])
    self.assertFalse(steering_board(cp, False, 'auto', {}, None, NOW)['pendingRestart'])
    o = openpilot_enabled(cp, True, False)
    self.assertEqual(o, {'configured': True, 'active': True, 'staged': False, 'pendingRestart': True})   # staged False still pending
    self.assertEqual(openpilot_enabled(cp, True), {'configured': True, 'active': True, 'staged': None, 'pendingRestart': False})
    json.dumps(o)

  def test_persisted_presence(self):
    from openpilot.starpilot.galaxy.hud import steering_board
    cp = types.SimpleNamespace(brand='honda', passive=False, safetyConfigs=[types.SimpleNamespace(safetyModel='hondaNidec', safetyParam=548)])
    # SSV3-only drive: the TI is silent, but card heard it 3 days ago -> present, with its timestamp
    record = {'ti': int(NOW - 3 * DAY), 'ssv3': int(NOW - 60), 'ssv3Firmware': 3}
    b = steering_board(cp, False, 'auto', {'ssv3': True}, record, NOW)
    self.assertEqual((b['tiPresent'], b['ssv3Present'], b['tiLastSeen'], b['ssv3LastSeen'], b['ssv3Firmware']),
                     (True, True, int(NOW - 3 * DAY), int(NOW - 60), 3))
    old = steering_board(cp, False, 'auto', {}, {'ti': int(NOW - 40 * DAY), 'ssv3': None}, NOW)
    self.assertEqual((old['tiPresent'], old['ssv3Present'], old['tiLastSeen'], old['ssv3LastSeen']), (False, False, int(NOW - 40 * DAY), None))
    json.dumps(b)   # plain JSON types

  def test_openpilot_disabled_drive(self):
    from openpilot.starpilot.galaxy.hud import empty, openpilot_enabled, steering_board
    passive = types.SimpleNamespace(brand='honda', passive=True, safetyConfigs=[types.SimpleNamespace(safetyModel='noOutput', safetyParam=0)])
    self.assertEqual(openpilot_enabled(passive, False), {'configured': False, 'active': False, 'staged': None, 'pendingRestart': False})
    self.assertEqual(openpilot_enabled(passive, True), {'configured': True, 'active': False, 'staged': None, 'pendingRestart': True})
    self.assertEqual(openpilot_enabled(None, None), {'configured': None, 'active': None, 'staged': None, 'pendingRestart': False})
    self.assertIsNone(steering_board(passive, True, 'auto', {}, None, NOW)['active'])   # no board steers in datalogger mode
    self.assertTrue(empty()['openpilotEnabledWrite'])
    self.assertIsNone(empty()['openpilotEnabled'])


class DataloggerModeTest(unittest.TestCase):
  """openpilotEnabled false = OpenpilotEnabledToggle off. What must keep running (Mat: the comma just records)."""
  def test_processes_not_gated_on_the_toggle(self):
    from openpilot.system.manager.process_config import managed_processes
    class P:
      def get_bool(self, key, block=False):
        return {'OpenpilotEnabledToggle': False}.get(key, False)
      def put_bool(self, *a, **k):
        pass
      def get(self, key, *a, **k):
        return None
    cp = types.SimpleNamespace(notCar=False, passive=True)
    for name in ('galaxy', 'loggerd', 'card', 'selfdrived', 'pandad'):
      self.assertTrue(managed_processes[name].should_run(True, P(), cp), name)
    self.assertTrue(managed_processes['galaxy'].should_run(False, P(), cp))   # offroad too: the head unit can re-enable

  def test_card_goes_passive_with_no_output(self):
    import inspect
    from openpilot.selfdrive.car import card
    src = inspect.getsource(card)
    self.assertIn('controller_available = self.CI.CC is not None and openpilot_enabled_toggle', src)
    self.assertIn('safety_config.safetyModel = structs.CarParams.SafetyModel.noOutput', src)
    self.assertRegex(src, r'if not self\.CP\.passive and initialized:\n\s+self\.controls_update\(')


if __name__ == '__main__':
  unittest.main()
