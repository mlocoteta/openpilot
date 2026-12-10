#!/usr/bin/env python3
import math
import numpy as np

import openpilot.cereal.messaging as messaging
from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.common.constants import CV
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.starpilot.longitudinal.upstream.mpc import LongitudinalMpc, LongitudinalPlanSource
from openpilot.starpilot.longitudinal.upstream.mpc import T_IDXS as T_IDXS_MPC
from openpilot.selfdrive.controls.lib.drive_helpers import CONTROL_N, get_accel_from_plan, should_stop
from openpilot.selfdrive.car.cruise import V_CRUISE_MAX, V_CRUISE_UNSET
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost
from openpilot.selfdrive.controls.lib.curve_speed import CurveSpeed
from openpilot.starpilot.longitudinal.set_speed_assist.controller import SetSpeedAssistController
from openpilot.starpilot.longitudinal.set_speed_assist.hook import e2e_candidate as set_speed_assist_candidate
from openpilot.starpilot.longitudinal.cruise_ceiling import select_cruise_ceiling

A_CRUISE_MAX_VALS = [1.6, 1.2, 0.8, 0.6]
A_CRUISE_MAX_BP = [0., 10.0, 25., 40.]
J_CRUISE_VALS = [1.6, 1.2, 0.8, 0.6]
A_CRUISE_MIN = -1.2
CONTROL_N_T_IDX = ModelConstants.T_IDXS[:CONTROL_N]
ALLOW_THROTTLE_THRESHOLD = 0.4
MIN_ALLOW_THROTTLE_SPEED = 2.5

# Lookup table for turns
_A_TOTAL_MAX_V = [1.7, 3.2]
_A_TOTAL_MAX_BP = [20., 40.]

def get_max_accel(v_ego):
  return np.interp(v_ego, A_CRUISE_MAX_BP, A_CRUISE_MAX_VALS)

def get_coast_accel(pitch):
  return np.sin(pitch) * -5.65 - 0.3  # fitted from data using xx/projects/allow_throttle/compute_coast_accel.py

def get_cruise_accel(e2e, v_cruise, v_ego, a_cruise_prev, angle_steers, CP, dt, accel_coast, allow_throttle, *,
                     predicted_speed: float | None = None,
                     jerk_limit=True):  # BOSCH-A: jerk_limit=False only for the engage init (hook 3/3)
  max_accel = ACCEL_MAX if e2e else get_max_accel(v_ego)

  if not e2e:
    a_total_max = np.interp(v_ego, _A_TOTAL_MAX_BP, _A_TOTAL_MAX_V)
    a_y = v_ego ** 2 * angle_steers * CV.DEG_TO_RAD / (CP.steerRatio * CP.wheelbase)
    a_x_allowed = math.sqrt(max(a_total_max ** 2 - a_y ** 2, 0.))
    max_accel = min(max_accel, a_x_allowed)
    if not allow_throttle:
      clipped_accel_coast = max(accel_coast, ACCEL_MIN)
      coast_limit = np.interp(v_ego, [MIN_ALLOW_THROTTLE_SPEED, MIN_ALLOW_THROTTLE_SPEED*2], [max_accel, clipped_accel_coast])
      max_accel = min(max_accel, coast_limit)

  target_accel = np.clip(v_cruise - (v_ego if predicted_speed is None else predicted_speed), A_CRUISE_MIN, max_accel)
  if not jerk_limit:
    return float(target_accel)
  j_cruise = np.interp(v_ego, A_CRUISE_MAX_BP, J_CRUISE_VALS)
  target_accel = float(np.clip(target_accel, a_cruise_prev - j_cruise * dt, a_cruise_prev + j_cruise * dt))

  return target_accel


class LongitudinalPlanner:
  def __init__(self, CP, init_v=0.0, init_a=0.0, dt=DT_MDL, *, developer_tuning=None, bosch_a=None):
    self.CP = CP
    tuning = developer_tuning or {}
    self.action_delay_override = tuning.get("delay")
    self.stop_speed = tuning.get("stop_speed", .3)
    self.accel_ceiling = min(ACCEL_MAX, tuning.get("max_accel", ACCEL_MAX))
    self.mpc = LongitudinalMpc(dt=dt)
    # ---- BOSCH-A HOOK 1/3 (owner toggles; not in upstream 521db4c8) ----
    # Same two features, same car gates and same order relative to the MPC and the final clip as StarPilot's
    # selfdrive/controls/lib/longitudinal_planner.py. There are no toggles (owner 2026-11-13): on a verified Bosch-A Honda
    # with openpilot longitudinal HumanFollowing, HumanAcceleration and Stock Brake Feel (with the brake onset ramp inside
    # it) are always on (Stock Brake Feel only with the radar on; HumanFollowing/HumanAcceleration,
    # the release smoothing and the Accel Boost lead gate also vision-only); any other car gets upstream's planner. `bosch_a` is ignored (kept for
    # replay harnesses).
    self.bosch_a_model_leads = None  # HumanFollowing + HumanAcceleration
    self.bosch_a_long = None         # Stock Brake Feel
    import time
    from openpilot.starpilot.longitudinal import human_acceleration, human_following
    if human_following.enabled_for(CP):
      from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import ModelLeadHistory, qualified_model_leads
      self.bosch_a_model_leads = ModelLeadHistory()
      self.bosch_a_human = (human_following, human_acceleration, qualified_model_leads, time.monotonic_ns)
    from openpilot.starpilot.longitudinal.honda_bosch_a_long import HondaBoschALongEnhancement
    enhancement = HondaBoschALongEnhancement(CP, dt)
    self.bosch_a_long = enhancement if enhancement.stock_feel else None
    # Bosch-A brake release smoothing + short plan read-ahead (always on for Bosch-A Hondas; bosch_a_release.py).
    from openpilot.starpilot.longitudinal.bosch_a_release import BoschARelease
    self.bosch_a_release = BoschARelease(CP, dt)
    # Bosch-A stop hold + no gas inside the stop gap (always on for Bosch-A Hondas with the radar; bosch_a_stop_gap.py).
    from openpilot.starpilot.longitudinal.bosch_a_stop_gap import BoschAStopGap
    self.bosch_a_stop_gap = BoschAStopGap(CP, dt)
    from openpilot.starpilot.longitudinal.bosch_a_toggles import vehicle_supported
    # lead gate on Bosch-A Hondas, radar on or vision-only (owner 2026-11-13); same as the StarPilot planner (commaai/openpilot#39015)
    self.accel_boost = AccelBoost(lead_gate=vehicle_supported(CP))
    self.set_speed_assist = SetSpeedAssistController(dt=dt)
    self.set_speed_assist_active = False  # SetSpeedAssist owns the e2e candidate this frame; Accel Boost is off
    # ---- end BOSCH-A HOOK ----
    self.fcw = False
    self.dt = dt
    self.curve_speed = CurveSpeed(dt)
    self.allow_throttle = True

    self.v_desired_filter = FirstOrderFilter(init_v, 2.0, self.dt)
    self.a_cruise = init_a
    self.output_a_target = init_a
    self.output_should_stop = False

    self.v_desired_trajectory = np.zeros(CONTROL_N)
    self.a_desired_trajectory = np.zeros(CONTROL_N)
    self.j_desired_trajectory = np.zeros(CONTROL_N)

  def update(self, sm, *, cruise_ceiling=None):
    if len(sm['carControl'].orientationNED) == 3:
      accel_coast = get_coast_accel(sm['carControl'].orientationNED[1])
    else:
      accel_coast = ACCEL_MAX

    v_ego = sm['carState'].vEgo
    v_cruise_kph = min(sm['carState'].vCruise, V_CRUISE_MAX)
    v_cruise = v_cruise_kph * CV.KPH_TO_MS
    long_control_off = sm['controlsState'].longControlState == LongCtrlState.off
    ceiling = select_cruise_ceiling(
      cruise_ceiling, driver_v_cruise_kph=sm['carState'].vCruise, driver_cruise_mps=v_cruise,
      system_long_available=self.CP.openpilotLongitudinalControl, long_control_active=not long_control_off,
      selfdrive_enabled=sm['selfdriveState'].enabled, force_decel=sm['controlsState'].forceDecel,
    )
    if ceiling.effective_mps is not None:
      v_cruise = ceiling.effective_mps
    if sm['controlsState'].forceDecel:
      v_cruise = 0.0

    # Reset current state when not engaged, or user is controlling the speed
    reset_state = long_control_off if self.CP.openpilotLongitudinalControl else not sm['selfdriveState'].enabled
    # PCM cruise speed may be updated a few cycles later, check if initialized
    v_cruise_initialized = sm['carState'].vCruise != V_CRUISE_UNSET
    reset_state = reset_state or not v_cruise_initialized

    throttle_probs = sm['modelV2'].meta.disengagePredictions.gasPressProbs
    throttle_prob = throttle_probs[1] if len(throttle_probs) > 1 else 1.0
    self.allow_throttle = throttle_prob > ALLOW_THROTTLE_THRESHOLD or v_ego <= MIN_ALLOW_THROTTLE_SPEED

    steer_angle_without_offset = sm['carState'].steeringAngleDeg - sm['vehicleParameters'].angleOffsetDeg

    if reset_state:
      self.v_desired_filter.x = v_ego
      self.output_a_target = np.clip(sm['carState'].aEgo, ACCEL_MIN, ACCEL_MAX)
      self.a_cruise = self.output_a_target
      self.curve_speed.reset()

    # Prevent divergence, smooth in current v_ego
    self.v_desired_filter.x = max(0.0, self.v_desired_filter.update(v_ego))

    # No change cost when user is controlling the speed, or when standstill
    prev_accel_constraint = not (reset_state or sm['carState'].standstill)

    self.mpc.set_weights(prev_accel_constraint, personality=sm['selfdriveState'].personality)
    self.mpc.set_cur_state(self.v_desired_filter.x, self.output_a_target)
    # ---- BOSCH-A HOOK 2/3: HumanFollowing lead paths and the HumanAcceleration MPC cap (StarPilot planner: the
    # mpc.update call). Empty (stock call) unless the car passes human_following.enabled_for. ----
    bosch_a_mpc = {}
    if self.bosch_a_model_leads is not None:
      human_following, human_acceleration, qualified_model_leads, clock_ns = self.bosch_a_human
      human_accel_base = ACCEL_MAX if sm['selfdriveState'].experimentalMode else get_max_accel(v_ego)
      model = qualified_model_leads(sm, clock_ns(), self.bosch_a_model_leads)
      bosch_a_mpc = {'lead_paths': human_following.upstream_lead_paths(model, sm['radarState'], self.mpc.x0[1])}
      if human_acceleration.applies(sm['selfdriveState'].personality):
        bosch_a_mpc['acceleration_max'] = human_acceleration.cap(human_accel_base, v_cruise, v_ego)
    # ---- end BOSCH-A HOOK ----
    self.mpc.update(sm['radarState'], personality=sm['selfdriveState'].personality, **bosch_a_mpc)

    self.v_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.v_solution)
    self.a_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.a_solution)
    self.j_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC[:-1], self.mpc.j_solution)

    # TODO counter is only needed because radar is glitchy, remove once radar is gone
    self.fcw = self.mpc.crash_cnt > 2 and not sm['carState'].standstill
    if self.fcw:
      cloudlog.info("FCW triggered")

    # Save starting point for next iteration
    a_prev = self.output_a_target

    action_delay = self.CP.longitudinalActuatorDelay if self.action_delay_override is None else self.action_delay_override
    action_t = self.bosch_a_release.action_t(action_delay)
    output_a_target_mpc = get_accel_from_plan(self.v_desired_trajectory, self.a_desired_trajectory, CONTROL_N_T_IDX,
                                              action_t=action_t)
    output_should_stop_mpc = should_stop(v_ego, output_a_target_mpc, self.stop_speed)
    curve_offset = self.curve_speed.update(sm['modelV2'], sm['vehicleParameters'].roll)
    output_a_target_e2e = sm['modelV2'].action.desiredAcceleration + curve_offset
    output_should_stop_e2e = sm['modelV2'].action.shouldStop

    a_cruise_prev = self.a_cruise  # Set Speed Assist's floor takes last frame's cruise candidate
    self.a_cruise = get_cruise_accel(sm['selfdriveState'].experimentalMode, v_cruise, v_ego,
                                     self.a_cruise, steer_angle_without_offset, self.CP, self.dt,
                                     accel_coast, self.allow_throttle,
                                     predicted_speed=(self.v_desired_filter.x if ceiling.effective_mps is None and
                                                      not sm['controlsState'].forceDecel else None))
    cruise_should_stop = should_stop(v_ego, self.a_cruise, self.stop_speed)

    # Accel Boost: in Experimental Mode, a gas press while the model is the slowest source adds up to +0.2 m/s^2
    # to the e2e target for the rest of the engagement (scaled off below 10 mph).
    # With the SetSpeedAssist param on (default off) Set Speed Assist replaces Accel Boost, which then does not run. Off, and
    # with no lift left to ease out, this is exactly the Accel Boost call. is_e2e: the e2e candidate is taken below only in
    # experimentalMode; a_mpc: the MPC candidate above at the planner's action time; v_target: v_cruise after the ceiling.
    output_a_target_e2e, self.set_speed_assist_active = set_speed_assist_candidate(
      self.set_speed_assist, self.accel_boost, sm, a_model=output_a_target_e2e, a_mpc=output_a_target_mpc,
      a_cruise_prev=a_cruise_prev, a_cruise=self.a_cruise, v_target=v_cruise,
      is_e2e=bool(sm['selfdriveState'].experimentalMode), reset_state=bool(reset_state))

    # Stock Brake Feel depth cap on the lead MPC candidate only (no need floor here; the build rate is in step()); d2 t1297.6 red-light let-off, 2026-11-15
    lead_a = output_a_target_mpc
    if self.bosch_a_long is not None:
      lead_a = self.bosch_a_long.lead(
        lead_one=sm['radarState'].leadOne, lead_two=sm['radarState'].leadTwo, target=float(output_a_target_mpc),
        v_ego=v_ego, stopping=bool(output_should_stop_mpc), standstill=bool(sm['carState'].standstill),
        reset_state=bool(reset_state), fcw=bool(self.fcw), floor=False)
    candidates = [(lead_a, self.mpc.source, output_should_stop_mpc),
                  (self.a_cruise, LongitudinalPlanSource.cruise, cruise_should_stop)]
    if sm['selfdriveState'].experimentalMode:
      candidates.append((output_a_target_e2e, LongitudinalPlanSource.e2e, output_should_stop_e2e))

    output_a_target, self.mpc.source, _ = min(candidates, key=lambda c: c[0])
    self.output_should_stop = any(should_stop for _, _, should_stop in candidates)
    # ---- BOSCH-A HOOK 3/3: last shapers before the final clip, in StarPilot's order (HumanAcceleration cap, then
    # the Stock Brake Feel step). Inert on any car that is not a verified Bosch-A Honda. ----
    if 'acceleration_max' in bosch_a_mpc:  # unset when HumanAcceleration skips this personality
      output_a_target = min(output_a_target, bosch_a_mpc['acceleration_max'])  # >= 0: braking passes through
    if self.bosch_a_long is not None and self.bosch_a_long.stock_feel and reset_state:
      # Engage init (Stock Brake Feel only): while long is off, a_cruise starts the first engaged frame at
      # min(aEgo, cruise target) instead of aEgo (jerk-limited around aEgo), so it does not ramp down from a positive
      # aEgo at j_cruise while already at/above the set speed. When target >= aEgo this is the stock value. Bounded:
      # lowers only, never below the cruise floor (A_CRUISE_MIN); output_a_target and the MPC state are unchanged;
      # after engage get_cruise_accel jerk-limits from here and step() still limits brake onset.
      self.a_cruise = min(self.a_cruise, get_cruise_accel(sm['selfdriveState'].experimentalMode, v_cruise, v_ego,
                                                          self.a_cruise, steer_angle_without_offset, self.CP,
                                                          self.dt, accel_coast, self.allow_throttle, jerk_limit=False))
    if self.bosch_a_long is not None:
      output_a_target = self.bosch_a_long.step(
        lead_one=sm['radarState'].leadOne, lead_two=sm['radarState'].leadTwo, prev=float(a_prev),
        target=float(output_a_target), v_ego=v_ego, stopping=bool(self.output_should_stop),
        standstill=bool(sm['carState'].standstill), reset_state=bool(reset_state), fcw=bool(self.fcw))
    output_a_target = self.bosch_a_release.smooth(float(a_prev), float(output_a_target),
                                                 reset=bool(reset_state or sm['carState'].standstill))
    output_a_target, self.output_should_stop = self.bosch_a_stop_gap.step(
      lead_one=sm['radarState'].leadOne, lead_two=sm['radarState'].leadTwo, target=float(output_a_target),
      should_stop=bool(self.output_should_stop), v_ego=v_ego, standstill=bool(sm['carState'].standstill),
      reset_state=bool(reset_state))
    # ---- end BOSCH-A HOOK ----
    self.output_a_target = np.clip(output_a_target, ACCEL_MIN, self.accel_ceiling)

    self.v_desired_filter.x = self.v_desired_filter.x + self.dt * (self.output_a_target + a_prev) / 2.0

  def publish(self, sm, pm):
    plan_send = messaging.new_message('longitudinalPlan')

    plan_send.valid = sm.all_checks()

    longitudinalPlan = plan_send.longitudinalPlan
    longitudinalPlan.modelMonoTime = sm.logMonoTime['modelV2']
    longitudinalPlan.processingDelay = (plan_send.logMonoTime / 1e9) - sm.logMonoTime['modelV2']
    longitudinalPlan.solverExecutionTime = self.mpc.solve_time

    longitudinalPlan.speeds = self.v_desired_trajectory.tolist()
    longitudinalPlan.accels = self.a_desired_trajectory.tolist()
    longitudinalPlan.jerks = self.j_desired_trajectory.tolist()

    longitudinalPlan.hasLead = sm['radarState'].leadOne.present
    longitudinalPlan.longitudinalPlanSource = self.mpc.source
    longitudinalPlan.fcw = self.fcw

    longitudinalPlan.aTarget = float(self.output_a_target)
    longitudinalPlan.shouldStop = bool(self.output_should_stop)
    longitudinalPlan.allowBrake = True
    longitudinalPlan.allowThrottle = bool(self.allow_throttle)
    longitudinalPlan.accelBoost = 0.0 if self.set_speed_assist_active else float(self.accel_boost.total_boost)

    pm.send('longitudinalPlan', plan_send)
