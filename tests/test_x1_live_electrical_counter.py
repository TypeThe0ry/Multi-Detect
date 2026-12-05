"""CPU coverage for the scoped X1 ESC discharge bounds and executor input."""
import json
from dataclasses import replace
from math import ceil
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

from multidetect.sim_teacher import x1_sitl_electrical_counter as counter
from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
from multidetect.sim_teacher.x1_visible_provider import SitlVisibleProvider
from scripts import generate_x1_assumed_sim_bounds as assumptions


def make_manifest(tmp_path):
    doc = assumptions.generate_electrical_counter_bounds(
        mode="sim", world=assumptions.WORLD, image=assumptions.IMAGE,
        profile_path=Path("configs/airframes/delta_tailsitter_gimbal.json"),
        profile_id=assumptions.MC_LONG_RETURN_PROFILE,
    )
    path = tmp_path / "bounds.json"
    path.write_bytes(counter.manifest_bytes(doc))
    return path, doc


def test_bounds_put_new_review_next_to_pinned_template(tmp_path):
    path, doc = make_manifest(tmp_path)
    bounds = assumptions.load_electrical_counter_bounds(path)
    assert bounds.review_sha256 is None
    scope = assumptions.MC_BATTERY_SCOPES[assumptions.MC_LONG_RETURN_PROFILE]
    assert doc["template_sha256"] == scope.template_sha256
    assert doc["schedule_sha256"] == scope.schedule_sha256
    assert doc["model"]["basis"] == "ASSUMED_PARAMS_SWEEP"
    review = path.with_suffix(".validation.json")
    verdict = dict(schema=counter.REVIEW_SCHEMA, basis=counter.BASIS, scope="SITL-only",
                   bounds_sha256=bounds.sha256, decision="approved")
    review.write_text(json.dumps(verdict))
    assert assumptions.load_electrical_counter_bounds(path).review_sha256
    review.write_text(json.dumps({**verdict, "bounds_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="review"):
        assumptions.load_electrical_counter_bounds(path)
    path.write_bytes(counter.manifest_bytes({**doc, "scope": "real"}))
    with pytest.raises(ValueError, match="manifest"):
        assumptions.load_electrical_counter_bounds(path)


def listener_line(timestamp=20_000):
    escs = "".join(
        f"  esc[{i}] (esc_report):\n    timestamp: {timestamp - i}\n"
        f"    esc_rpm: {630 + i}\n    actuator_function: {101 + i}\n"
        for i in range(4)
    )
    return (f"\x1b[2J\x1b[H\nTOPIC: esc_status instance 0 #1\n"
            f" esc_status\n    timestamp: {timestamp} (0.001 seconds ago)\n"
            f"    esc_count: 4\n    esc_online_flags: 15\n{escs}")


def test_listener_uses_instance_0_and_orders_commands_by_function():
    assert counter.parse_esc_batch(listener_line() + listener_line(24_000)) == (
        counter.EscSample(20_000, (630, 631, 632, 633)),
        counter.EscSample(24_000, (630, 631, 632, 633)),
    )
    for a, b in (("instance 0", "instance 1"), ("103", "101"), ("esc_rpm: 633", "esc_rpm: 1101"),
                 ("(esc_report)", "(other_topic)")):
        with pytest.raises(ValueError):
            counter.parse_esc_batch(listener_line().replace(a, b))


def sample(hrt, rpm):
    return counter.EscSample(hrt, (rpm,) * 4)


def test_rectangular_counter_pricing_gaps_and_counts():
    model = counter.ElectricalCounter()
    model.update("p/123:456", (8_000, 1, 0), (), 1_000_000)
    model.update("p/123:456", (200_000, 2, 20_000), (
        sample(20_000, 600), sample(24_000, 700), sample(200_000, 1100),
    ), 1_100_000)
    first = model.reading(210_000, 1_100_000)
    assert first.samples == 3 and first.uncovered_us == 186_000
    assert first.no_root_samples == 1
    ceiling, ceiling_current, _ = counter._load((1100,) * 4)
    measured, measured_current, _ = counter._load((701,) * 4)
    assert first.used_hj_upper == ceil((ceiling * 186_000 + measured * 4000) / 100_000_000)
    assert first.used_mah_upper == ceil((ceiling_current * 186_000 + measured_current * 4000) / 3_600_000)
    model.update("p/123:456", (250_000, 2, 20_000), (
        sample(200_000, 1100), sample(204_000, 700), sample(208_000, 600), sample(212_000, 600),
    ), 1_104_000)
    second = model.reading(210_000, 1_105_000)
    assert second.source_us == 208_000 and second.samples == 5
    assert second.used_hj_upper >= first.used_hj_upper
    assert second.used_mah_upper >= first.used_mah_upper
    assert second.sample_sha256 != first.sample_sha256
    assert model.reading(900_000, 1_104_000) is None
    assert model.reading(220_000, 1_700_000) is None


@pytest.mark.parametrize("boot,status,samples", [
    ("2:3", (28_000, 2, 20_000), (sample(28_000, 600),)),
    ("1:3", (28_000, 1, 0), ()),
    ("1:3", (28_000, 2, 24_000), (sample(28_000, 600),)),
    ("1:3", (28_000, 2, 20_000), (sample(24_000, 500),)),
])
def test_reset_or_conflicting_sample_latches_refusal(boot, status, samples):
    model = counter.ElectricalCounter()
    model.update("1:3", (16_000, 1, 0), (), 10)
    model.update("1:3", (24_000, 2, 20_000), (sample(24_000, 700),), 20)
    assert model.reading(24_000, 20)
    model.update(boot, status, samples, 30)
    assert model.reading(30_000, 30) is None


def test_unobserved_initial_arm_cannot_anchor():
    model = counter.ElectricalCounter()
    model.update("1:3", (24_000, 2, 20_000), (sample(24_000, 700),), 20)
    assert model.reading(24_000, 20) is None


def test_exec_uses_tighter_of_soc_wire_and_both_counters(tmp_path):
    path, _ = make_manifest(tmp_path)
    generated = assumptions.load_electrical_counter_bounds(path)
    bounds = replace(generated, review_sha256="a" * 64)
    provider = SimpleNamespace(electrical_bounds=bounds)
    live = SimpleNamespace(battery_bounds=(16.2, 54, 95.04), visible_provider=provider,
                           budget=dict(battery_capacity_wh=95.04, energy_wh=97.68),
                           assumed_sim={"sha256": bounds.template_sha256}, consumption_high_water={})
    row = dict(id=0, fault_bitmask=0, charge_state=1, battery_remaining=59,
               current_battery=-1, energy_consumed=-1, current_consumed=0)
    r = counter.CounterReading(24_000, 30, 20_000, 200, 250, 0, 0, 20, "a"*64, "b"*64)
    evidence = counter.ElectricalBatteryEvidence(bounds, r, 2, 54.1)
    fn = LiveContinueEvidence.remaining_energy_wh
    assert fn(live, row) == pytest.approx(4.752)
    assert fn(live, row, electrical=evidence) == pytest.approx(54.1)
    assert fn(live, row, electrical=replace(evidence, wire_lower_wh=95)) == pytest.approx(54.1728)
    assert fn(live, row, electrical=replace(evidence, reading=replace(r, used_mah_upper=3000))) == pytest.approx(46.44)
    assert fn(live, row, electrical=replace(evidence, reading=replace(r, used_hj_upper=2000))) == pytest.approx(95.04-2000/36)
    assert fn(live, {**row, "energy_consumed": 15}, electrical=evidence) is None
    provider.electrical_bounds = generated
    assert fn(live, row, electrical=replace(evidence, bounds=generated)) is None
    live.assumed_sim = None
    provider.electrical_bounds = bounds
    assert fn(live, row, electrical=evidence) is None


def test_provider_requires_matching_fault_generation_and_voltage_proof(tmp_path):
    path, _ = make_manifest(tmp_path)
    bounds = assumptions.load_electrical_counter_bounds(path)
    reading = counter.CounterReading(1000, 50, 900, 20, 15, 4, 0, 1, "a"*64, "b"*64)
    provider = SimpleNamespace(_electrical=SimpleNamespace(reading=lambda *args: reading),
                               lock=Lock(), generation=1, electrical_bounds=bounds, fault_pct=57,
                               identity=object(), _electrical_record=None, _electrical_last_log=None)
    provider.parameters = SimpleNamespace(generation=1, parameter_sha256="digest", drain_s=1, floor_pct=57)
    stamp = SimpleNamespace(identity=provider.identity, hrt_us=1100, received_us=55,
                            parameter_generation=1, fault_generation=1, parameter_sha256="digest")
    proof = SimpleNamespace(capture=SimpleNamespace(scope=SimpleNamespace(frame=stamp), raw_battery=object()),
                            battery_proof=SimpleNamespace(b=(54.1, 54.3)))
    row = dict(id=0, fault_bitmask=0, charge_state=1, battery_remaining=59,
               current_battery=-1, energy_consumed=-1, current_consumed=0)
    fn = SitlVisibleProvider.electrical_evidence
    shadow, e = fn(provider, row, proof)
    assert shadow is False and e.soc_error_pct == 2
    provider.electrical_bounds = replace(bounds, review_sha256="a" * 64)
    assert fn(provider, row, proof)[0] is True
    stamp.parameter_generation = 0
    assert fn(provider, row, proof) == (True, None)
    stamp.parameter_generation = 1
    proof.battery_proof.b = None
    assert fn(provider, row, proof) == (True, None)


def test_guarded_poll_uses_one_container_and_refuses_process_restart(monkeypatch):
    from multidetect.sim_teacher import x1_visible_provider as adapter

    def status(hrt, state, arm):
        return f"    timestamp: {hrt}\n    arming_state: {state}\n    armed_time: {arm}\n"

    def burst(before, esc, after, pid):
        return (before + "\nX1-ESC-BURST\n" + esc + "\nX1-VEHICLE-AFTER\n"
                + after + f"\nX1-PX4-BOOT {pid}\n").encode()

    prearm = status(12_000, 1, 0)
    airborne = status(24_000, 2, 16_000)
    out = iter((burst(prearm, "never published", prearm, "1:3"),
                burst(airborne, listener_line(), airborne, "1:3"),
                b"\nX1-PX4-BOOT-CHANGED\n"))
    model = counter.ElectricalCounter()
    seen = []

    def run(argv, **kwargs):
        assert argv[:3] == ["docker", "exec", "owned-container"]
        assert kwargs["timeout"] == 4
        stdout = next(out)
        return SimpleNamespace(stdout=stdout, returncode=75 if b"CHANGED" in stdout else 0)

    def wait(_):
        seen.append(model.reading(24_000, 101))

    provider = SimpleNamespace(lock=Lock(), stop=SimpleNamespace(is_set=lambda: False, wait=wait),
                               _electrical=model)
    monkeypatch.setattr(adapter.subprocess, "run", run)
    monkeypatch.setattr(adapter.time, "monotonic_ns", lambda: 100_000)
    SitlVisibleProvider._poll_electrical(provider, "docker", "owned-container")
    assert seen[0] is None and seen[1].samples == 1
    assert model.reading(24_000, 101) is None


def test_no_root_proxy_current_is_capped_at_the_pack_discharge_limit():
    cap = counter.DEMAND.pack_max_discharge_c * counter.PACK.total_capacity_ah
    power, current, no_root = counter._load((1100,) * 4)
    assert no_root and current == cap == 132.0
    # A demand with a physical bus-current solution keeps its solved current (the cap only touches the proxy).
    light_power, light_current, light_no_root = counter._load((300,) * 4)
    assert not light_no_root and light_current < cap


@pytest.mark.parametrize("gap_us", [30_000, 60_000])
def test_isolated_short_gaps_cost_less_than_the_full_ceiling(gap_us, monkeypatch):
    # 120 ms of 4 ms steps lets any lag headroom decay before each isolated gap.
    def run(window):
        monkeypatch.setattr(counter, "GAP_LAG_MAX_US", window)
        model = counter.ElectricalCounter()
        model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
        samples, t = [sample(20_000, 500)], 20_000
        for _ in range(200):
            for _ in range(30):
                t += 4_000
                samples.append(sample(t, 500))
            t += gap_us
            samples.append(sample(t, 500))
        model.update("p/1:2", (4_000_000, 2, 20_000), tuple(samples), 1_100_000)
        return model.reading(t, 1_100_000)

    lagged, ceiling_gaps = run(100_000), run(0)  # window 0 = every gap at the full ceiling (previous policy)
    assert lagged.uncovered_us == ceiling_gaps.uncovered_us == 200 * gap_us
    assert lagged.used_hj_upper < ceiling_gaps.used_hj_upper
    assert lagged.used_mah_upper < ceiling_gaps.used_mah_upper
    base_power = counter._load((501,) * 4)[0]
    assert lagged.used_hj_upper >= ceil(base_power * (30 * 4_000 + gap_us) * 200 / 100_000_000)


def test_consecutive_short_gaps_compound_toward_the_ceiling():
    model = counter.ElectricalCounter()
    model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
    samples = tuple(sample(20_000 + k * 30_000, 500) for k in range(300))
    model.update("p/1:2", (400_000, 2, 20_000), samples, 1_100_000)
    reading = model.reading(samples[-1].hrt_us, 1_100_000)
    ceiling, _, _ = counter._load((1100,) * 4)
    span = 299 * 30_000
    # No information about the unseen commands in a train of gaps: the bound approaches the ceiling, never above it.
    assert ceil(ceiling * span * 0.9 / 100_000_000) <= reading.used_hj_upper <= ceil(ceiling * span / 100_000_000)


def test_gaps_beyond_the_lag_window_keep_the_full_ceiling():
    model = counter.ElectricalCounter()
    model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
    model.update("p/1:2", (400_000, 2, 20_000), (sample(20_000, 500), sample(130_000, 500)), 1_100_000)
    reading = model.reading(130_000, 1_100_000)
    ceiling, _, _ = counter._load((1100,) * 4)
    assert reading.uncovered_us == 110_000
    assert reading.used_hj_upper == ceil(ceiling * 110_000 / 100_000_000)


def test_gap_after_a_command_drop_starts_from_the_decaying_real_speed():
    def drop_then_gap(high):
        model = counter.ElectricalCounter()
        model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
        first = [sample(20_000 + 4_000 * k, high) for k in range(1, 30)]
        t = first[-1].hrt_us
        samples = (*first, sample(t + 4_000, 0), sample(t + 12_000, 0))  # drop to 0, then an 8 ms gap
        model.update("p/1:2", (400_000, 2, 20_000), samples, 1_100_000)
        return model.reading(samples[-1].hrt_us, 1_100_000)

    spun, idle = drop_then_gap(1000), drop_then_gap(0)
    # The motors are still spinning down when the gap starts, so the same zero commands cost more.
    assert spun.used_hj_upper > idle.used_hj_upper and spun.used_mah_upper >= idle.used_mah_upper


def test_four_ms_step_after_a_drop_bills_the_start_of_interval_real_speed():
    def run(high):
        model = counter.ElectricalCounter()
        model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
        samples = [sample(20_000 + 4_000 * k, high) for k in range(1, 40)]
        t = samples[-1].hrt_us
        samples += [sample(t + 4_000 * k, 0) for k in range(1, 400)]  # commanded idle, motors spinning down
        model.update("p/1:2", (4_000_000, 2, 20_000), tuple(samples), 1_100_000)
        return model.reading(samples[-1].hrt_us, 1_100_000)

    spun, idle = run(1100), run(0)
    assert spun.used_hj_upper > idle.used_hj_upper


@pytest.mark.parametrize("dt_us", [3_000, 3_999, 4_001, 4_100, 5_000, 8_000, 12_000, 16_000, 20_000])
def test_jittered_normal_steps_do_not_saturate_to_the_ceiling(dt_us):
    def run(dt):
        model = counter.ElectricalCounter()
        model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
        samples = tuple(sample(20_000 + dt * k, 640) for k in range(1, 10_000))
        model.update("p/1:2", (400_000_000, 2, 20_000), samples, 1_100_000)
        return model.reading(samples[-1].hrt_us, 1_100_000)

    nominal, jittered = run(4_000), run(dt_us)
    assert jittered.uncovered_us == dt_us  # only the arm-to-first-sample interval is unobserved
    # Same hover demand over (nearly) the same span: within a few percent, nowhere near the full ceiling.
    span_ratio = (jittered.source_us - 20_000) / (nominal.source_us - 20_000)
    assert jittered.used_hj_upper <= nominal.used_hj_upper * span_ratio * 1.05 + 2
    ceiling, _, _ = counter._load((1100,) * 4)
    assert jittered.used_hj_upper < 0.7 * ceiling * (jittered.source_us - 20_000) / 100_000_000


def test_interval_histogram_is_kept_for_the_review_record():
    model = counter.ElectricalCounter()
    model.update("p/1:2", (8_000, 1, 0), (), 1_000_000)
    times = [20_000, 24_000, 28_100, 36_000, 80_000, 300_000]
    model.update("p/1:2", (400_000, 2, 20_000), tuple(sample(t, 600) for t in times), 1_100_000)
    reading = model.reading(300_000, 1_100_000)
    assert reading.dt_hist == (0, 2, 1, 1, 1)  # 4.0 ms, 4.1 ms | 7.9 ms | 44 ms | 220 ms
    assert counter.manifest(template_sha256="a" * 64, scope_sha256="b" * 64, schedule_sha256="c" * 64,
                            image_id="x")["model"]["step_max_us"] == 20_000
