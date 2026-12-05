"""Route advice admitted through existing lateral and longitudinal owners."""

import math

from openpilot.cereal import log
from openpilot.common.constants import CV

from openpilot.starpilot.navigation.wire import navigation_state
from openpilot.starpilot.navigation.slowdown import DEFAULT_SLOWDOWN_PERCENT, valid_slowdown_percent
from openpilot.starpilot.lateral.signal_turn import SignalTurnEvidence

SERVICE = 'starpilotNavigation'
MAX_AGE_NS = 2_500_000_000
NAVIGATION_BRAKE_MAGNITUDE = 1.0
TARGET_MPH = {'uturn': 5., 'sharpLeft': 10., 'sharpRight': 10., 'left': 14., 'right': 14.}


def current_instruction(sm, now_ns: int):
  try:
    nav, device = navigation_state(sm[SERVICE]), sm['deviceState']
    stamp = sm.logMonoTime[SERVICE]
    device_stamp = sm.logMonoTime['deviceState']
    if (not sm.valid[SERVICE] or not sm.alive[SERVICE] or not nav.enabled or not nav.controlValid or
        nav.status != 'guiding' or not nav.sessionId or not nav.revision or
        not 0 < nav.frameMonoTime <= stamp <= now_ns <= nav.frameMonoTime + MAX_AGE_NS or
        not sm.valid['deviceState'] or not sm.alive['deviceState'] or not device.started or
        not 0 < device.startedMonoTime == nav.startedMonoTime <= device_stamp <= now_ns <= device_stamp + 2_000_000_000 or
        not nav.startedMonoTime <= nav.locationMonoTime <= now_ns <= nav.locationMonoTime + MAX_AGE_NS):
      return None
    for service in ('carState', 'carControl'):
      source = sm.logMonoTime[service]
      if not sm.valid[service] or not sm.alive[service] or not nav.startedMonoTime <= source <= now_ns <= source + 100_000_000:
        return None
    cs = sm['carState']
    if not cs.canValid or cs.canTimeout or str(cs.gearShifter) != 'drive':
      return None
    return nav
  except (KeyError, AttributeError, TypeError):
    return None


def within_turn_window(speed, distance):
  return math.isfinite(speed) and speed >= 0 and math.isfinite(distance) and 0 <= distance <= min(90., max(35., speed * 6.))


def turn_desire(sm, now_ns: int, current_desire, *, supported: bool):
  if not supported or current_desire != log.Desire.none:
    return current_desire
  nav = current_instruction(sm, now_ns)
  if nav is None:
    return current_desire
  cs, cc, instruction = sm['carState'], sm['carControl'], nav.instruction
  if (not cc.latActive or cs.standstill or cs.vEgo >= 14 or not within_turn_window(cs.vEgo, instruction.distanceMeters) or
      instruction.maneuverType != 'turn'):
    return current_desire
  if instruction.maneuverModifier in ('left', 'sharpLeft') and cs.leftBlinker and not cs.rightBlinker and not cs.leftBlindspot:
    return log.Desire.turnLeft
  if instruction.maneuverModifier in ('right', 'sharpRight') and cs.rightBlinker and not cs.leftBlinker and not cs.rightBlindspot:
    return log.Desire.turnRight
  return current_desire


def turn_speed(maneuver, min_steer_speed: float, slowdown_percent: int = DEFAULT_SLOWDOWN_PERCENT, *, traveled: float = 0.) -> float | None:
  kind, modifier = maneuver.maneuverType, maneuver.maneuverModifier
  target = TARGET_MPH.get(modifier) if kind == 'turn' else None
  if modifier == 'uturn' or 'uturn' in kind or 'u-turn' in kind:
    target = 5.
  elif 'roundabout' in kind or 'rotary' in kind:
    target = 12.
  if target is None or not math.isfinite(maneuver.distanceMeters) or maneuver.distanceMeters < 0:
    return None
  target = max(target * CV.MPH_TO_MS, min_steer_speed)
  ordinary = kind == 'turn' and modifier in ('left', 'right')
  approach_decel, settling_distance = (.75, 20.) if ordinary else (.45, 8.)
  if valid_slowdown_percent(slowdown_percent) and slowdown_percent != DEFAULT_SLOWDOWN_PERCENT:
    # Distance scale is .25 at 0%, 1 at 50%, and 2 at 100%. Keep the
    # existing braking envelope and preserve the turn-speed settling buffer.
    scale = 1.0 + (slowdown_percent - DEFAULT_SLOWDOWN_PERCENT) * (.015 if slowdown_percent < DEFAULT_SLOWDOWN_PERCENT else .02)
    approach_decel = min(approach_decel / scale, NAVIGATION_BRAKE_MAGNITUDE)
  return math.sqrt(target * target + 2 * approach_decel * max(0., maneuver.distanceMeters - traveled - settling_distance))


def cruise_ceiling(sm, CP, now_ns: int, cruise_mps: float, *, slowdown_percent: int = DEFAULT_SLOWDOWN_PERCENT) -> float | None:
  nav = current_instruction(sm, now_ns)
  if nav is None:
    return None
  cs, cc = sm['carState'], sm['carControl']
  if (not CP.openpilotLongitudinalControl or CP.passive or CP.dashcamOnly or not cc.longActive or
      cs.gasPressed or cs.brakePressed or not math.isfinite(cruise_mps) or cruise_mps <= 0):
    return None
  minimum = float(CP.minSteerSpeed)
  if not math.isfinite(minimum) or not math.isfinite(cs.vEgo) or cs.vEgo < 0:
    return None
  # Route distance is measured at the last location fix.
  traveled = cs.vEgo * ((now_ns - nav.locationMonoTime) / 1e9)
  for instruction in (nav.instruction, nav.nextManeuver):
    target = turn_speed(instruction, max(minimum, 0.), slowdown_percent, traveled=traveled)
    if target is not None and target + .25 < cruise_mps and turn_signalled(cs, instruction):
      return target
  return None


def turn_signalled(cs, maneuver) -> bool:
  """Accord (F27): slow for a route turn only while the driver signals it. A route
  the driver is not following must never pull cruise down on a straight road."""
  left, right = bool(cs.leftBlinker), bool(cs.rightBlinker)
  kind, modifier = maneuver.maneuverType, maneuver.maneuverModifier
  if 'roundabout' in kind or 'rotary' in kind:
    return left != right  # the modifier is the exit side, not the signal side
  if modifier in ('left', 'sharpLeft'):
    return left and not right
  if modifier in ('right', 'sharpRight'):
    return right and not left
  return left != right  # U-turn: either single blinker, never hazards


def matching_turn_signal(sm, now_ns: int, *, supported: bool) -> bool:
  nav = current_instruction(sm, now_ns) if supported else None
  if nav is None:
    return False
  cs, instruction = sm['carState'], nav.instruction
  matching = ((instruction.maneuverModifier in ('left', 'sharpLeft') and cs.leftBlinker and not cs.rightBlinker) or
              (instruction.maneuverModifier in ('right', 'sharpRight') and cs.rightBlinker and not cs.leftBlinker))
  return bool(instruction.maneuverType == 'turn' and matching and within_turn_window(cs.vEgo, instruction.distanceMeters))


class TurnIntent:
  def __init__(self, params=None, cp=None):
    from openpilot.starpilot.lateral.auto_lane_change import steering_capable
    from openpilot.starpilot.lateral.turn_initiation_preferences import TurnInitiationPreference
    self.guidance = TurnInitiationPreference(params) if params is not None else None
    self.steering_capable = steering_capable(cp)
    self.signal_model = SignalTurnEvidence()
    self.automatic_turn_enabled = False
    self.signal_stop_hold = False
    self.signal_stop_completed = False
    self.key = None
    self.stop_hold = False
    self.forced_active = False

  def select(self, sm, now_ns: int, current_desire, *, supported: bool, model_stop: bool, waiting_for_lane: bool = False,
             forced_turn_speed_mps: float | None = None):
    """Upstream's automatic turn initiation (a route's turn, then the turn signal) when it is on. A route's turn wins;
    Force turn desires (Night Star, vfn's TurnDesires rule) wins over the turn signal path while it is active."""
    route, guided = self._automatic(sm, now_ns, current_desire, supported=supported, model_stop=model_stop,
                                    waiting_for_lane=waiting_for_lane)
    if route is not None:
      self.forced_active = False
      return route
    forced = self._forced(sm, now_ns, current_desire, supported=supported, speed_mps=forced_turn_speed_mps)
    return forced if self.forced_active else guided

  def _automatic(self, sm, now_ns: int, current_desire, *, supported: bool, model_stop: bool, waiting_for_lane: bool):
    """(route turn or None, desire): upstream's select, with the route's turn reported separately."""
    try:
      cs = sm['carState']
      signaling = bool(cs.leftBlinker or cs.rightBlinker)
      preferred = self.guidance.sample(now_ns, signaling=signaling,
                                       maneuver_active=current_desire != log.Desire.none) if self.guidance is not None else False
    except (AttributeError, KeyError, TypeError):
      preferred = False
    self.automatic_turn_enabled = bool(preferred and supported and self.steering_capable)
    if not self.automatic_turn_enabled:
      self.key = None
      self.stop_hold = self.signal_stop_hold = self.signal_stop_completed = False
      return None, current_desire
    nav = current_instruction(sm, now_ns)
    key = (nav.sessionId, nav.startedMonoTime) if nav is not None else None
    if key != self.key:
      self.key, self.stop_hold = key, False
    if nav is None:
      return None, self.signal_desire(sm, now_ns, current_desire, supported=supported, model_stop=model_stop)
    cs = sm['carState']
    try:
      stamp, plan = sm.logMonoTime['longitudinalPlan'], sm['longitudinalPlan']
      plan_valid = (sm.valid['longitudinalPlan'] and sm.alive['longitudinalPlan'] and
                    nav.startedMonoTime <= stamp <= now_ns <= stamp + 150_000_000 and
                    nav.startedMonoTime <= plan.modelMonoTime <= stamp)
    except (KeyError, AttributeError, TypeError):
      plan_valid = False
    if cs.standstill or cs.leftBlinker == cs.rightBlinker:
      self.stop_hold = False
    elif model_stop or (plan_valid and plan.shouldStop):
      self.stop_hold = True
    if self.stop_hold or not plan_valid:
      return None, current_desire
    if waiting_for_lane and matching_turn_signal(sm, now_ns, supported=supported):
      return None, current_desire
    selected = turn_desire(sm, now_ns, current_desire, supported=supported)
    if selected != log.Desire.none:
      return selected, selected
    return None, self.signal_desire(sm, now_ns, current_desire, supported=supported, model_stop=model_stop)

  def _forced(self, sm, now_ns: int, current_desire, *, supported: bool, speed_mps: float | None):
    """Force turn desires, as vfn's TurnDesires: any lone blinker below the turn desire speed while lateral is active and
    the car is moving asks the model to turn, over a lane change too. It drops at a standstill and comes back as the car
    moves off, so a stop re-pulses it. (A hold through the approach to a stop, tried first, latched whenever the car
    crept through a turn without a full stop and withheld the desire for 30-60% of those turns: routes
    aa72d9572459015c/00000018 and 00000019.)"""
    cs = sm['carState']
    left = bool(cs.leftBlinker and not cs.rightBlinker)
    self.forced_active = bool(
      speed_mps is not None and supported and cs.leftBlinker != cs.rightBlinker and sm['carControl'].latActive and
      not cs.standstill and math.isfinite(cs.vEgo) and cs.vEgo < speed_mps)
    if not self.forced_active:
      return current_desire
    return log.Desire.turnLeft if left else log.Desire.turnRight

  def signal_desire(self, sm, now_ns, current_desire, *, supported, model_stop):
    if self.guidance is None:
      return current_desire
    try:
      cs, cc, device, plan = (sm[name] for name in ('carState', 'carControl', 'deviceState', 'longitudinalPlan'))
      signaling = bool(cs.leftBlinker or cs.rightBlinker)
      if (not supported or not self.steering_capable or not self.automatic_turn_enabled or
          current_desire != log.Desire.none or not cc.latActive or
          not cs.canValid or cs.canTimeout or str(cs.gearShifter) != 'drive' or
          not math.isfinite(cs.vEgo) or (cs.vEgo >= 20 * CV.MPH_TO_MS and
            (cs.steeringPressed or not self.signal_model.current(sm, now_ns))) or
          not device.started):
        return current_desire
      for service, age in (('carState', 100_000_000), ('carControl', 100_000_000),
                           ('longitudinalPlan', 150_000_000), ('deviceState', 2_000_000_000)):
        stamp = sm.logMonoTime[service]
        if (not sm.valid[service] or not sm.alive[service] or
            not 0 < device.startedMonoTime <= stamp <= now_ns <= stamp + age):
          return current_desire
      if not device.startedMonoTime <= plan.modelMonoTime <= sm.logMonoTime['longitudinalPlan']:
        return current_desire
      if not signaling:
        self.signal_stop_hold = self.signal_stop_completed = False
      elif cs.standstill:
        self.signal_stop_hold = False
        self.signal_stop_completed = True
      elif model_stop or plan.shouldStop:
        self.signal_stop_hold = True
      elif self.signal_stop_completed:
        # A completed stop may release after its final planner sample clears.
        self.signal_stop_hold = self.signal_stop_completed = False
      if self.signal_stop_hold or cs.standstill or cs.vEgo <= 0.1 or cs.leftBlinker == cs.rightBlinker:
        return current_desire
      if cs.leftBlinker and not cs.leftBlindspot:
        return log.Desire.turnLeft
      if cs.rightBlinker and not cs.rightBlindspot:
        return log.Desire.turnRight
    except (KeyError, AttributeError, TypeError, ValueError):
      pass
    return current_desire
