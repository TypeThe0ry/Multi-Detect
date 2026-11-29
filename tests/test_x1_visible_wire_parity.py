# ruff: noqa: F811 -- pytest resolves imported fixtures by name.
"""CPU-only same-ticket admission and readback correlation vectors."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip('tokenizers')

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_contingency_executor import RuntimeFrame
from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, render_x1_request
from multidetect.sim_teacher.x1_native_handoff import AUTO_RTL, MAV_CMD_NAV_RETURN_TO_LAUNCH
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
from scripts import x1_wire_parity as parity
from test_x1_contingency import good_proof
from test_x1_mission_first_executor import inputs, issued  # noqa: F401


@pytest.fixture
def same_frame(issued):
    package, profile, capability = issued
    loop = DecisionTick(package, profile, SimpleNamespace(x1_wire_version=2), None, lambda _: None,
                        run_id='parity', plan_digest='a' * 64, mission_first_policy=capability,
                        mission_first_event=lambda _: True, visible_wire=True, sitl_transport=True)
    yield loop, package
    loop.pool.shutdown()


@pytest.mark.parametrize('condition,expected', [
    ('exact', 'match'), ('abstention', 'match'), ('mismatch', 'mismatch'), ('missing', 'unverified'),
    ('decision_or_frame_stale', 'match'), ('visible_v2_live_binding_changed', 'match'),
    ('cadence_step_changed', 'match'), ('edited_wire', 'unverified'),
])
def test_same_frame_executor_and_trace(same_frame, condition, expected):
    loop, package = same_frame
    request = loop.executor.open_request(
        dict(schema='x1.contingency.state.v1', mission_id=package.mission_id, revision=1,
             t_ms=1000, latest_event_id=4, telemetry={}, events=[dict(id=4, t_ms=900)]),
        run_id='parity', ticket_kind='cadence', remaining_plan_sha256='a' * 64)
    frame = RuntimeFrame(7, 1000, package.mission_id, 1, request['event_id'], False, True, 'fw',
                         50, 15, True, {}, active_motion_index=1)
    facts = (VisibleTicketFacts() if condition == 'abstention' else VisibleTicketFacts(
        b=(50, 55), c=(1, 10, 1, 12, 15), f=3, h=(), p=(32, 34), q=(1, 0)))
    rendered = render_x1_request(task='survey', base_request=request, wire=facts)
    req = rendered.request
    loop.executor.bind_visible_request(rendered.user_content, frame)
    ticket = loop.executor._ticket

    def proof(decision, source):
        assert source is frame
        if condition == 'mismatch':
            return None
        return replace(good_proof(source.frame_id, decision.digest), basis='ASSUMED_SIM')

    audit = loop.executor.preview_visible_admission(req, build_proof=proof)
    assert loop.executor._ticket is ticket and loop.executor.native_owner is None
    ref = {'request_id': req['request_id']}
    trace = [{**ref, 'kind': 'wire_v2_source', 'request_sha256': canonical_sha256(req), **audit}]
    if condition == 'missing':
        trace.clear()
    for index in (0, 1):
        wire = {**req, 'perception': {'call_index': index, 'results': []}}
        if index and condition == 'edited_wire':
            wire = {**wire, 'recovery': {**wire['recovery'], 'b': [49, 55]}}
        content = render_x1_request(task='survey', base_request=wire).user_content
        trace.append({**ref, 'kind': 'turn_sent', 'call_index': index, 'request': {'ignore': True},
                      'body_json': json.dumps({'messages': [{'role': 'user', 'content': content}]})})
    receipt_reason = condition
    if condition == 'decision_or_frame_stale':
        admission = loop.executor.apply(json.dumps(parity.policy(req)), frame, now_ms=req['deadline_ms'] + 1,
                                        build_proof=proof)
        receipt_reason = admission.reason
    elif condition == 'visible_v2_live_binding_changed':
        live_frame = replace(frame, installed_plan_sha256='b' * 64)
        admission = loop.executor.apply(json.dumps(parity.policy(req)), live_frame, now_ms=1000, build_proof=proof)
        receipt_reason = admission.reason
    assert receipt_reason == condition
    trace.append({**ref, 'kind': 'receipt', 'status': 'rejected', 'reason': receipt_reason})
    report = parity.parity_report(trace)
    assert report['rows'][0]['status'] == expected, json.dumps(report['rows'])
    assert report['passed'] is (expected == 'match')
    assert report['live_vetoes'] == int(condition in parity.LIVE_VETO)


@pytest.mark.parametrize('change,confirmed', [
    ('none', True), ('missing_ack', False), ('missing_readback', False), ('old_readback', False),
    ('same_mode', False), ('duplicate', False), ('wrong_command', False),
])
def test_positive_requires_exact_native_chain(change, confirmed):
    expected_mode = list(AUTO_RTL)
    send = dict(action='return', command=MAV_CMD_NAV_RETURN_TO_LAUNCH, sent_monotonic_ns=11,
                ack_monotonic_ns=12, ack_result=0, mode_before=[4, 4], expected_mode=expected_mode)
    receipt = dict(kind='receipt', request_id='t:1', action='return', status='accepted_unconfirmed',
                   native_commands=[send])
    readback = dict(send, status='confirmed', reason='mode_observed', readback_monotonic_ns=13,
                    observed_mode=expected_mode)
    trace, handoffs = [receipt], [readback]
    if change == 'missing_ack':
        send['ack_result'] = None
    elif change == 'missing_readback':
        handoffs.clear()
    elif change == 'old_readback':
        readback['readback_monotonic_ns'] = 10
    elif change == 'same_mode':
        send['mode_before'] = expected_mode
    elif change == 'duplicate':
        trace.append(dict(receipt, request_id='t:2'))
    elif change == 'wrong_command':
        readback['command'] = 999
    assert all(row['confirmed_transition'] is confirmed for row in parity.native_chains(trace, handoffs))
