from types import SimpleNamespace

import numpy as np

from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib import long_mpc as m
from openpilot.common.realtime import DT_MDL


class Mpc(SimpleNamespace):
  radar_lead_accel = m.LongitudinalMpc.radar_lead_accel


def step(mpc, a, tid=7):
  return mpc.radar_lead_accel(SimpleNamespace(aLeadK=a, radarTrackId=tid))


def run(mpc, a, n):
  return [step(mpc, a) for _ in range(n)]


def test_young_decel_is_floored_then_stock():
  mpc = Mpc(_radar_floored=False)
  out = run(mpc, -3.0, 20)
  n_young = int(round(m.RADAR_LEAD_FLOOR_S / DT_MDL))
  assert out[:n_young] == [m.RADAR_LEAD_FLOOR] * n_young      # young: floored
  assert out[n_young:] == [-3.0] * (20 - n_young)             # expired: stock
  assert mpc._radar_floored


def test_mild_decel_untouched():
  mpc = Mpc(_radar_floored=False)
  assert run(mpc, -0.8, 5) == [-0.8] * 5 and not mpc._radar_floored


def test_one_frame_flicker_does_not_rearm():
  mpc = Mpc(_radar_floored=False)
  run(mpc, -3.0, 20)                 # floor expired
  assert step(mpc, -0.3) == -0.3     # one calm frame (aLeadK flicker)
  assert step(mpc, -3.0) == -3.0     # still expired: no new floor


def test_calm_long_enough_rearms():
  mpc = Mpc(_radar_floored=False)
  run(mpc, -3.0, 20)
  run(mpc, 0.0, int(np.ceil(m.RADAR_LEAD_CALM_S / DT_MDL)))
  assert step(mpc, -3.0) == m.RADAR_LEAD_FLOOR   # a new decel is young again


def test_tracks_are_independent():
  mpc = Mpc(_radar_floored=False)
  run(mpc, -3.0, 20)
  assert step(mpc, -3.0, tid=8) == m.RADAR_LEAD_FLOOR


def _radarstate(a_lead):
  lead = SimpleNamespace(present=True, radar=True, radarTrackId=3, dRel=18.0, vLead=14.0, aLeadK=a_lead, aLeadTau=0.3, modelProb=0.95)
  lead_two = SimpleNamespace(present=False, radar=False, radarTrackId=0, dRel=0.0, vLead=0.0, aLeadK=0.0, aLeadTau=0.3, modelProb=0.0)
  return SimpleNamespace(leadOne=lead, leadTwo=lead_two)


def test_crash_check_asks_unfloored_plan_and_keeps_floored_plan(monkeypatch):
  # floored frame whose crash check trips on the floored plan: a spare unfloored solve decides crash_cnt, the floored plan is the one kept
  def run_mpc(spare):
    mpc = m.LongitudinalMpc()
    mpc.set_cur_state(25.0, 0.0)
    solves = []
    solve = mpc._solve
    monkeypatch.setattr(mpc, '_solve', lambda *a: solves.append(1) or solve(*a))
    if not spare:
      monkeypatch.setattr(mpc, '_crash_hit', lambda *a: False)   # never trips: no spare solve
    mpc.update(_radarstate(-3.0))
    plan = mpc.x_sol.copy()
    mpc.update(_radarstate(-3.0))                  # the solver still runs after the spare solve
    return plan, mpc.x_sol.copy(), len(solves)
  p1, p2, n = run_mpc(True)
  q1, q2, nq = run_mpc(False)
  assert nq == 2 and n > nq, "scenario must trip the floored crash check and cost a spare solve"
  assert np.array_equal(p1, q1) and np.allclose(p2, q2, atol=1e-4)   # frame 2 differs ~1e-6: acados duals are not restored


def test_lead_without_track_id_stays_stock():
  mpc = Mpc(_radar_floored=False)
  assert mpc.radar_lead_accel(SimpleNamespace(aLeadK=-3.0)) == -3.0
  assert step(mpc, -3.0, tid=-1) == -3.0 and not mpc._radar_floored
