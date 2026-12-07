from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

from multidetect.autonomy.x1_contingency_replay import load_faults, replay_states
from multidetect.autonomy.x1_contingency_state import X1StateBuilder
from multidetect.sim_teacher.streams import MavlinkState
from multidetect.sim_teacher.x1_scenario import (
    MECHANISM, SUPPORTED, CollectorScenario, ScenarioTimeline, SitlScenarioTransport,
    _no_fly_centre, load_schedule,
)
from multidetect.sim_teacher.x1_sitl_fence import SitlFenceMission

SCHEDULE = Path(__file__).resolve().parents[1] / 'configs/simulation/x1-nofly-faults-v1.json'
PX4 = {'_source_system': 1, '_source_component': 1}


class FakePX4:
    srcSystem, srcComponent = 255, 190

    def __init__(self):
        self.calls = []
        self.params = {'GF_ACTION': 2}
        self.state = MavlinkState()
        self.item = None
        self.readback = {}
        self.bad_parameter = False
        self.busy = False
        self.reply_overrides = {}

    def raise_if_failed(self):
        pass

    def latest_control_state(self):
        return self.state

    def reply(self, name, **fields):
        self.state.messages[name] = {**PX4, 'target_system': 255, 'target_component': 190,
                                     'mission_type': 1, **fields, **self.reply_overrides.get(name, {})}
        self.state.received_monotonic_ns[name] = time.monotonic_ns()

    def command(self, executable, operation, *args):
        assert executable == SitlScenarioTransport.PARAM
        self.calls.append((operation, *args))
        if operation == 'show':
            return str(self.params[args[-1]])
        assert operation == 'set'
        if not self.bad_parameter:
            self.params[args[0]] = float(args[1])
        return ''

    def mission_request_list_send(self, system, component, mission_type):
        assert (system, component, mission_type) == (1, 1, 1)
        assert not self.busy
        self.busy = True
        self.calls.append(('list',))
        self.reply('MISSION_COUNT', count=int(self.item is not None))

    def mission_count_send(self, system, component, count, mission_type):
        assert (system, component, count, mission_type) == (1, 1, 1, 1)
        assert not self.busy
        self.calls.append(('upload_count',))
        self.reply('MISSION_REQUEST_INT', seq=0)

    def mission_item_int_send(self, system, component, seq, frame, command, current, autocontinue,
                              radius, p2, p3, p4, x, y, z, mission_type):
        assert (system, component, seq, frame, command, current, autocontinue, mission_type) == (1, 1, 0, 5, 5004, 0, 0, 1)
        self.item = {'seq': seq, 'frame': frame, 'command': command, 'param1': radius, 'x': x, 'y': y}
        self.calls.append(('upload_circle', x, y, radius))
        self.reply('MISSION_ACK', type=0)

    def mission_request_int_send(self, system, component, seq, mission_type):
        assert (system, component, seq, mission_type) == (1, 1, 0, 1) and self.busy
        self.calls.append(('read_item',))
        self.reply('MISSION_ITEM_INT', **(self.item | self.readback))

    def mission_ack_send(self, system, component, result, mission_type):
        assert (system, component, mission_type) == (1, 1, 1)
        self.busy = False
        self.calls.append(('gcs_ack', result))

    def mission_clear_all_send(self, system, component, mission_type):
        assert (system, component, mission_type) == (1, 1, 1) and not self.busy
        self.calls.append(('clear',))
        self.item = None
        self.reply('MISSION_ACK', type=0)


@pytest.fixture
def fault():
    return load_schedule(SCHEDULE, ('no_fly',))[0]


@pytest.fixture
def actuator():
    px4 = FakePX4()
    fence = SitlFenceMission(SimpleNamespace(mav=px4), px4, (1, 1), Lock())
    port = SitlScenarioTransport(px4.command, fence=fence, fence_centre=lambda values: (42.01501, -93.71002))
    return px4, port


def test_only_explicit_sitl_selection_and_old_kinds_unchanged(fault):
    with pytest.raises(ValueError, match='select no_fly explicitly'):
        load_schedule(SCHEDULE)
    with pytest.raises(ValueError, match='invalid fault parameters'):
        load_faults(SCHEDULE)
    with pytest.raises(ValueError, match='cannot be a replay overlay'):
        next(replay_states(SCHEDULE, mission_id='m', faults=(fault,)))
    assert fault.values == {'along_route_m': 90, 'radius_m': 35}
    assert SUPPORTED - {'no_fly'} == {
        'wind_step', 'battery_drop', 'link_loss', 'target_lost', 'target_found', 'terrain_conflict',
    }
    assert {k: MECHANISM[k] for k in SUPPORTED - {'no_fly'}} == {
        'wind_step': 'gazebo_wind_cmd', 'battery_drop': 'px4_battery_simulator',
        'link_loss': 'collector_gcs_heartbeat_gate', 'target_lost': 'target_observation_mask',
        'target_found': 'injected_target_detection', 'terrain_conflict': 'forward_dem_offset',
    }


@pytest.mark.parametrize('values', [
    {'radius_m': 0, 'along_route_m': 90}, {'radius_m': 35, 'along_route_m': -1},
    {'radius_m': 35, 'centre_ne': [True, 0]}, {'radius_m': 35, 'centre_ne': [0]},
    {'radius_m': 35, 'centre_ne': [0, 0], 'along_route_m': 90}, {'radius_m': 35},
])
def test_schedule_rejects_invalid_geometry(tmp_path, values):
    path = tmp_path / 'schedule.json'
    doc = json.loads(SCHEDULE.read_bytes())
    doc['faults'][0]['values'] = values
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='no_fly'):
        load_schedule(path, ('no_fly',))


def test_find_centre_on_remaining_route():
    points = [(0, 0), (0, 40), (60, 40)]
    assert _no_fly_centre({'along_route_m': 90}, points) == (50, 40)
    assert _no_fly_centre({'centre_ne': [11, 40]}, points) == (11, 40)
    with pytest.raises(RuntimeError, match='remaining route'):
        _no_fly_centre({'centre_ne': [11, 0]}, points)
    with pytest.raises(RuntimeError, match='remaining route'):
        _no_fly_centre({'along_route_m': 101}, points)


def test_apply_restore_timeline_and_readbacks(actuator, fault):
    px4, port = actuator
    marks, clocks = [], [1000]
    port.prepare((fault,))
    timeline = ScenarioTimeline((fault,), lambda: clocks[0], port, marks.append, origin_ms=1000)
    clocks[0] += fault.at_ms - 1
    timeline.tick()
    assert px4.calls == [('list',), ('gcs_ack', 0), ('show', '-q', 'GF_ACTION')]
    clocks[0] += 1
    timeline.tick()
    assert px4.calls[3:] == [
        ('list',), ('gcs_ack', 0), ('set', 'GF_ACTION', '3'), ('show', '-q', 'GF_ACTION'),
        ('upload_count',), ('upload_circle', 420150100, -937100200, 35), ('list',), ('read_item',), ('gcs_ack', 0),
    ]
    injected = marks[0]
    assert injected['message_type'] == 'scenario_injected'
    assert injected['applied']['readback'] == 'parameters'
    assert injected['applied']['fence_verified'] is True
    assert 0 < injected['fence_sent_ns'] <= injected['receive_monotonic_ns']
    clocks[0] = 1000 + fault.end_ms
    timeline.tick()
    assert px4.calls[-5:] == [('clear',), ('list',), ('gcs_ack', 0), ('set', 'GF_ACTION', '2'), ('show', '-q', 'GF_ACTION')]
    assert px4.item is None and px4.params == {'GF_ACTION': 2}
    assert marks[-1]['message_type'] == 'scenario_restored'
    timeline.close(completed=True)


def test_prepare_and_apply_refuse_to_replace_preexisting_fence(actuator, fault):
    px4, port = actuator
    px4.item = {'command': 5003}
    with pytest.raises(RuntimeError, match='fence readback count mismatch'):
        port.prepare((fault,))
    px4.item = None
    port.prepare((fault,))
    px4.item = {'command': 5003}
    with pytest.raises(RuntimeError, match='fence readback count mismatch'):
        port.apply(fault)
    assert port.restore(fault) == {}
    assert px4.item == {'command': 5003}
    assert not any(call[0] in {'upload_count', 'clear', 'set'} for call in px4.calls)


@pytest.mark.parametrize('overrides', [{'x': 0}, {'param1': 99}, {'command': 5003}])
def test_bad_fence_readback_raises_and_exit_cleans_up(actuator, fault, overrides):
    px4, port = actuator
    port.prepare((fault,))
    px4.readback = overrides
    clocks, marks = [0], []
    timeline = ScenarioTimeline((fault,), lambda: clocks[0], port, marks.append, origin_ms=0)
    clocks[0] = fault.at_ms
    with pytest.raises(RuntimeError, match='fence readback item mismatch'):
        timeline.tick()
    assert [mark['message_type'] for mark in marks] == ['scenario_error']
    timeline.close()
    assert px4.item is None and px4.params == {'GF_ACTION': 2}
    assert marks[-1]['reason'] == 'episode_exit'


def test_bad_parameter_readback_raises_before_upload(actuator, fault):
    px4, port = actuator
    port.prepare((fault,))
    px4.bad_parameter = True
    with pytest.raises(RuntimeError, match='parameter readback mismatch for GF_ACTION'):
        port.apply(fault)
    assert not any(call[0] == 'upload_count' for call in px4.calls)
    port.restore(fault)


@pytest.mark.parametrize('bad', [{'mission_type': 0}, {'_source_component': 13}, {'target_system': 77}])
def test_readback_rejects_other_mission_type_and_peers(monkeypatch, actuator, fault, bad):
    px4, port = actuator
    px4.reply_overrides = {'MISSION_COUNT': bad}
    now = iter((0, 1, 3))
    monkeypatch.setattr('multidetect.sim_teacher.x1_sitl_fence.time.monotonic', lambda: next(now))
    monkeypatch.setattr('multidetect.sim_teacher.x1_sitl_fence.time.sleep', lambda _: None)
    with pytest.raises(RuntimeError, match='timed out: MISSION_COUNT'):
        port.prepare((fault,))


@pytest.mark.parametrize('name, fields', [
    ('FENCE_STATUS', {'breach_status': 1, 'breach_type': 3, 'breach_count': 1}),
    ('STATUSTEXT', {'text': 'Geofence: approaching or outside geofence'}),
])
def test_tick_observes_only_fresh_px4_evidence(fault, name, fields):
    px4, rows = FakePX4(), []
    scenario = CollectorScenario((fault,), clearance=lambda *_: None)
    scenario.reader, scenario.target_peer, scenario.record = px4, (1, 1), rows.append
    scenario.transport = SitlScenarioTransport(px4.command)
    scenario.worker.timeline = SimpleNamespace(origin=1000)
    clk = [1000 + fault.at_ms]
    scenario.clock = lambda: clk[0]
    scenario.markers = deque()
    before = time.monotonic_ns()
    scenario.markers.append({'fault_index': 0, 'fence_sent_ns': before, 'receive_monotonic_ns': before + 5})
    scenario.tick(0, None)
    assert rows == []  # Schedule and successful upload are not observations.

    px4.state.messages[name] = {**fields, **PX4}
    px4.state.received_monotonic_ns[name] = before - 1
    px4.reply('HEARTBEAT', custom_mode=(4 << 16) | (5 << 24))
    clk[0] += 1
    scenario.tick(0, None)
    assert rows == []  # Stale breach + real but unattributed RTL still is not a witness.

    px4.reply(name, **{**fields, '_source_component': 42})
    clk[0] += 1
    scenario.tick(0, None)
    assert rows == []

    px4.reply(name, **fields)
    clk[0] += 1
    scenario.tick(0, None)
    scenario.tick(0, None)
    assert len(rows) == 1
    assert (rows[0]['message_type'], rows[0]['fault'], rows[0]['source']) == ('scenario_observed', 'no_fly', 'mavlink')
    assert rows[0]['observed_value'] == {'message_type': name, **fields, 'custom_mode': (4 << 16) | (5 << 24)}
    builder = X1StateBuilder()
    with pytest.raises(ValueError, match='unknown event kind or source'):
        builder.event(0, 'no_fly', source='fault')
    builder.event(0, 'no_fly', source=rows[0]['source'])
    assert builder.snapshot(0, mission_id='m', revision=1)['events'][0]['type'] == 'no_fly'


def test_explicit_centre_loads_and_uses_live_position_and_command_cursor(tmp_path, monkeypatch):
    path = tmp_path / 'explicit.json'
    doc = json.loads(SCHEDULE.read_bytes())
    doc['faults'][0]['values'] = {'centre_ne': [200, 75], 'radius_m': 25}
    path.write_text(json.dumps(doc))
    faults = load_schedule(path, ('no_fly',))
    assert faults[0].values == {'centre_ne': [200, 75], 'radius_m': 25}
    terrain = SimpleNamespace(local_from_wgs84=lambda *_: (200, 60))
    steps = [SimpleNamespace(command=None), *(SimpleNamespace(command=SimpleNamespace(
        kind='reposition', target_ned=point)) for point in [(0, 10, -40), (100, 75, -40)])]
    scenario = CollectorScenario(faults, clearance=lambda *_: None, terrain=terrain,
                                 fence_steps=steps, fence_home_ne=(100, 0))
    scenario.step = 1  # The command-less takeoff is not part of the route cursor.
    px4 = FakePX4()
    scenario.reader, scenario.target_peer = px4, (1, 1)
    px4.reply('GLOBAL_POSITION_INT', lat=420150000, lon=-937100000, alt=318000)

    def project(dem, ne):
        assert dem is terrain
        return ne

    monkeypatch.setattr('multidetect.sim_teacher.x1_position_truth.dem_to_wgs84', project)
    assert scenario._fence_centre(faults[0].values) == (200, 75)
    assert scenario._fence_centre({'along_route_m': 8}) == (200, 68)
    px4.state.received_monotonic_ns['GLOBAL_POSITION_INT'] = 0
    with pytest.raises(RuntimeError, match='fresh PX4 position'):
        scenario._fence_centre(faults[0].values)
