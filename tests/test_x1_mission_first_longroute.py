"""CPU replays for the long-return and low-pad propulsion ASSUMED_SIM scopes."""

import json
import math
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import xml.etree.ElementTree as ET

import pytest

from multidetect.autonomy.x1_mission_first import Action, Bounds
from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, render_x1_request
from multidetect.autonomy.x1_visible_calibration import _wh_wire
from multidetect.autonomy.x1_visible_evidence import select_v2
from multidetect.autonomy.x1_visible_flight import DelayClass
from multidetect.autonomy.x1_visible_recovery import MCRecoveryEnvelope, quantize
from multidetect.sim_teacher import x1_mc_stress as stress
from multidetect.sim_teacher.x1_scenario import SitlScenarioTransport
from scripts import generate_x1_assumed_sim_bounds as assumptions
from scripts import run_x1_closed_loop_suite as suite
from scripts import x1_propulsion_lowpad as lowpad


def _battery(pct):
    remaining = Fraction(pct, 100)
    capacity = Fraction("95.04")
    return _wh_wire(remaining * capacity, min(1, remaining + Fraction(1, 900)) * capacity)


def _return_resources(speed, power_scale=1):
    home = (0, 0, 318.230)
    entry, goal = (25, 16.25, 402.404), (1000, 650, 402.404)
    native = dict(MPC_Z_V_AUTO_DN=1.5, MPC_LAND_SPEED=.7, MPC_LAND_ALT1=10,
                  MPC_LAND_ALT3=1, MPC_LAND_CRWL=.3)
    profile = suite.ROOT / "configs/airframes/delta_tailsitter_gimbal.json"
    caps = stress._phase_power(profile.read_bytes(), 1.5, stress.PHASE_REPLAY)
    assert caps == dict(hover=1240, climb=1329, cruise=1240, descent=1249, touchdown=1249)
    caps = {key: math.ceil(watts * power_scale) for key, watts in caps.items()}
    landing = stress._landing_phases(Fraction("88.174"), native)
    time = sum(landing.values())
    terminal = math.ceil(sum(caps[phase] * seconds for phase, seconds in landing.items()) / time)
    env = MCRecoveryEnvelope(
        "cpu", "a" * 64, entry, home, 20.5, 3, 5, 0, 5, 5, 5, 7, time, 2,
        max(caps["hover"], caps["climb"]), caps["cruise"], terminal, capture_radius_m=25,
    )
    c, _ = stress.mc_continue_resources(entry, [goal, home], error=Fraction("20.5"),
                                         vmax=Fraction(speed), envelope=env)
    distance, return_s, return_wh = env.bounds(frame="cpu", entry=entry, home=home, error=20.5,
                                                altitude_error=3, speed=1, wind=0, ground_speed_cap=21)
    l_row = (0, 0, quantize(0, distance)[1], 0, quantize(0, return_wh, scale=10, max_units=9999)[1],
             0, quantize(0, return_s)[1], 15)
    return (*c, 10), l_row


def _return_oracle(pct, c, l_row, *, flags=51, battery=None):
    doc = render_x1_request(task="Survey the yard", base_request=lowpad.replay_request(),
                           wire=VisibleTicketFacts(b=battery or _battery(pct), c=c, f=flags,
                                                   h=(), l=(l_row,), q=(19.6, 120), s=(1, 2)))
    return select_v2(doc.request).key


def test_return_oracle_and_phase_sensitivity():
    c, l_row = _return_resources(6)
    assert c == (55.8, 208.8, 377, 604, 10)
    assert l_row == (0, 0, 280, 0, 32.8, 0, 95, 15)
    assert _battery(57) == (54.1, 54.3)
    expected = {31: None, 35: None, 55: None, 56: (Action.RETURN, 0), 57: (Action.RETURN, 0),
                58: (Action.RETURN, 0), 59: (Action.CONTINUE, None), 100: (Action.CONTINUE, None)}
    assert {pct: _return_oracle(pct, c, l_row) for pct in expected} == expected
    assert _return_oracle(57, *_return_resources(21)) == (Action.CONTINUE, None)
    assert _return_oracle(57, c, l_row, flags=19) is None
    assert _return_oracle(57, c, l_row, battery=(55.7, 55.8)) == (Action.CONTINUE, None)
    assert _return_oracle(57, c, l_row, battery=(52.4, 52.5)) == (Action.RETURN, 0)
    for scale, upper in [("1.0", 32.8), ("1.1", 36.1), ("1.25", 41.0), ("1.5", 49.2)]:
        c, l_row = _return_resources(6, Fraction(scale))
        assert l_row[4] == upper
        window = [pct for pct in range(1, 101) if _return_oracle(pct, c, l_row) == (Action.RETURN, 0)]
        assert window == ([56, 57, 58] if scale == "1.0" else [])
    ratio = 9.9e-6 * 1050**2 / (1.3388e-5 * 1100**2)
    assert 100 * (ratio - 1) == pytest.approx(-32.6, abs=0.05)


def test_long_battery_fault_never_writes_a_refill():
    long_scope = assumptions.MC_BATTERY_SCOPES[assumptions.MC_LONG_RETURN_PROFILE]
    from multidetect.sim_teacher.x1_scenario import load_schedule

    fault, = load_schedule(suite.ROOT / long_scope.schedule, ["battery_drop"])
    commands = []
    transport = SitlScenarioTransport(lambda *args: commands.append(args), battery_cut_until_boot_exit=True)
    transport.battery_prior = 96
    assert transport.restore(fault) == {"recovery": {"status": "deferred_to_owned_boot_exit"},
                                        "parameters_restored": False}
    assert commands == [] and transport.battery_prior is None


def test_lowpad_scope_byte_and_key_pins(tmp_path):
    document = lowpad.verify_scope()
    assert document["seed"] == 91000 and document["scope"] == "SITL-only"
    assert lowpad.TEMPLATE.read_bytes() == (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode()
    assert sha256(lowpad.TEMPLATE.read_bytes()).hexdigest() == lowpad.TEMPLATE_SHA
    template = tmp_path / "mutated-template.json"
    for mutate in ({**document, "extra": 1}, {**document, "dynamics": {**document["dynamics"], "extra": 1}},
                   {key: val for key, val in document.items() if key != "model_sha256"}):
        template.write_text(json.dumps(mutate))
        with pytest.raises(ValueError, match="fields mismatch"):
            lowpad.verify_scope(template)
    template.write_bytes(lowpad.TEMPLATE.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        lowpad.verify_scope(template)
    long_scope = assumptions.MC_BATTERY_SCOPES[assumptions.MC_LONG_RETURN_PROFILE]
    for changes in ({"schedule": suite.ROOT / long_scope.schedule}, {"seed": 91001}):
        with pytest.raises(ValueError, match="seed, schedule or pad"):
            lowpad.verify_scope(**changes)
    pad = ET.parse(lowpad.PAD).getroot()
    assert pad.findtext("model/link/collision/geometry/box/size") == "12 12 0.5"
    assert pad.findtext("model/link/sensor/contact/collision") == "pad_surface"


def test_lowpad_producer_motor_loss_and_sibling_audits():
    doc = lowpad.verify_scope()
    positive, decision = lowpad.replay(doc)
    assert positive.u == (1, 10, 17, 18, 0)
    assert positive.uncontrolled_contact_upper_s == 2
    assert decision == (Action.LAND_NOW, 0)

    def edit_native(row):
        return replace(row, delay_audit=tuple(
            replace(item, bound=DelayClass("native", False, 0, 0)) if item.bound.family == "native" else item
            for item in row.delay_audit))

    for options in (
        dict(wait_s=17), dict(n=None), dict(n=(0, 0, 3.7, 0, 11, 143)),
        dict(n=(0, 0, 4.0, 0, 10, 143)), dict(battery_wh=(3.8, 3.9)),
        dict(change=edit_native),
        dict(change=lambda row: replace(row, delay_audit=row.delay_audit[:-1])),
        dict(change=lambda row: replace(row, cutoff_latched_for_all_motors=False)),
        dict(change=lambda row: replace(row, cutoff_contact_gap_upper_m=1.6)),
        dict(change=lambda row: replace(row, energy_wh=Bounds(0, 0))),
        dict(change=lambda row: replace(row, source_us=row.source_us - 501_000)),
        dict(change=lambda row: replace(row, frame=replace(row.frame, fault_generation=0))),
        dict(change=lambda row: replace(row, installed_suffix_sha256="e" * 64)),
        dict(change=lambda row: replace(row, dynamics_sha256="e" * 64)),
    ):
        preview, result = lowpad.replay(doc, **options)
        assert preview.u is None or preview.u[0] == 0, options
        assert result != (Action.LAND_NOW, 0), options


@pytest.mark.parametrize("changes", [
    {"state": 2, "all_commands_cut": True},
    {"state": 3, "all_commands_cut": True},
    {"pack_sample": None},
    {"pack_sample": [992_000_000, 1100]},
    {"pack_sample": [996_000_000, -1]},
    {"joint_rad_s": [70, 70, None, 70]},
    {"base_velocity_enu": [2.1, 0, 0]},
    {"base_velocity_enu": [0, 0, 0.31]},
    {"base_pose_enu": [0, 0, 1.67, 0, 0, 0, 0]},
    {"sim_ns": 1_004_000_000, "pack_sample": [1_000_000_000, 1100]},
    {"energy_wh": 3.89},
])
def test_lowpad_motor_readback_must_match_owned_physics_step(changes):
    def change(sample):
        raw = {**json.loads(sample.motor_readback_json), **changes}
        return replace(sample, motor_readback_json=json.dumps(raw))

    preview, decision = lowpad.replay(lowpad.verify_scope(), change=change)
    assert preview.u is None
    assert decision != (Action.LAND_NOW, 0)


@pytest.mark.parametrize("case_id", [assumptions.MC_LONG_RETURN_CASE, lowpad.CASE_ID])
def test_new_cases_are_explicit_wire_v2_opt_ins(case_id):
    assert len(suite.select_cases([])) == 8
    args, selected = suite.parse_args(["--list-cases", "--wire-v2", "--case", case_id])
    assert args.decision_session_wire_version == 2
    case, = selected
    assert case.id == case_id and case.opt_in
    with pytest.raises(SystemExit):
        suite.parse_args(["--case", case_id])


def test_lowpad_suite_stages_pinned_world_and_preserves_live_gate(tmp_path, monkeypatch, capsys):
    import os

    world_root = suite.ROOT / os.environ.get("MULTIDETECT_RTF_WORLD_ROOT", ".tmp/mc-scope-world")
    base_world = world_root / f"{suite.WORLD}.sdf"
    if not base_world.is_file():
        pytest.skip("pinned Iowa SDF required for the low-pad scene staging check")
    monkeypatch.setattr(suite, "ROOT", tmp_path)
    output = tmp_path / ".tmp" / "lowpad-cpu"
    arguments = ["--wire-v2", "--case", lowpad.CASE_ID, "--world-root", str(world_root),
                 "--output", str(output)]
    assert suite.main([*arguments, "--plan-only"]) == 0
    result = json.loads((output / "propulsion-preflight.json").read_bytes())
    world_path = output / "propulsion-lowpad-world.sdf"
    assert result["lowpad_world_sha256"] == sha256(world_path.read_bytes()).hexdigest()
    assert result["oracle"] == ["land-now", 0] and result["sitl_runs"] == 0
    world = ET.parse(world_path).getroot().find("world")
    assert world.get("name") == lowpad.WORLD_NAME
    assert world.findtext("physics/max_step_size") == "0.004"
    assert world.findtext("spherical_coordinates/elevation") == "318.23"
    assert world.findtext("model/link/sensor/contact/collision") == "pad_surface"
    assert [model.get("name") for model in world.findall("model")] == ["x1_mc_propulsion_lowpad"]
    assert any(plugin.get("name") == "gz::sim::systems::Contact" for plugin in world.findall("plugin"))

    with pytest.raises(SystemExit) as exc:
        suite.main(arguments)
    assert exc.value.code == 2 and lowpad.LIVE_GATE in capsys.readouterr().err
    bad_world = tmp_path / "mutated-preserving-xml.sdf"
    bad_world.write_bytes(base_world.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="base world SHA-256"):
        lowpad.stage_world(tmp_path / "reject.sdf", lowpad.verify_scope(), bad_world)
    assert not (tmp_path / "reject.sdf").exists()
