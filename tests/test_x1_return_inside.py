"""CPU tests for the sealed hover-to-outbound timing and geometry."""
from collections import deque
from fractions import Fraction
from types import SimpleNamespace

import pytest

from multidetect.autonomy.x1_visible_recovery import MCRecoveryEnvelope, quantize
from multidetect.sim_teacher import x1_mc_stress as stress
from multidetect.sim_teacher.x1_return_inside import ReturnInsideScenario
from multidetect.sim_teacher.x1_scenario import CollectorScenario
from scripts import run_x1_autonomy_demo as demo


@pytest.fixture
def scenario(monkeypatch):
    scenario = ReturnInsideScenario.__new__(ReturnInsideScenario)
    scenario.markers = deque()
    scenario.faults = (SimpleNamespace(values={"pct": 57}),)
    state = SimpleNamespace(received_monotonic_ns={"BATTERY_STATUS": 101}, pack=0, pct=59)
    scenario.reader = SimpleNamespace(latest_control_state=lambda: state)
    monkeypatch.setattr(scenario, "_fresh_sample", lambda _, *, max_age_ms, state:
                        {"id": state.pack, "battery_remaining": state.pct} if max_age_ms == 500 else None)
    return scenario, state


def test_wait_for_post_injection_wire_at_hover(scenario):
    scenario, state = scenario
    assert not scenario._departure_ready(10_000)
    scenario.markers.append({"observed_boot_ms": 5_100, "receive_monotonic_ns": 100})
    assert not scenario._departure_ready(10_099)
    assert scenario._departure_ready(10_100)
    state.received_monotonic_ns["BATTERY_STATUS"] = 100
    assert not scenario._departure_ready(10_100)
    state.received_monotonic_ns["BATTERY_STATUS"] = 101
    state.pack = 1
    assert not scenario._departure_ready(10_100)
    state.pack = 0
    state.pct = 60
    assert not scenario._departure_ready(10_100)
    assert len(scenario.markers) == 1


def test_tick_uses_actual_accepted_outbound_object(scenario, monkeypatch):
    scenario, _ = scenario
    scenario.processed_events = set()
    scenario.check = lambda: None
    command = SimpleNamespace(kind="mc_reposition")
    scenario.cadence_steps = (None, SimpleNamespace(command=command))
    calls = []
    monkeypatch.setattr(CollectorScenario, "tick", lambda _, *args, **kwargs: calls.append((args, kwargs)))
    scenario.tick(0, None, step_boundary=True)
    scenario.tick(0, None, active_mc_command=SimpleNamespace(kind="mc_reposition"))
    scenario.tick(1, None, active_mc_command=command)
    assert calls == []
    scenario.tick(0, None, active_mc_command=command)
    assert calls[0][1]["active_mc_command"] is command
    scenario.processed_events.add(0)
    scenario.tick(1, None, step_boundary=True)
    assert calls[1][1]["step_boundary"] is True


def test_inside_worst_case_wh_uses_unchanged_resource_formulas():
    a = demo.assumptions
    scope = a.MC_BATTERY_SCOPES[a.MC_INSIDE_RETURN_PROFILE]
    options = dict(mode="sim", world=a.WORLD, image=a.IMAGE, profile_path=demo.PROFILE)
    template = a.generate_mission_first_mc_battery(**options, profile_id=a.MC_INSIDE_RETURN_PROFILE)
    previous = a.generate_mission_first_mc_battery(**options, profile_id=a.MC_SHORT_RETURN_EARLY_PROFILE)
    assert all(template[name] == previous[name] for name in ("native", "battery", "px4_native_parameters"))
    limits = template["mc_continue_speed"]["value"]
    native = template["px4_native_parameters"]["value"]
    caps = stress._phase_power(demo.PROFILE.read_bytes(), 1.5, stress.PHASE_REPLAY)
    target = (1026.0, 666.9, scope.transit_amsl_m)
    home = (0, 0, 318.23)
    radial = (target[0]**2 + target[1]**2)**0.5
    r = limits["entry_radius_m"][1]
    entry = (r * target[0] / radial, r * target[1] / radial,
             home[2] + limits["entry_height_above_home_m"][1])
    descent = stress._landing_phases(Fraction(76), native)
    env = MCRecoveryEnvelope("cpu", "a" * 64, entry, home, 20.5, 3, 5, 0, 5, 5, 5, 7,
                             sum(descent.values()), 2, max(caps["hover"], caps["climb"]),
                             caps["cruise"], caps["descent"], capture_radius_m=25)
    c, _ = stress.mc_continue_resources(entry, [target, home], error=Fraction(41, 2),
                                         vmax=Fraction(6), envelope=env)
    _, t, wh = env.bounds(frame="cpu", entry=entry, home=home, error=20.5, altitude_error=3,
                         speed=2, wind=0, ground_speed_cap=21)
    wire_wh = quantize(0, wh, scale=10, max_units=9999)[1]
    native_wh = sum(Fraction(str(leg["peak_power_w"])) * leg["duration_s"] for leg in
                    template["native"]["return"]["3"]["value"]["legs"]) / 3600
    assert (54.3 + 2.5 <= c[0]) and (wire_wh + 19.6 + 2.5 <= 54.1)
    assert min(Fraction("95.04") - Fraction("41.637"), Fraction("95.04") * Fraction(".57"),
               Fraction("54.1")) - native_wh - Fraction("19.536") >= Fraction("2.5")
    print(f"CPU_RETURN_INSIDE_WORST c={c} wire_s={t} wire_wh_raw={wh} wire_wh={wire_wh} "
          f"native_wh={float(native_wh):.9f} cap_phases={descent}")


def test_prime_visible_clock_after_injection_only_and_rate_limited(scenario, monkeypatch):
    scenario, _ = scenario
    calls = []
    monkeypatch.setattr(scenario, "_motion_data", lambda *args, **kwargs: calls.append((args, kwargs)))
    # Nothing to prime before the injection marker exists.
    assert scenario._prime_visible_clock(10_000, 0.0) == 0.0
    assert calls == []
    scenario.markers.append({"observed_boot_ms": 5_100, "receive_monotonic_ns": 100})
    first = scenario._prime_visible_clock(10_000, 0.0)
    assert first > 0.0 and len(calls) == 1
    assert calls[0][0][0] == 0 and calls[0][1]["include_mission_first"] is True
    # Rate limited: a second call inside the interval does not capture again.
    assert scenario._prime_visible_clock(10_020, first) == first
    assert len(calls) == 1
    assert scenario._prime_visible_clock(10_600, first - 1.0) >= first
    assert len(calls) == 2
