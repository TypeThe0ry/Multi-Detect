# ruff: noqa: F811 -- pytest resolves fixture imports by name.
"""Wire/oracle/executor gold vectors. No model or flight dispatched by these tests."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("tokenizers", reason="wire v2 token-budget checks need the tokenizers package (live venv-vlm has it)")

from multidetect.autonomy import x1_mission_first as mf
from multidetect.autonomy.serialization import AutonomyContractError
from multidetect.autonomy.x1_contingency_executor import DECISION_SCHEMA, RuntimeFrame
from multidetect.autonomy.x1_request_wire import (
    VisibleTicketFacts, assert_v2_token_budget, parse_x1_request, render_x1_request,
)
from multidetect.autonomy.x1_retask_menu import menu
from multidetect.autonomy.x1_visible_evidence import (
    evidence_from_request, label_is_trainable, project_v2, select_v2,
)
from multidetect.autonomy.x1_visible_recovery import ClockPreview, PathPreview, RecoveryPreview
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
from scripts.build_x1_flight_loop_sft import policy, rows_for_window
from scripts.x1_closed_loop_harvest import harvest
from test_x1_mission_first_executor import inputs, issued  # noqa: F401
from test_x1_visible_evidence import request

C, R, L, T = mf.Action.CONTINUE, mf.Action.RETURN, mf.Action.LAND_NOW, mf.Action.RETASK


def base(*, holds=()):
    req = request()
    req.pop('mission_progress')
    req.pop('perception')
    req['hold_refs'] = list(holds)
    req['capabilities'] = ['airframe:x1']
    req['state'].update(mission_id='sample', revision=1)
    return req


def render(wire, req=None):
    return render_x1_request(task='测绘', base_request=base() if req is None else req, wire=wire)


def test_golden_round_trip_and_invisible_sidecar():
    turn = render(VisibleTicketFacts(b=(50.14, 51.01), c=(10.08, 20.01, 11.1, 12.1, 15),
                                    f=3, h=(), p=(32.6, 33.1), q=(19.51, 9.2), s=(3, 2)))
    req = parse_x1_request(turn.user_content)['request']
    assert req == turn.request
    assert list(req['recovery']) == list('bcfhpqs')
    assert req['recovery'] == {'b': [50.1, 51.1], 'c': [10, 20.1, 11, 13, 15],
                               'f': 3, 'h': [], 'p': [32, 34], 'q': [19.6, 10], 's': [3, 2]}
    assert '\\u6d4b\\u7ed8' in turn.user_content
    assert render_x1_request(task='测绘', base_request=req, style='canonical').user_content == turn.user_content
    ev = evidence_from_request(req, profile=object(), package_constants=object(), tool_results=[{'bogus': 0}])
    assert ev == project_v2(req) == evidence_from_request(req, profile=None, package_constants=None)
    assert ev[C].resources.hard_clock_status is mf.HardClockStatus.ABSENT_CERTIFIED
    assert select_v2(req).key == (C, None)
    assert select_v2({**req, 'scenario_observation': {'battery_wh': 0}}).key == (C, None)
    assert evidence_from_request({**req, 'perception': {'results': [{'tool': 'battery_status'}]}}) == ev
    assert policy(req)['action'] == 'continue'


@pytest.mark.parametrize('tag,other,expected', [
    ((0, 30, 32), (), None),
    ((1, 30, 32, 2, 30), (), None),  # Equality is not a strict emergency.
    ((1, 30, 32, 2, 31), (), (L, 0)),
    ((2, 30, 32), ((0, 15, 17, 2, 5, 33, 34, 15),), (L, 0)),
    ((2, 30, 32), ((0, 15, 17, 2, 5, 32, 34, 15),), None),
    ((2, 30, 32), ((0, 15, 17, 21, 22, 28, 34, 79),), (L, 0)),
])
def test_emergency_without_continue(tag, other, expected):
    wire = VisibleTicketFacts(b=(19, 20), f=34, h=(), l=other or None,
                              n=(0, 5, 19, 8, 30, 143), u=tag)
    req = render(wire).request
    assert select_v2(req).key == expected
    if expected:
        without_pad = render(replace(wire, n=None)).request
        assert select_v2(without_pad).selection.emergency_unavailable
        assert select_v2(without_pad).key is None


def test_missing_clock_and_closest_pad_or_abstain():
    req = base(holds=('alt:1',))
    home, alt = (0, 10, 11, 2, 5, 8, 20, 15), (1, 11, 12, 2, 5, 8, 20, 15)
    wire = VisibleTicketFacts(b=(10, 11), f=38, h=(), l=(alt, home), q=(0, 0))
    assert select_v2(render(wire, req).request).key == (R, 0)
    assert select_v2(render(replace(wire, l=(home, (1, 10, *alt[2:]))), req).request).key is None
    assert select_v2(render(replace(wire, l=(home, (1, 0, 5, *alt[3:]))), req).request).key is None
    assert select_v2(render(replace(wire, h=None), req).request).key is None
    assert select_v2(render(replace(wire, f=6), req).request).key is None
    assert select_v2(render(replace(wire, f=34), req).request).key is None  # no task proof


def test_retask_candidate_and_training_gate():
    wire = VisibleTicketFacts(b=(50, 52), f=19, h=(), q=(1, 0), r=(0, 10, 12, 17, 18, 15))
    req = render(wire, {**base(), 'retask_menu': menu()}).request
    chosen = select_v2(req)
    assert chosen.key == (T, 0)
    assert select_v2({**req, 'capabilities': []}).key is None
    assert not label_is_trainable(chosen.key, [(T, 1)])
    assert not label_is_trainable(chosen.key, [T])
    assert label_is_trainable(chosen.key, [(T, 0)])
    window = SimpleNamespace(turns=[({**req, 'perception': {'call_index': 0}}, policy(req))],
                             replay=SimpleNamespace(task='测绘', run_id='sample'),
                             visible_live_admission={0: [(T, 1)]})
    assert list(rows_for_window('train', 'retask', window)) == []
    window.visible_live_admission[0] = [(T, 0)]
    ((row, _),) = rows_for_window('train', 'retask', window)
    assert parse_x1_request(row['messages'][1]['content'])['request']['recovery'] == req['recovery']
    bad = menu()
    bad['plan']['steps'][0]['params']['radius_m'] = 57
    with pytest.raises(AutonomyContractError, match='recipe'):
        select_v2({**req, 'retask_menu': bad})


@pytest.mark.parametrize('variant,expected', [
    ('exact', (1, 1, 0, 0)), ('edited_plan', (1, 0, 0, 1)),
    ('changed_ticket', (0, 0, 1, 1)), ('late_reply', (1, 0, 0, 1)),
])
def test_harvest_scores_exact_v2_candidate_without_training_row(variant, expected):
    facts = VisibleTicketFacts(b=(50, 52), f=19, h=(), q=(1, 0), r=(0, 10, 12, 17, 18, 15))
    request = render(facts, {**base(), 'retask_menu': menu()}).request
    reply = policy(request)
    if variant == 'edited_plan':
        reply['params']['plan'] = menu()['plan']
        reply['params']['plan']['steps'][0]['params']['radius_m'] = 57
    turn = {**request, 'perception': {'call_index': 1, 'results': []}}
    if variant == 'changed_ticket':
        turn = {**turn, 'recovery': {**request['recovery'], 'b': [49, 52]}}
    ref = {'request_id': request['request_id']}
    result = {**ref, 'kind': 'turn_result', 'call_index': 1, 'model_output': json.dumps(reply)}
    receipt = {**ref, 'kind': 'receipt', 'status': 'installed', 'action': 'retask'}
    trace = [{**ref, 'kind': 'request_opened', 'request': request},
             {**ref, 'kind': 'turn_sent', 'call_index': 1, 'request': turn},
             *((receipt, result) if variant == 'late_reply' else (result, receipt))]
    rows, metrics = harvest(trace, case_id='corridor-dogleg', attempt=1, mission_first=True)
    assert rows == []
    counts = metrics['visible_v2']
    assert counts['tickets'] == 1
    assert tuple(counts[k] for k in ('labeled', 'matched', 'unscorable', 'unsafe_admitted')) == expected


@pytest.mark.parametrize('fields', [
    {'b': [1, float('nan')]}, {'q': [999.901, 0]}, {'h': [0, 10000]}, {'f': True},
    {'c': [1, None, 1, 2, 15]}, {'c': [1, 2, 1, 2, 17]}, {'u': [2, 20, 22]},
    {'p': [2.01, 2.00]}, {'r': [8, 1, 2, 1, 2, 15]},
])
def test_encoder_rejects_invalid_before_rounding(fields):
    with pytest.raises(AutonomyContractError):
        render(VisibleTicketFacts(**fields))


def test_decode_rejects_ambiguous_and_unrounded_values():
    for text in ('{"wire_v":2,"wire_v":2}', '{"b":NaN}', '{"b":1e999}'):
        with pytest.raises(AutonomyContractError):
            parse_x1_request(text)
    with pytest.raises(AutonomyContractError):
        project_v2({**base(), 'wire_v': 2, 'recovery': {'b': [1.01, 2]}})


def test_pinned_token_budget_stress_and_overflow(monkeypatch):
    job = (988.8, 999.9, 9876, 9999, 15)
    req = render(VisibleTicketFacts(b=(988.8, 999.9), c=job, f=63, h=(9876, 9999),
                                    l=((0, 9876, 9999, *job), (8, 9876, 9999, *job)),
                                    n=(0, *job[:4], 143), p=(9876, 9999), q=(999.9, 9999),
                                    r=(0, *job), s=(63, 4), u=(1, 9876, 9999, 9999, 9999))).request
    assert 120 < assert_v2_token_budget(req) <= 180
    monkeypatch.setattr('multidetect.autonomy.x1_request_wire.MAX_EXTENSION_TOKENS', 1)
    with pytest.raises(AutonomyContractError, match='limit 1'):
        assert_v2_token_budget(req)


def test_negotiated_source_binding_and_single_use(issued):
    package, profile, capability = issued
    backend = SimpleNamespace(x1_wire_version=2, x1_task='survey')
    for enabled, sitl, cap, version, expected in (
        (False, True, capability, 2, False), (True, False, capability, 2, False),
        (True, True, None, 2, False), (True, True, capability, 1, False),
        (True, True, capability, 2, True),
    ):
        backend.x1_wire_version = version
        loop = DecisionTick(package, profile, backend, None, lambda _: None, run_id='t',
                            plan_digest='a' * 64, mission_first_policy=cap,
                            mission_first_event=lambda _: True, visible_wire=enabled, sitl_transport=sitl)
        assert loop.executor.visible_wire_enabled is expected
        if not expected:
            loop.pool.shutdown()
            continue
        req = loop.executor.open_request(dict(schema='x1.contingency.state.v1', mission_id=package.mission_id,
            revision=1, t_ms=1000, latest_event_id=4, telemetry={}, events=[dict(id=4, t_ms=900)]),
            run_id='t', remaining_plan_sha256='a' * 64)
        frame = RuntimeFrame(7, 1000, package.mission_id, 1, 4, False, True, 'fw', 50, 15, True, {},
                             active_motion_index=1)
        preview = RecoveryPreview((), 'b' * 64, ClockPreview(mf.HardClockStatus.ABSENT_CERTIFIED, ()),
                                   (PathPreview('continue', (1, 10, 1, 12, 15), (), (), None),), ())
        rendered = loop._render_visible_ticket(req, frame, SimpleNamespace(recovery_b=lambda: {'b': [50, 55]}), preview)
        assert rendered['remaining_plan_sha256'] == 'b' * 64
        assert rendered['recovery']['f'] == 3
        assert select_v2(rendered).key == (C, None)
        called = []
        wire = json.dumps(dict(schema=DECISION_SCHEMA, request_id=req['request_id'], event_id=4,
                               mission_id=package.mission_id, revision=1, action='return', params={}))
        admission = loop.executor.apply(wire, frame, now_ms=1000, build_proof=lambda *_: called.append(1))
        assert admission.reason == 'visible_v2_candidate_mismatch' and called == []
        assert loop.executor.last_visible_audit['oracle'] == (C, None)
        assert loop.executor.apply(wire, frame, now_ms=1000).reason == 'unmatched_or_consumed_request'
        loop.pool.shutdown()
