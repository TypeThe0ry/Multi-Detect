#!/usr/bin/env python3
"""Select a SITL mass overlay, then use the existing X1 episode collector."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import sys
from collections.abc import Mapping
from typing import Any

if __package__:
    from .x1_mass_control import AIRSPEED_SHA, BASE, ENV, MASS, SEG, WRAPPER, write_overlay
else:
    from x1_mass_control import AIRSPEED_SHA, BASE, ENV, MASS, SEG, WRAPPER, write_overlay

MODEL_ROOT = '/opt/multidetect-gazebo-models'
BASE_TARGET = f'{MODEL_ROOT}/delta_tailsitter/model.sdf'
AIRSPEED_IMAGE = '/opt/px4-gazebo/share/gz/models/airspeed/model.sdf'
HOVER = 'PX4_PARAM_MPC_THR_HOVER='


def selected_mass(environ: Mapping[str, str]) -> str | None:
    value = environ.get(ENV, '')
    if value and value not in MASS:
        raise ValueError(f'{ENV} must be empty, 3.72 or 3.37')
    return value or None


def _mounts(command: list[str]):
    for index, token in enumerate(command[:-1]):
        if token == '--mount':
            options = dict(piece.split('=', 1) for piece in command[index+1].split(',') if '=' in piece)
            if options.get('type') == 'bind':
                yield index+1, Path(options['source']), options['target']


def apply_overlay(command: list[str], *, name: str, plan: Any, kg: str) -> list[str]:
    if (plan.airframe != 'delta_tailsitter_gimbal_cam' or plan.attach_container
            or plan.rtf_overlay_root or plan.wind_vehicle_overlay):
        raise ValueError('mass control requires the managed delta_tailsitter_gimbal_cam collector')
    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) is None:
        raise ValueError('invalid collector job name')
    if (command[-2] != '-c' or '--entrypoint' not in command
            or 'PX4_SIM_MODEL=gz_delta_tailsitter_gimbal_cam' not in command
            or 'PX4_SYS_AUTOSTART=4051' not in command
            or any(token.startswith(HOVER) for token in command)):
        raise ValueError('unexpected PX4 launch plan')
    mounts = list(_mounts(command))
    root = [(idx, host) for idx, host, dest in mounts if dest == MODEL_ROOT]
    staged = [(idx, host) for idx, host, dest in mounts if dest == BASE_TARGET]
    if len(root) != 1 or len(staged) > 1:
        raise ValueError('unexpected set of model mounts')
    wrapper_target = f'{MODEL_ROOT}/{WRAPPER.parent.name}'
    wrapper_mounts = [host for _, host, dest in mounts if dest == wrapper_target]
    if wrapper_mounts != ([SEG.parent.resolve()] if plan.segmentation else []):
        raise ValueError('unexpected gimbal wrapper mount')
    for _, host, dest in mounts:
        if dest.endswith(('/airspeed/model.sdf', '/airspeed')):
            raise ValueError('airspeed include is overridden')
        if host.is_dir() and ((host / 'airspeed/model.sdf').is_file()
                              or (dest != MODEL_ROOT and (host / 'delta_tailsitter/model.sdf').is_file())):
            raise ValueError(f'model mount shadows mass-bearing includes: {dest}')
    source = staged[0][1] if staged else root[0][1] / BASE.parent.name / BASE.name
    wrapper = SEG if plan.segmentation else WRAPPER
    if not plan.segmentation:
        wrapper = root[0][1] / WRAPPER.parent.name / WRAPPER.name
    overlay_dir = (Path(plan.out) / 'jobs' / name / f'mass-{kg}').resolve()
    if ',' in str(overlay_dir):
        raise ValueError('output path contains a Docker mount delimiter')
    summary = write_overlay(source, wrapper, kg, overlay_dir)
    mount = f'type=bind,source={overlay_dir}/model.sdf,target={BASE_TARGET},readonly'
    result = command.copy()
    if staged:
        result[staged[0][0]] = mount
    else:
        result[root[0][0]+1:root[0][0]+1] = ['--mount', mount]
    assignment, = (overlay_dir / 'airframe.env').read_text(encoding='ascii').splitlines()
    result[-3:-3] = ['--env', assignment]
    flags = [f'x1.mass_kg={kg}', f'x1.model_sdf_sha256={summary["sdf_sha256"]}']
    for label in flags:
        at = result.index('run') + 1
        result[at:at] = ['--label', label]
    # Check the sensor dependency from PX4's actual image before starting it.
    # Gazebo/PX4 still see stock model names, including scoped camera and MAVLink names.
    digest_line = shlex.quote(f'{AIRSPEED_SHA}  {AIRSPEED_IMAGE}')
    result[-1] = f"printf '%s\\n' {digest_line} | sha256sum -c - || exit 78; " + result[-1]
    return result


def main(argv: list[str] | None = None) -> int:
    from collect_sim_teacher_episodes import main as collector_main
    import collect_sim_teacher_episodes as collector

    arguments = sys.argv[1:] if argv is None else argv
    try:
        kg = selected_mass(os.environ)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if kg is None:
        return collector_main(arguments)
    args = collector.build_parser().parse_args(arguments)
    if args.long_range_profile or args.attach_container or args.airframe != 'delta_tailsitter_gimbal_cam':
        raise SystemExit('mass control requires the managed delta_tailsitter_gimbal_cam collector')
    original = collector.docker_command

    def configured(plan, *, name=None):
        job = name or f'{plan.container_prefix}-preview'
        return apply_overlay(original(plan, name=name), name=job, plan=plan, kg=kg)

    collector.docker_command = configured
    try:
        return collector_main(arguments)
    finally:
        collector.docker_command = original


if __name__ == '__main__':
    raise SystemExit(main())
