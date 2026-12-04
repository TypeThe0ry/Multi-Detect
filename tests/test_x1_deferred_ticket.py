"""Deferred retask ticket: executor-side guards (SITL-only, default off)."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from multidetect.autonomy import x1_contingency_executor as executor
from multidetect.autonomy import x1_request_wire, x1_visible_evidence
from multidetect.autonomy import x1_sitl_policy as scope
from test_x1_retask_cpu_decision import snapshot


def make(deferred=True, cpu=True):
    envelope = SimpleNamespace(_mission_first_policy=SimpleNamespace(profile_id=scope.RETASK_EVENT_PROFILE_ID),
                               veto=lambda *_a, **_k: None)
    return executor.X1ContingencyExecutor(
        SimpleNamespace(plan_version=1), SimpleNamespace(), SimpleNamespace(mission_id='mission'), envelope,
        claim_native=lambda: True, sitl_transport=True, session_wire_version=2,
        retask_cpu_decision=cpu, retask_deferred=deferred)


@pytest.fixture(autouse=True)
def package(monkeypatch):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)


def test_deferred_requires_retask_cpu_budget():
    with pytest.raises(ValueError):
        make(deferred=True, cpu=False)


def test_deferred_ticket_needs_profile_event_and_no_open_ticket():
    plain = make(deferred=False)
    with pytest.raises(ValueError):
        plain.open_request(snapshot(), run_id='t', ticket_kind='event', deferred=True, boundary_index=3)
    loop = make()
    with pytest.raises(ValueError):
        loop.open_request(snapshot(), run_id='t', ticket_kind='cadence', deferred=True, boundary_index=3)
    request = loop.open_request(snapshot(), run_id='t', ticket_kind='event', deferred=True, boundary_index=3)
    assert request['deadline_ms'] == 90990  # deferred tickets stay open to the boundary
    assert loop._ticket.deferred is True
    with pytest.raises(ValueError):
        loop.open_request(snapshot(), run_id='t', ticket_kind='event', deferred=True, boundary_index=3)


def test_default_ticket_is_not_deferred():
    loop = make()
    loop.open_request(snapshot(), run_id='t')
    assert loop._ticket.deferred is False


def frame(index, boundary, **kw):
    return executor.RuntimeFrame(7, 1000, 'mission', 1, 4, False, True, 'fw', 85, 20, True, {},
                                 active_motion_index=index, retask_boundary=boundary, **kw)


@pytest.mark.parametrize('action,deferred,index,boundary,expected', [
    ('retask', True, 3, True, None),
    ('retask', True, 2, True, 'visible_v2_live_binding_changed'),
    ('retask', True, 4, True, 'visible_v2_live_binding_changed'),
    ('retask', True, 3, False, 'visible_v2_live_binding_changed'),
    ('retask', False, 3, True, 'visible_v2_live_binding_changed'),
    ('return', True, 3, True, 'visible_v2_live_binding_changed'),
])
def test_visible_veto_deferred_binding(monkeypatch, action, deferred, index, boundary, expected):
    loop = make()
    loop.open_request(snapshot(), run_id='t', ticket_kind='event', deferred=deferred, boundary_index=3 if deferred else None)
    source = frame(2, False)
    ticket = replace(loop._ticket, visible_request_json='{}', source_frame=source)
    request = {'native_owner': None}
    monkeypatch.setattr(x1_request_wire, 'parse_x1_request', lambda _j: {'request': request})
    key = ('retask', 1)
    monkeypatch.setattr(x1_visible_evidence, 'select_v2',
                        lambda _r: SimpleNamespace(key=key, diagnoses={}, selection=SimpleNamespace(blocking_reasons={})))
    monkeypatch.setattr(x1_visible_evidence, 'submitted_v2_key', lambda *_a: key)
    d = SimpleNamespace(action=action, params={})
    assert loop._visible_veto(ticket, d, frame(index, boundary), None) == expected
