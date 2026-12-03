import json
import shutil
from fractions import Fraction

import pytest

from multidetect.sim_teacher import x1_bat1_soc_bound as bat1
from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
from scripts import x1_bat1_coulomb_return_preflight as preflight

CONTAINER = dict(image_id=bat1.IMAGE_ID, image_identity_source='container_inspect', container_id='c' * 64)


def approval(**changes):
    return dict(dict(schema=bat1.SCHEMA, decision='approved', basis='ASSUMED_SIM', scope='SITL-only',
                     soc_error_pct=2, image_id=bat1.IMAGE_ID,
                     patch_sha256=[sha for _, sha in bat1.PATCHES], profile_id=bat1.PROFILE_ID,
                     mass_note=bat1.MASS_NOTE, reviewer='CPU fixture', approval_basis='fixture',
                     review_report='fixture.md'), **changes)


@pytest.fixture
def case_dir(tmp_path):
    shutil.copyfile(bat1.CASE_DIR / 'profile.json', tmp_path / 'profile.json')
    (tmp_path / bat1.REVIEW_NAME).write_text(json.dumps(approval()))
    return tmp_path


def live(case_dir, *, container=CONTAINER, active_profile=bat1.PROFILE_ID, assumed_id=bat1.IMAGE_ID,
         counter_error=0, energy_budget=97.68, source_root=bat1.SOURCE_ROOT):
    evidence = LiveContinueEvidence.__new__(LiveContinueEvidence)
    evidence.assumed_sim = dict(image_id=assumed_id) if active_profile else None
    evidence._bat1_soc_profile_id = active_profile
    evidence.budget = {'battery_capacity_wh': 95.04, 'energy_wh': energy_budget}
    evidence.battery_bounds = (16.8, 54, counter_error)
    evidence.consumption_high_water = {}
    evidence.start_bat1_soc_bound(container, case_dir=case_dir, source_root=source_root)
    return evidence


def row(pct=60, **changes):
    return dict(dict(id=0, battery_remaining=pct, current_consumed=66 * (100 - pct), current_battery=1650,
                     energy_consumed=-1, charge_state=1, fault_bitmask=0), **changes)


def test_only_soc_term_is_replaced(case_dir):
    evidence = live(case_dir)
    assert evidence._bat1_soc_bound.soc_error_pct == 2
    # At 60%, mAh still binds the min at 95.04 - 44.352 Wh.
    assert evidence.remaining_energy_wh(row()) == pytest.approx(50.688)
    assert evidence.remaining_energy_wh(row(61)) is None  # backward counter
    assert evidence.consumption_high_water == {'mAh': pytest.approx(44.352)}
    # At full charge, SOC binds. The capped budget and counter uncertainty still bind at 60%.
    assert live(case_dir).remaining_energy_wh(row(100, current_consumed=1)) == pytest.approx(93.1392)
    assert live(case_dir, energy_budget=85, counter_error=3).remaining_energy_wh(row()) == pytest.approx(37.648)
    assert live(case_dir, counter_error=95.04).remaining_energy_wh(row()) == 0


@pytest.mark.parametrize('changes', [dict(current_battery=-1, current_consumed=0), dict(current_battery=-1),
                                     dict(current_consumed=2600), dict(current_battery=20_001)])
def test_legacy_row_uses_54_pp(case_dir, changes):
    assert live(case_dir).remaining_energy_wh(row(**changes)) == pytest.approx(5.7024)


@pytest.mark.parametrize('pct', [0, 1])
def test_depleted_abstains_with_or_without_review(case_dir, pct):
    assert live(case_dir).remaining_energy_wh(row(pct)) is None
    (case_dir / bat1.REVIEW_NAME).unlink()
    assert live(case_dir).remaining_energy_wh(row(pct)) is None


def test_other_id_is_rejected(case_dir):
    assert live(case_dir)._bat1_soc_bound.for_row(row(id=1)) == 54
    assert live(case_dir).remaining_energy_wh(row(id=1)) is None


@pytest.mark.parametrize('change', [dict(decision='pending'), dict(scope='HIL'), dict(basis='MEASURED'),
                                    dict(soc_error_pct=3.01), dict(soc_error_pct=1), dict(soc_error_pct=True),
                                    dict(profile_id='other'), dict(patch_sha256=['0' * 64] * 2),
                                    dict(image_id='sha256:' + '0' * 64), dict(mass_note='omitted')])
def test_invalid_review_falls_back(case_dir, change):
    (case_dir / bat1.REVIEW_NAME).write_text(json.dumps(approval(**change)))
    evidence = live(case_dir)
    assert evidence._bat1_soc_bound is None
    assert evidence.remaining_energy_wh(row()) == pytest.approx(5.7024)


@pytest.mark.parametrize('args', [dict(active_profile=None), dict(active_profile='other'), dict(assumed_id='other'),
                                  dict(container={**CONTAINER, 'image_id': 'other'}),
                                  dict(container={**CONTAINER, 'image_id': None, 'image': bat1.IMAGE_ID})])
def test_needs_active_profile_and_inspected_image(case_dir, args):
    assert live(case_dir, **args).remaining_energy_wh(row()) == pytest.approx(5.7024)


def test_missing_and_duplicate_review_and_changed_local_inputs_fail_closed(case_dir, tmp_path):
    review_file = case_dir / bat1.REVIEW_NAME
    review_file.unlink()
    assert live(case_dir).remaining_energy_wh(row()) == pytest.approx(5.7024)
    review_file.write_text('{"decision":"pending",' + json.dumps(approval())[1:])
    assert live(case_dir)._bat1_soc_bound is None
    review_file.write_text(json.dumps(approval()))
    bad_root = tmp_path / 'bad-root'
    shutil.copytree(bat1.SOURCE_ROOT / 'simulation/px4/patches', bad_root / 'simulation/px4/patches')
    (bad_root / 'simulation/px4/patches' / bat1.PATCHES[0][0]).write_text('changed')
    assert live(case_dir, source_root=bad_root)._bat1_soc_bound is None
    (case_dir / 'profile.json').write_text('{}')
    assert live(case_dir)._bat1_soc_bound is None


def msg(name, ms, **fields):
    return dict(message_type=name, receive_monotonic_ns=ms * 1_000_000,
                _source_system=1, _source_component=1, **fields)


def trace_rows(*, radius=0.05, speed=0.2, height=71, low_pct=60, pose_ms=1200):
    return [msg('HOME_POSITION', 800, x=0, y=0), msg('HEARTBEAT', 900, base_mode=128),
            msg('BATTERY_STATUS', 1000, **row(61)),
            msg('EXTENDED_SYS_STATE', 1198, vtol_state=3, landed_state=2),
            msg('GLOBAL_POSITION_INT', pose_ms, time_boot_ms=pose_ms, relative_alt=height * 1000),
            msg('LOCAL_POSITION_NED', pose_ms, time_boot_ms=pose_ms, x=radius, y=0, vx=speed, vy=0, vz=0),
            msg('BATTERY_STATUS', 1222, **row(low_pct)), msg('BATTERY_STATUS', 1240, **row(low_pct))]


def run_trace(tmp_path, rows):
    trace = tmp_path / 'mavlink.jsonl'
    trace.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return preflight.replay_trace(trace, preflight.load_case()[0]['trigger'])


def test_natural_crossing_posts_one_return_intent_at_original_mavlink_time(tmp_path):
    result = run_trace(tmp_path, trace_rows())
    assert not result['nonmonotonic_bat1']
    assert result['crossing']['geometry_age_ms'] == 22
    assert result['crossing']['soc_error_pct'] == 54
    assert result['crossing']['line'] == 7
    assert result['crossing']['soc_pct'] == 60
    assert result['crossing']['battery_boot_ms'] == 1200
    assert result['crossing']['received_ns'] == 1_222_000_000
    assert result['crossing']['event'] == 'bat1_soc_crossing'
    assert result['crossing']['requested_action'] == {'action': 'return', 'params': {}}


@pytest.mark.parametrize(('changes', 'reason'), [({'radius': 9}, 'first_crossing_outside_entry_window'),
    ({'height': 73}, 'first_crossing_outside_entry_window'), ({'speed': 2}, 'first_crossing_outside_entry_window'),
    ({'low_pct': 1}, 'no_usable_energy'), ({'pose_ms': 700}, 'missing_or_stale_mavlink_join')])
def test_missed_first_crossing_does_not_rearm(tmp_path, changes, reason):
    rows = trace_rows(**changes)
    rows[7:7] = trace_rows()[4:6]
    crossing = run_trace(tmp_path, rows)['crossing']
    assert crossing['line'] == 7
    assert crossing['event'] is None
    assert crossing['reason'] == reason


def test_old_and_secondary_battery_packets_do_not_trigger(tmp_path):
    rows = trace_rows()
    rows[6:6] = [msg('BATTERY_STATUS', 1210, **row(id=1)), msg('BATTERY_STATUS', 1215, **row(current_battery=-1))]
    assert run_trace(tmp_path, rows)['crossing']['line'] == 9


def test_counter_regression_refuses_replay(tmp_path):
    rows = trace_rows()
    rows[6:6] = [msg('BATTERY_STATUS', 1210, **row(62))]
    assert run_trace(tmp_path, rows) == {'crossing': None, 'nonmonotonic_bat1': True}


def test_preflight_preserves_counter_budget_and_requires_independent_b_hi():
    case, profile = preflight.load_case()
    result = preflight.energy_table(profile, case['route'])
    assert case['dispatch'] is False
    assert result['required_native_wh'] == pytest.approx(53.4029444444)
    assert result['original_unreachable'] is None
    rows = {row['soc_pct']: row for row in result['rows']}
    assert rows[60]['reviewed_soc_wh'] == Fraction('55.1232')
    assert rows[62]['reviewed_soc_wh'] == Fraction('57.024')
    assert rows[65]['reviewed_soc_wh'] == Fraction('59.8752')
    assert all(row['execution_wh'] == 0 for row in rows.values())
