from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import math
import time
import uuid

from openpilot.starpilot.navigation.owner import ConflictError, NavigationOwner, ValidationError, ROUTE_AVOIDANCES
from openpilot.starpilot.navigation.route_engine import MapboxRouteEngine

from openpilot.starpilot.gps.head_unit import read_head_unit_gps
from openpilot.starpilot.gps.phone import read_phone_gps
from openpilot.starpilot.gps.source import GPS_MAX_AGE_NS, GPS_SERVICES, bearing, observation, select_source

# Only the comma's own (or the car's) GPS may authorize route advice to modeld/plannerd. A phone or head-unit fix
# (phoneGps, e.g. the Accord head unit filling the comma's u-blox outages) still guides, but only for display.
CONTROL_SOURCES = ("comma", "car")
ARRIVED_NS = 5_000_000_000      # stopped at the destination this long shows "You have arrived"
END_ROUTE_NS = 15_000_000_000   # ...and this long ends navigation, like tapping End navigation
REFRESH_NS = 300_000_000_000    # traffic on the guided route is refreshed this often (Directions Refresh)


def located(sm, now_ns: int, phone_fix=None, head_unit_fix=None):
  """(source, position): source is comma|car|phone|headUnit, or (None, None) without a usable fix."""
  selected = select_source(sm, now_ns, phone_fix=phone_fix, head_unit_fix=head_unit_fix)
  if selected is None:
    return None, None
  source, (stamp, gps) = selected
  if source == "car" and observation(sm, "starpilotCarState", now_ns) is None:
    source = "headUnit"  # select_source names the head unit's fix "car" too; it never authorizes control
  speed = max(0., gps.speed) if math.isfinite(gps.speed) else None
  return source, (stamp, (gps.longitude, gps.latitude), speed, bearing(gps))


def location(sm, now_ns: int, phone_fix=None, head_unit_fix=None):
  return located(sm, now_ns, phone_fix, head_unit_fix)[1]


class RouteRuntime:
  def __init__(self, owner: NavigationOwner, engine=None, executor=None, road_limit=None, refresh_executor=None):
    self.owner = owner
    if engine is None:
      from openpilot.starpilot.navigation.mapbox_budget import MonthlyBudget
      from openpilot.starpilot.navigation.road_limit import MapboxMatcher, RoadLimit
      from openpilot.starpilot.navigation.owner import ROAD_SPEED_LIMIT
      engine = MapboxRouteEngine(owner.session, MonthlyBudget('directions', owner.root / 'mapbox-usage'))
      road_limit = RoadLimit(MapboxMatcher(owner.session, MonthlyBudget('mapMatching', owner.root / 'mapbox-usage')),
                             lambda settings: settings[ROAD_SPEED_LIMIT])
    self.road_limit = road_limit  # StarPilot add-on: road speed limit without a destination (road_limit.py)
    self.engine = engine
    self.executor = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix='route')
    # Traffic refreshes get their own thread so a slow one can never delay a reroute queued on `executor`.
    self.refresh_executor = refresh_executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix='refresh')
    self.key = None
    self.route = None
    self.routes = []
    self.future = None
    self.fetch_key = None
    self.preview_only = False
    self.retry_after = 0
    self.off_route_since = 0
    self.arrived_since = 0
    self.ended_revision = None
    self.refresh_route = None  # the route the refresh clock runs for
    self.refresh_after = 0
    self.refresh_future = None
    self.refresh_job_route = None  # the route the in-flight refresh was started for
    self.hud_route = None
    self.session = uuid.uuid4().hex

  def update(self, now_ns: int, position, drive_id: int, control_source: bool = True) -> dict:
    if position is not None:
      stamp, coordinates, _, bearing = position
      if 0 < stamp <= now_ns <= stamp + GPS_MAX_AGE_NS:
        self.owner.position_store.record({'longitude': coordinates[0], 'latitude': coordinates[1], 'bearing': bearing})
    if position is None:
      self.owner.position_store.flush()
    settings = self.owner.read_routing()
    selected = settings['destination']
    destination_key = None if selected is None else (selected['id'], selected['longitude'], selected['latitude'])
    exclusions = tuple(value for key, value in ROUTE_AVOIDANCES.items() if settings[key])
    key = settings['enabled'], hashlib.sha256(settings['token'].encode()).digest(), destination_key, drive_id, exclusions
    if key != self.key:
      self.key, self.route = key, None
      self.routes = []
      self.preview_only = False
      self.retry_after = self.off_route_since = self.arrived_since = 0
    # A saved origin can draw a preview, but a fresh fix must calculate its own route.
    if position is not None and self.preview_only:
      self.route, self.routes = None, []
      self.retry_after = 0
      self.fetch_key = None  # reject an in-flight request from the saved origin
      self.preview_only = False
    base_status = ('disabled' if not settings['enabled'] else 'needsKey' if not settings['token'] else
                   'noDestination' if settings['destination'] is None else 'waitingForLocation')
    result = {'sessionId': self.session, 'frameMonoTime': now_ns, 'startedMonoTime': drive_id,
                  'revision': settings['revision'], 'enabled': settings['enabled'], 'status': base_status,
                  'destinationName': (settings['destination'] or {}).get('name', ''), 'instruction': {}, 'nextManeuver': {},
                  'route': [], 'routeCongestion': [], 'locationMonoTime': 0, 'controlValid': False, 'speedLimit': 0.}
    if self.future is not None and self.future.done():
      try:
        route = self.future.result()
      except (ValidationError, OSError, ValueError):
        route = None
      if self.fetch_key == self.key:
        self.routes = getattr(route, 'alternatives', [route]) if route is not None else []
        self.route = route
        if self.routes:
          self.owner.record_routes(settings['revision'], self.routes)
        self.retry_after = now_ns + 30_000_000_000 if route is None else 0
      self.future = None
    if self.routes:
      if getattr(self, 'routes_revision', None) != settings['revision']:
        self.owner.record_routes(settings['revision'], self.routes)
        self.routes_revision = settings['revision']
      index = settings.get('routeChoice', 0)
      selected_route = self.routes[index] if type(index) is int and 0 <= index < len(self.routes) else self.routes[0]
      if selected_route is not self.route:
        self.off_route_since = self.arrived_since = 0
      self.route = selected_route
    if base_status == 'noDestination' and self.road_limit is not None:
      result.update(self.road_limit.update(now_ns, settings, position, drive_id))
    if base_status != 'waitingForLocation':
      return result
    if position is None:
      if self.route is not None:
        result['route'] = self.route.preview()
        result['routeCongestion'] = self.route.preview_congestion()
      else:
        saved = self.owner.position_store.read()
        if saved is not None:
          result['status'] = 'routeUnavailable' if self.retry_after > now_ns else 'routing'
          if self.future is None and now_ns >= self.retry_after:
            self.preview_only = True
            self.fetch_key = self.key
            self.future = self.executor.submit(self.engine.fetch, settings['token'],
                                               (saved['longitude'], saved['latitude']), settings['destination'], saved.get('bearing'), exclusions)
      return result
    stamp, coordinates, speed, bearing = position
    result['locationMonoTime'] = stamp
    if self.route is None:
      result['status'] = 'routeUnavailable' if self.retry_after > now_ns else 'routing'
      if self.future is None and now_ns >= self.retry_after:
        self.fetch_key = self.key
        self.future = self.executor.submit(self.engine.fetch, settings['token'], coordinates, settings['destination'], bearing, exclusions)
      return result
    progress = self.route.progress(coordinates, speed, bearing)
    fresh = now_ns <= stamp + GPS_MAX_AGE_NS
    self.off_route_since = (self.off_route_since or now_ns) if fresh and progress.off_route else 0
    self.arrived_since = (self.arrived_since or now_ns) if fresh and progress.arrived else 0
    if self.off_route_since and now_ns - self.off_route_since >= 2_000_000_000:
      self.route = None
      self.routes = []
      result['status'] = 'routing'
      return result
    arrived = self.arrived_since and now_ns - self.arrived_since >= ARRIVED_NS
    if self.arrived_since and now_ns - self.arrived_since >= END_ROUTE_NS:
      self._end_route(settings['revision'])
    if not arrived:
      self._refresh_traffic(now_ns, settings['token'], progress.segment, bool(progress.off_route or self.off_route_since or self.future is not None))
    if self.hud_route is not self.route:
      # Galaxy HUD v3: once per guided route, before the first status that guides along it.
      try:
        self.owner.record_hud_route(self.route.hud_route())
        self.hud_route = self.route
      except (OSError, ValueError, AttributeError):
        pass
    result.update(status='arrived' if arrived else 'guiding', instruction=progress.instruction,
                  nextManeuver=progress.next_maneuver, route=self.route.preview(),
                  routeCongestion=self.route.preview_congestion(),
                  controlValid=bool(control_source and speed is not None and fresh and drive_id > 0 and not progress.off_route and not progress.arrived and stamp >= drive_id),
                  speedLimit=progress.speed_limit_mps or 0.)
    return result

  def _refresh_traffic(self, now_ns: int, token: str, segment: int, rerouting: bool = False) -> None:
    """Every REFRESH_NS while guiding, new traffic colors for the rest of the route, on the refresh thread. Only
    the route's congestion changes, and a failed refresh keeps the old one. Nothing is requested while off the
    route or while a reroute is pending: that traffic is about to be replaced and the reroute has the budget."""
    self._apply_refresh()
    refresh = getattr(self.engine, 'refresh', None)
    if refresh is None or getattr(self.route, 'uuid', None) is None:
      return
    if rerouting:
      return
    if self.route is not self.refresh_route:
      self.refresh_route, self.refresh_after = self.route, now_ns + REFRESH_NS
    elif now_ns >= self.refresh_after and (self.refresh_future is None or self.refresh_future.done()):
      self.refresh_after = now_ns + REFRESH_NS
      self.refresh_job_route = self.route
      self.refresh_future = self.refresh_executor.submit(_quiet_refresh, refresh, token, self.route, segment)

  def _apply_refresh(self) -> None:
    """Take a finished refresh's colors, but only for the route it was started for; after a reroute or a switch
    to an alternative the result is dropped."""
    if self.refresh_future is None or not self.refresh_future.done():
      return
    congestion, route = self.refresh_future.result(), self.refresh_job_route
    self.refresh_future = self.refresh_job_route = None
    if congestion is not None and route is not None and route is self.route and len(congestion) == len(route.congestion):
      route.congestion = congestion

  def _end_route(self, revision: str) -> None:
    # Once per destination; a concurrent change (new destination, Galaxy edit) wins over arrival.
    if self.ended_revision == revision:
      return
    try:
      self.owner.clear(revision, True)
    except ConflictError:
      self.ended_revision = revision
    except (ValidationError, OSError):
      return
    else:
      self.ended_revision = revision


def _quiet_refresh(refresh, token: str, route, segment: int) -> list[int] | None:
  """The refreshed congestion, computed on a copy so the live route is only changed by the runtime, and only if
  it is still current. None when it failed: the old colors stay."""
  try:
    scratch = copy.copy(route)
    return list(scratch.congestion) if refresh(token, scratch, segment) else None
  except Exception:
    return None


def gps_dict(fix) -> dict | None:
  if fix is None:
    return None
  gps = dict(vars(fix[1]))
  gps["vNED"] = list(gps.get("vNED", ()))
  return gps


def publish_status(pm, value: dict, phone_fix=None, head_unit_fix=None) -> None:
  from openpilot.cereal import messaging
  message = messaging.new_message('starpilotNavigation', valid=True)
  from openpilot.starpilot.navigation.wire import navigation_envelope
  fixes = {name: gps for name, fix in (('phoneGps', phone_fix), ('headUnitGps', head_unit_fix)) if (gps := gps_dict(fix))}
  message.starpilotNavigation = {**navigation_envelope(value), **fixes}
  pm.send('starpilotNavigation', message)


def main():
  from openpilot.cereal import messaging
  from openpilot.common.realtime import Ratekeeper
  from openpilot.common.swaglog import cloudlog
  owner = NavigationOwner()
  runtime = RouteRuntime(owner)
  sm = messaging.SubMaster(['deviceState', *(service for service in GPS_SERVICES if service != 'starpilotNavigation')])
  pm = messaging.PubMaster(['starpilotNavigation'])
  # Forward new phone and head-unit measurements promptly; held fixes still need only a 1 Hz heartbeat.
  rate = Ratekeeper(5.)
  next_update_ns = 0
  last_stamps = (0, 0)
  try:
    while True:
      sm.update(0)
      now = time.monotonic_ns()
      device = sm['deviceState']
      device_stamp = sm.logMonoTime['deviceState']
      drive_id = (device.startedMonoTime if sm.valid['deviceState'] and device.started and
                  0 < device.startedMonoTime <= device_stamp <= now <= device_stamp + 2_000_000_000 else 0)
      try:
        phone_fix, head_unit_fix = read_phone_gps(now), read_head_unit_gps(now)
        stamps = tuple(fix[0] if fix is not None else 0 for fix in (phone_fix, head_unit_fix))
        if now >= next_update_ns or stamps != last_stamps:
          next_update_ns = now + 1_000_000_000
          last_stamps = stamps
          source, position = located(sm, now, phone_fix, head_unit_fix=head_unit_fix)
          value = runtime.update(now, position, drive_id, source in CONTROL_SOURCES)
          publish_status(pm, value, phone_fix, head_unit_fix=head_unit_fix)
      except (ValidationError, OSError, ValueError):
        cloudlog.warning('navigation settings or route unavailable')
      rate.keep_time()
  finally:
    owner.position_store.flush(force=True)


if __name__ == '__main__':
  main()
