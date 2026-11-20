"""Sprint 9D: heterogeneous partial-service selection on asymmetric matrices."""
import time

import numpy as np
import pytest

from app.services.overflow import plan_heterogeneous_overflow


def instance(demands, service=None, *, n_vehicles=2):
    n = len(demands)
    rng = np.random.default_rng(74)
    dist = rng.uniform(200., 1100., (n + 1, n + 1))
    duration = rng.uniform(20., 80., (n + 1, n + 1))
    np.fill_diagonal(dist, 0.)
    np.fill_diagonal(duration, 0.)
    demand_arr = np.array([0.] + list(demands), dtype=float)
    service_arr = np.array([0.] + list(service or [0.] * n))
    return dist, duration, demand_arr, service_arr


def solve(demands, capacities, shifts, priority=None, service=None,
          earliest=None, latest=None, *, departure_max=0., deadline=None):
    d, dur, loads, svc = instance(demands, service)
    n = len(demands)
    plan = plan_heterogeneous_overflow(
        d, dur, loads, svc, earliest, latest, capacities, shifts,
        priority or [0] * n, False, 0., departure_max,
        time.perf_counter() + 4. if deadline is None else deadline,
        max_refinement_moves=0,
    )
    assert plan.state.is_feasible()
    visited = plan.state.visited_customers()
    assert not set(plan.unassigned).intersection(visited)
    assert visited | set(plan.unassigned) == set(range(1, n + 1))
    assert sum(len(route) > 2 for route in plan.state.routes) <= len(capacities)
    for slot, route in enumerate(plan.state.routes):
        assert plan.state.route_loads[slot] <= capacities[slot] + 1e-6
        assert plan.state.route_durations[slot] <= shifts[slot] + 1e-6
    return plan


def test_more_deliveries_selected_with_true_heterogeneous_capacities():
    plan = solve([40, 40, 40, 40, 120], [200., 50.], [5000., 5000.])
    assert len(plan.state.visited_customers()) == 4
    assert plan.unassigned == [5]
    assert plan.reasons[5] == "insufficient_remaining_capacity"
    assert plan.state.route_loads == pytest.approx([120., 40.])


def test_high_priority_customer_is_processed_before_smaller_deliveries():
    plan = solve([40, 40, 40, 40, 120], [200., 50.], [5000., 5000.],
                 priority=[0, 0, 0, 0, 10])
    assert 5 in plan.state.visited_customers()
    assert len(plan.unassigned) >= 1
    assert 5 not in plan.unassigned


def test_each_vehicle_has_its_own_shift_limit():
    plan = solve([8, 8, 8], [10., 10.], [400., 1500.],
                 service=[650., 0., 0.])
    assert 1 in plan.state.routes[1]
    assert plan.state.route_durations[1] > 400.
    assert len(plan.unassigned) >= 1


def test_depot_departure_search_is_used_when_packing():
    d, dur, loads, svc = instance([6, 4, 4, 4])
    lo = np.array([0., 5000., 5000., 5000., 5000.])
    hi = np.full(5, 6100.)
    plan = plan_heterogeneous_overflow(
        d, dur, loads, svc, lo, hi, [10., 5.], [1000., 1000.],
        [0, 0, 0, 0], False, 0., 5000.,
        time.perf_counter() + 5., max_refinement_moves=0,
    )
    assert len(plan.state.visited_customers()) >= 2
    assert plan.state.is_feasible()
    assert all(
        dep > 0. for dep, route in zip(
            plan.state.route_departures, plan.state.routes
        ) if len(route) > 2
    )


def test_elapsed_budget_causes_explicit_unassigned_reasons():
    plan = solve([50., 50., 50.], [100., 40.], [5000., 5000.],
                 deadline=time.perf_counter() - 1.)
    assert plan.budget_exhausted
    assert plan.unassigned == [1, 2, 3]
    assert set(plan.reasons.values()) == {"time_budget_exhausted"}


def test_repeatable_plan_with_asymmetry_and_stable_vehicles():
    kw = dict(demands=[10., 50., 10., 40., 20., 40.],
              capacities=[100., 40., 20.],
              shifts=[3000., 1500., 1000.])
    one = solve(**kw)
    two = solve(**kw)
    assert one.state.routes == two.state.routes
    assert one.unassigned == two.unassigned
    assert one.state.route_departures == two.state.route_departures
