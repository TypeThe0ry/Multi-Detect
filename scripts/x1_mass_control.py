#!/usr/bin/env python3
"""CPU generator for the delta tailsitter's opt-in SITL mass overlay."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
GAZEBO = ROOT / 'simulation/gazebo'
BASE = GAZEBO / 'models/delta_tailsitter/model.sdf'
WRAPPER = GAZEBO / 'models/delta_tailsitter_gimbal_cam/model.sdf'
SEG = GAZEBO / 'model-overlays/delta_tailsitter_gimbal_cam_seg/model.sdf'
ENV = 'MULTIDETECT_X1_MASS_KG'
MASS = {'3.72': 3.72, '3.37': 3.37}
GRAVITY = 9.80665
# PX4 53afcc82 uses PX4-gazebo-models gitlink a15af9628536914ff7201c992fce5e3cb5d70db9.
AIRSPEED_SHA = '8e39836e6e9f749497bf2d98a0bc3f2bf583c2b0fe56078c99ea275bf8b1d7a6'
AIRSPEED_MASS = 0.015
INERTIA = ('ixx', 'iyy', 'izz', 'ixy', 'ixz', 'iyz')


def _pose(element: ET.Element | None) -> tuple[float, ...]:
    values = tuple(map(float, element.text.split())) if element is not None else (0.,) * 6
    if len(values) != 6 or not all(map(math.isfinite, values)):
        raise ValueError('invalid SDF pose')
    return values


def _model(data: bytes) -> ET.Element:
    root = ET.fromstring(data)
    models = root.findall('model')
    if root.tag != 'sdf' or len(models) != 1:
        raise ValueError('expected one SDF model')
    return models[0]


def _mass_points(base: ET.Element, wrapper: ET.Element) -> dict[str, tuple[float, tuple[float, ...]]]:
    if [i.findtext('uri') for i in base.findall('include')] != ['model://airspeed']:
        raise ValueError('unexpected base include dependencies')
    if [i.findtext('uri') for i in wrapper.findall('include')] != ['model://delta_tailsitter']:
        raise ValueError('unexpected gimbal include dependencies')
    points = {}
    frames = {}
    for link in base.findall('link') + wrapper.findall('link'):
        name = link.attrib['name']
        inertial = link.find('inertial')
        pose = link.find('pose')
        link_pose = _pose(pose)
        com_pose = _pose(inertial.find('pose'))
        mass = float(inertial.findtext('mass'))
        parent = pose.get('relative_to') if pose is not None else None
        if name in points or (parent and parent not in frames) or any(link_pose[3:] + com_pose[3:]):
            raise ValueError(f'unsupported neutral-pose mass frame: {name}')
        if not math.isfinite(mass) or mass <= 0:
            raise ValueError(f'invalid mass: {name}')
        origin = frames.get(parent, (0.,) * 3)
        frames[name] = tuple(x + y for x, y in zip(origin, link_pose[:3]))
        points[name] = mass, tuple(x + y for x, y in zip(frames[name], com_pose[:3]))
    airspeed_pose = base.find('include/pose')
    if airspeed_pose is None or airspeed_pose.get('relative_to') != 'base_link':
        raise ValueError('unexpected airspeed frame')
    # Pinned airspeed_link has zero inertial offset, so its rotation does not affect the point.
    points['airspeed_link'] = AIRSPEED_MASS, _pose(airspeed_pose)[:3]
    return points


def _cg(points):
    total = math.fsum(m for m, _ in points.values())
    return tuple(math.fsum(m * p[i] for m, p in points.values()) / total for i in range(3))


def _positive_inertia(tensor: tuple[float, ...]) -> None:
    # Positive definite inertia and its corresponding centroidal second-moment tensor.
    a, b, c, d, e, f = tensor
    for x, y, z, u, v, w in (
        tensor, ((b + c - a) / 2, (c + a - b) / 2, (a + b - c) / 2, -d, -e, -f)
    ):
        if not (all(map(math.isfinite, tensor)) and x > 0 and x*y-u*u > 0
                and x*y*z + 2*u*v*w - x*w*w - y*v*v - z*u*u > 0):
            raise ValueError('nonphysical inertia tensor')


def propulsion(base: ET.Element, mass: float) -> dict[str, float]:
    plugins = base.findall("plugin[@name='gz::sim::systems::MulticopterMotorModel']")
    props = {(float(p.findtext('motorConstant')), float(p.findtext('maxRotVelocity'))) for p in plugins}
    if len(plugins) != 4 or len(props) != 1 or any(p.findtext('motorType') != 'velocity' for p in plugins):
        raise ValueError('expected four identical velocity-controlled motors')
    k, max_rad_s = props.pop()
    if not all(math.isfinite(v) and v > 0 for v in (k, max_rad_s, mass)):
        raise ValueError('invalid propulsion input')
    max_n = len(plugins) * k * max_rad_s**2
    hover_thrust = mass * GRAVITY / max_n
    hover_rad_s = max_rad_s * math.sqrt(hover_thrust)
    from_airframe = (ROOT / 'simulation/px4/airframes/4050_gz_delta_tailsitter').read_text()
    for name, value in [('THR_MDL_FAC', 1), *[(f'SIM_GZ_EC_MAX{i}', max_rad_s) for i in range(1, 5)],
                        *[(f'SIM_GZ_EC_MIN{i}', 0) for i in range(1, 5)]]:
        setting = re.findall(rf'^param set-default {name} (\S+)\s*$', from_airframe, re.M)
        if len(setting) != 1 or float(setting[0]) != value:
            raise ValueError(f'PX4 mapping differs for {name}')
    return {'mass_kg': mass, 'max_thrust_N': max_n, 'thrust_weight': 1 / hover_thrust,
            'rotor_hover_rad_s': hover_rad_s, 'rotor_hover_rpm': hover_rad_s*60/(2*math.pi),
            'max_rad_s': max_rad_s, 'hover_thrust_normalized': hover_thrust}


def build(source: bytes, wrapper_source: bytes, kg: str | None) -> tuple[bytes, dict]:
    base, wrapper = _model(source), _model(wrapper_source)
    if base.get('name') != 'delta_tailsitter' or wrapper.get('name') != 'delta_tailsitter_gimbal_cam':
        raise ValueError('wrong model for X1 mass control')
    points = _mass_points(base, wrapper)
    baseline_mass = math.fsum(m for m, _ in points.values())
    cg = _cg(points)
    body_mass, body_cg = points['base_link']
    if kg is None:
        return source, {'selected': 'default', 'base_link_mass_kg': body_mass, 'cg_flu_m': cg,
                        **propulsion(base, baseline_mass)}
    target = MASS[kg]
    new_body = target - math.fsum(m for name, (m, _) in points.items() if name != 'base_link')
    new_body_cg = tuple(x + (new_body-body_mass)/new_body * (c-x) for x, c in zip(body_cg, cg))
    block = base.find("link[@name='base_link']/inertial")
    old_tensor = tuple(float(block.findtext('inertia/' + field)) for field in INERTIA)
    _positive_inertia(old_tensor)
    new_tensor = tuple(i * new_body/body_mass for i in old_tensor)
    _positive_inertia(new_tensor)
    matches = list(re.finditer(rb'<link name="base_link">\s*<inertial>.*?</inertial>', source, re.S))
    if len(matches) != 1:
        raise ValueError('base_link inertial block not unique')
    match = matches[0]
    updated = match.group()
    numerics = dict(zip(INERTIA, new_tensor))
    replacements = {'pose': ' '.join(format(x, '.15g') for x in (*new_body_cg, 0, 0, 0)),
                    'mass': format(new_body, '.15g'),
                    **{tag: format(value, '.15g') for tag, value in numerics.items()}}
    for tag, value in replacements.items():
        updated, count = re.subn(fr'<{tag}>[^<]+</{tag}>'.encode(), f'<{tag}>{value}</{tag}>'.encode(), updated)
        if count != 1:
            raise ValueError(f'inertial field {tag} not unique')
    result = source[:match.start()] + updated + source[match.end():]
    new_model = _model(result)
    new_points = _mass_points(new_model, wrapper)
    if not math.isclose(math.fsum(m for m, _ in new_points.values()), target, abs_tol=1e-12):
        raise ValueError('generated mass differs from target')
    if math.dist(_cg(new_points), cg) > 1e-12:
        raise ValueError('generated neutral-pose CG differs from baseline')
    _positive_inertia(tuple(float(new_model.findtext(f"link[@name='base_link']/inertial/inertia/{k}"))
                            for k in INERTIA))
    perf = propulsion(new_model, target)
    if perf['thrust_weight'] <= 1:
        raise ValueError('target cannot sustain static hover')
    return result, {'selected': kg, 'baseline_mass_kg': baseline_mass, 'base_link_mass_kg': new_body,
                    'cg_flu_m': cg, 'base_link_cg_flu_m': new_body_cg, 'base_link_inertia_kg_m2': numerics,
                    'px4_param': {'MPC_THR_HOVER': round(perf['hover_thrust_normalized'], 6)}, **perf}


def write_overlay(source: Path, wrapper: Path, kg: str, output: Path) -> dict:
    data, wrapper_data = source.read_bytes(), wrapper.read_bytes()
    sdf, summary = build(data, wrapper_data, kg)
    settings = ''.join(f'PX4_PARAM_{k}={v:.6f}\n' for k, v in summary['px4_param'].items())
    summary.update({'source_sha256': sha256(data).hexdigest(), 'wrapper_sha256': sha256(wrapper_data).hexdigest(),
                    'sdf_sha256': sha256(sdf).hexdigest(), 'airspeed_sha256': AIRSPEED_SHA})
    files = {'model.sdf': sdf, 'airframe.env': settings.encode('ascii'),
             'profile.json': (json.dumps(summary, indent=2) + '\n').encode('utf-8')}
    output.parent.mkdir(parents=True, exist_ok=True)
    if not output.exists():
        with TemporaryDirectory(prefix='.mass-overlay-', dir=output.parent) as temp:
            staged = Path(temp) / 'overlay'
            staged.mkdir()
            for name, content in files.items():
                (staged / name).write_bytes(content)
            try:
                os.rename(staged, output)
            except OSError:
                if not output.is_dir():
                    raise
    for name, content in files.items():
        if (output / name).read_bytes() != content:
            raise ValueError(f'existing overlay differs: {output / name}')
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=BASE)
    parser.add_argument('--segmentation', action='store_true')
    parser.add_argument('--kg', choices=MASS)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    wrapper = SEG if args.segmentation else WRAPPER
    if (args.kg is None) != (args.out is None):
        parser.error('--kg and --out must be specified together')
    result = write_overlay(args.source, wrapper, args.kg, args.out) if args.kg else build(
        args.source.read_bytes(), wrapper.read_bytes(), None)[1]
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
