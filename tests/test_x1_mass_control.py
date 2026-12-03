from pathlib import Path
from types import SimpleNamespace
import math
import xml.etree.ElementTree as ET

import pytest

from scripts import x1_mass_control as model

from scripts.run_x1_mass_control import BASE_TARGET, MODEL_ROOT, apply_overlay, selected_mass
from scripts.x1_mass_power_replay import factors, integrated


def test_default_is_identical():
    source = model.BASE.read_bytes()
    output, summary = model.build(source, model.WRAPPER.read_bytes(), None)
    assert output == source
    assert summary['mass_kg'] == pytest.approx(2.944)
    assert summary['rotor_hover_rad_s'] == pytest.approx(734.234, abs=.001)
    assert selected_mass({}) is None
    assert selected_mass({model.ENV: ''}) is None
    with pytest.raises(ValueError):
        selected_mass({model.ENV: '3.7'})


@pytest.mark.parametrize('kg,wrapper,base_mass', [
    ('3.72', model.WRAPPER, 3.613), ('3.37', model.WRAPPER, 3.263),
    ('3.72', model.SEG, 3.612), ('3.37', model.SEG, 3.262),
])
def test_mass_cg_inertia_and_isolation(kg, wrapper, base_mass):
    source, wrapping = model.BASE.read_bytes(), wrapper.read_bytes()
    output, result = model.build(source, wrapping, kg)
    baseline = model.build(source, wrapping, None)[1]
    assert result['mass_kg'] == float(kg)
    assert result['base_link_mass_kg'] == pytest.approx(base_mass)
    assert result['cg_flu_m'] == pytest.approx(baseline['cg_flu_m'])
    assert result['thrust_weight'] > 1
    assert result['rotor_hover_rad_s'] < result['max_rad_s'] == 1100
    assert result['hover_thrust_normalized'] == pytest.approx(float(kg) * model.GRAVITY / 64.8)
    parsed_old, parsed_new = map(ET.fromstring, (source, output))
    for tree in (parsed_old, parsed_new):
        link = tree.find("model/link[@name='base_link']")
        assert link is not None
        link.remove(link.find('inertial'))
    assert ET.tostring(parsed_new) == ET.tostring(parsed_old)


def test_reject_unexpected_model_sensor_or_inertia():
    source, wrapper = model.BASE.read_bytes(), model.WRAPPER.read_bytes()
    with pytest.raises(ValueError, match='include'):
        model.build(source.replace(b'model://airspeed', b'model://other'), wrapper, '3.72')
    with pytest.raises(ValueError, match='inertia'):
        model.build(source.replace(b'<iyy>0.091848111343</iyy>', b'<iyy>0</iyy>'), wrapper, '3.72')
    with pytest.raises(ValueError, match='mapping'):
        model.build(source.replace(b'<maxRotVelocity>1100', b'<maxRotVelocity>1000'), wrapper, '3.72')


@pytest.mark.parametrize('use_staged', [False, True])
def test_readonly_per_job_launch_overlay(tmp_path: Path, use_staged: bool):
    command = ['docker', 'run', '--mount', f'type=bind,source={model.GAZEBO / "models"},target={MODEL_ROOT},readonly']
    if use_staged:
        source = tmp_path / 'existing.sdf'
        source.write_bytes(model.BASE.read_bytes().replace(b'body_collision', b'test_collision'))
        command += ['--mount', f'type=bind,source={source},target={BASE_TARGET},readonly']
    command += ['--entrypoint', '/bin/sh', '--env', 'PX4_SYS_AUTOSTART=4051', '--env',
                'PX4_SIM_MODEL=gz_delta_tailsitter_gimbal_cam', 'sha256:test', '-c', 'exec px4']
    plan = SimpleNamespace(airframe='delta_tailsitter_gimbal_cam', attach_container=None,
                           rtf_overlay_root=None, wind_vehicle_overlay=False, segmentation=False, out=tmp_path)
    launch = apply_overlay(command, plan=plan, name='job', kg='3.72')
    assert launch == apply_overlay(command, plan=plan, name='job', kg='3.72')
    assert launch[-3] == 'sha256:test'
    assert launch.count('PX4_PARAM_MPC_THR_HOVER=0.562974') == 1
    assert sum(BASE_TARGET in token for token in launch) == 1
    assert model.AIRSPEED_SHA in launch[-1] and launch[-1].endswith('exec px4')
    output = tmp_path / 'jobs/job/mass-3.72/model.sdf'
    assert (b'test_collision' in output.read_bytes()) is use_staged
    if use_staged:
        assert b'<mass>2.837</mass>' in source.read_bytes()
    output.write_bytes(b'tampered')
    with pytest.raises(ValueError, match='existing overlay differs'):
        apply_overlay(command, plan=plan, name='job', kg='3.72')
    plan.attach_container = 'another'
    with pytest.raises(ValueError, match='managed'):
        apply_overlay(command, plan=plan, name='job', kg='3.72')


def test_power_projection_math():
    assert integrated([0, 1, 2], [0, 2, 4], .5, 1.5) == pytest.approx(2.)
    for mass in model.MASS.values():
        outputs = factors(2.944, mass, 0, .4)
        assert outputs['hover'] == pytest.approx(outputs['climb'])
        assert outputs['climb'] > factors(2.944, mass, 3, .4)['climb']
        assert math.isclose(factors(2.944, mass, 3, 0)['cruise'], 1)
