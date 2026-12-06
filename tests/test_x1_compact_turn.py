import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_compact_turn import (
    COMPACT_MENU_PROMPT,
    COMPACT_SYSTEM_PROMPT,
    CompactTurnError,
    compact_json_schema,
    decode_compact_turn,
)
from multidetect.autonomy.x1_contingency_executor import _FIELDS, DECISION_SCHEMA, decode_decision
from multidetect.autonomy.x1_perception_tools import (
    TOOL_SCHEMA,
    TOOLS,
    ToolCall,
    ToolProtocolError,
    ToolRunner,
)
from multidetect.autonomy.x1_request_wire import V2_LEGEND
from multidetect.sim_teacher import x1_scenario_decision as collector
from scripts.x1_closed_loop_harvest import _decode

FIXTURES = Path(__file__).with_name("fixtures")
TIGHT_REQUEST = json.loads((FIXTURES / "x1_retask_time_tight_request.json").read_text())
AFTER_RETASK = json.loads(
    (FIXTURES / "x1_continue_after_retask/episode-0000-68bf5c36.json").read_text()
)
REPLAY_WIRE = json.loads(AFTER_RETASK["retask_wire"])
REPLAY = {
    **TIGHT_REQUEST,
    "request_id": REPLAY_WIRE["request_id"],
    "event_id": REPLAY_WIRE["event_id"],
    "state": {
        **TIGHT_REQUEST["state"],
        "mission_id": REPLAY_WIRE["mission_id"],
        "revision": REPLAY_WIRE["revision"],
    },
    "retask_menu": {"plan": REPLAY_WIRE["params"]["plan"]},
}


def _full(request, action, params):
    return {
        "schema": DECISION_SCHEMA,
        "request_id": request["request_id"],
        "event_id": request["event_id"],
        "mission_id": request["state"]["mission_id"],
        "revision": request["state"]["revision"],
        "action": action,
        "params": params,
    }


def _v1():
    return {
        key: deepcopy(value)
        for key, value in TIGHT_REQUEST.items()
        if key not in {"wire_v", "recovery"}
    }


@pytest.mark.parametrize(
    "action,fields,params",
    [
        ("continue", {}, {}),
        ("return", {}, {}),
        ("land-now", {}, {}),
        ("abort-transition", {}, {}),
        ("loiter", {"h": "hold-1"}, {"hold_ref": "hold-1"}),
        ("gimbal-retarget", {"p": -20, "y": 15.25}, {"pitch_deg": -20, "yaw_deg": 15.25}),
        ("retask", {"p": "menu"}, None),
    ],
)
@pytest.mark.parametrize(
    "base", [_v1(), TIGHT_REQUEST, REPLAY], ids=["wire-v1", "tight-v2", "post-retask-replay"]
)
def test_every_action_expands_to_legacy_decision_on_fixture_tickets(action, fields, params, base):
    request = {**base, "hold_refs": [*base["hold_refs"], "hold-1"]}
    # The offered hold is a fixture addition so even fixtures without a hold can test that action.
    assert set(request["actions"]) == set(_FIELDS)
    if params is None:
        params = {"plan": request["retask_menu"]["plan"]}
    before = deepcopy(request)
    raw = json.dumps({"a": action, **fields})
    wire = decode_compact_turn(raw, request)
    full = _full(request, action, params)
    if base is REPLAY and action == "retask":
        assert full == REPLAY_WIRE
    caps = frozenset(request["capabilities"])
    assert json.loads(wire) == full
    assert decode_decision(wire, capabilities=caps) == decode_decision(
        json.dumps(full), capabilities=caps
    )
    assert canonical_sha256(json.loads(wire)) == canonical_sha256(full)
    recorded = _decode(raw, request)
    assert (
        recorded.kind == "action"
        and recorded.identity
        and recorded.offered
        and recorded.parsed == full
    )
    assert request == before


@pytest.mark.parametrize("tool", [*TOOLS, "detect"])
@pytest.mark.parametrize("index", [0, 2])
def test_every_tool_binds_current_turn(tool, index):
    request = {
        **TIGHT_REQUEST,
        "perception": {"tools": [tool], "call_index": index, "calls_remaining": 1},
    }
    raw = json.dumps({"t": tool})
    wire = json.loads(decode_compact_turn(raw, request))
    assert wire == {
        "schema": TOOL_SCHEMA,
        "tool": tool,
        "args": {},
        "request_id": request["request_id"],
        "call_index": index,
    }
    assert ToolCall.parse(wire, tools=(*TOOLS, "detect")) == ToolCall(
        tool, request["request_id"], index
    )
    assert _decode(raw, request).offered


@pytest.mark.parametrize(
    "raw,changes,reason",
    [
        ('{"a":"continue","request_id":"wrong"}', {}, "compact_identity_not_allowed"),
        ('{"a":"continue","event_id":1}', {}, "compact_identity_not_allowed"),
        ('{"a":"continue","mission_id":"wrong"}', {}, "compact_identity_not_allowed"),
        ('{"a":"continue","revision":1}', {}, "compact_identity_not_allowed"),
        ('{"t":"look","call_index":0}', {}, "compact_identity_not_allowed"),
        ('{"a":"continue","fmt":1}', {}, "compact_invalid_keys"),
        ('{"a":"continue","schema":"x1.contingency.decision.v1"}', {}, "compact_invalid_keys"),
        ('{"a":"continue","t":"look"}', {}, "compact_invalid_keys"),
        ('{"t":"look","args":{}}', {}, "compact_invalid_keys"),
        ('{"a":true}', {}, "compact_invalid_type"),
        ('{"t":[]}', {}, "compact_invalid_type"),
        ('{"a":"wait","w":30}', {}, "compact_unknown_action"),
        ('{"a":"degrade","s":"shrink_radius"}', {}, "compact_unknown_action"),
        ('{"a":"return"}', {"actions": ["continue"]}, "compact_action_not_offered"),
        ('{"a":"loiter"}', {}, "compact_invalid_keys"),
        ('{"a":"loiter","h":1}', {}, "compact_invalid_hold_ref"),
        ('{"a":"loiter","h":"nowhere"}', {"hold_refs": []}, "compact_hold_ref_not_offered"),
        ('{"a":"retask","p":"stale"}', {}, "compact_invalid_menu_reference"),
        ('{"a":"retask","p":{}}', {}, "compact_invalid_type"),
        ('{"a":"retask","p":"menu"}', {"retask_menu": None}, "compact_menu_unavailable"),
        (
            '{"a":"retask","p":"menu"}',
            {"retask_menu": {"plan": {"padding": "x" * 6144}}},
            "compact_expansion_too_large",
        ),
        ('{"a":"gimbal-retarget","p":true,"y":8}', {}, "compact_invalid_gimbal_angle"),
        ('{"a":"gimbal-retarget","p":0,"y":361}', {}, "compact_invalid_gimbal_angle"),
        (
            '{"t":"detect"}',
            {"perception": {"tools": ["look"], "call_index": 1}},
            "compact_tool_not_offered",
        ),
        ('{"t":"look"}', {}, "compact_tool_not_offered"),
    ],
)
def test_fail_closed(raw, changes, reason):
    request = {**TIGHT_REQUEST, **changes}
    with pytest.raises(CompactTurnError, match=f"^{reason}$"):
        decode_compact_turn(raw, request)
    assert collector._compact_turn_audit(raw, request) == {
        "output_format": "compact",
        "compact_rejection": reason,
    }


def test_runner_uses_same_parser_and_preserves_full_wire_bytes():
    request = _v1()
    request["deadline_ms"] = 12000
    runner = ToolRunner(max_calls=2, clock_ms=lambda: 10000)
    full = json.dumps(_full(request, "continue", {}), indent=2).encode("utf-8") + b"\n"
    assert runner.run(request, lambda _: full, 12000) is full
    wrong_id = json.dumps({**json.loads(full), "request_id": "previous"})
    for wire, reason in [
        (wrong_id, "invalid_final_identity"),
        ('{"a":"continue","a":"return"}', "invalid_backend_json"),
        ('{"a":"continue","request_id":"previous"}', "compact_identity_not_allowed"),
        ('{"a":"gimbal-retarget","p":NaN,"y":0}', "invalid_backend_json"),
        ('{"a":"retask","p":"menu"}', "invalid_final_action"),
    ]:
        bad_request = (
            {**request, "retask_menu": {"plan": {}}}
            if reason == "invalid_final_action"
            else request
        )
        with pytest.raises(ToolProtocolError, match=f"^{reason}$"):
            runner.run(bad_request, lambda _, reply=wire: reply, 12000)

    def backend(turn):
        turn["actions"] = ["continue", "retask"]
        turn["request_id"] = "backend-supplied"
        turn["retask_menu"] = {"plan": {}}
        turn["perception"]["tools"] = ["detect"]
        turn["perception"]["call_index"] = 7
        turn["state"]["revision"] = 99
        return '{"a":"retask","p":"menu"}'

    assert json.loads(runner.run(request, backend, 12000)) == _full(
        request,
        "retask",
        {
            "plan": request["retask_menu"]["plan"],
        },
    )
    with pytest.raises(ToolProtocolError, match="^compact_tool_not_offered$"):
        runner.run(request, lambda _: '{"t":"detect"}', 12000)
    with pytest.raises(ToolProtocolError, match="^compact_tool_not_offered$"):
        ToolRunner(max_calls=0, clock_ms=lambda: 10000).run(
            request, lambda _: '{"t":"look"}', 12000
        )


def test_direct_collector_preserves_full_wire_and_binds_snapshot():
    request = _v1()
    full = json.dumps(_full(request, "continue", {}), indent=2) + "\n"
    post = collector.DecisionTick._post_direct_decision
    assert post(SimpleNamespace(backend=lambda _: full), request) is full

    def backend(turn):
        turn.update(request_id="wrong", event_id=123, actions=[])
        turn["state"]["revision"] = 999
        return '{"a":"continue"}'

    expected = _full(request, "continue", {})
    assert json.loads(post(SimpleNamespace(backend=backend), request)) == expected


@pytest.mark.parametrize("compact_output", [False, True])
def test_profile_prompt_schema_and_model_audit(monkeypatch, compact_output):
    request = {
        **TIGHT_REQUEST,
        "hold_refs": ["hold-1"],
        "perception": {"tools": ["look"], "call_index": 1},
    }
    body_calls, audit = [], []
    raws = [
        ' {"t":"look"}\n',
        '{"a":"retask","p":"menu"}',
        '{"a":"return","revision":999}',
        json.dumps(_full(request, "continue", {}), indent=2),
    ]

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, _):
            return json.dumps(
                {"choices": [{"message": {"content": raws[len(body_calls) - 1]}}]}
            ).encode()

    def urlopen(http, *, timeout):
        body_calls.append(json.loads(http.data))
        return Reply()

    monkeypatch.setattr(collector, "urlopen", urlopen)
    post = collector.llama_decisions(
        1,
        "Survey",
        audit=audit.append,
        wire_version=2,
        constrained_json=True,
        compact_output=compact_output,
    )
    assert [post(request) for _ in raws] == raws
    sent = audit[0]
    assert body_calls[0] == json.loads(sent["body_json"])
    assert sent["request"] == request
    assert json.loads(sent["messages"][1]["content"])["request"] == request
    schema = body_calls[0]["response_format"]["json_schema"]["schema"]
    if compact_output:
        assert schema == compact_json_schema(request)
        assert (
            sent["messages"][0]["content"]
            == COMPACT_SYSTEM_PROMPT + V2_LEGEND + COMPACT_MENU_PROMPT
        )
    else:
        assert schema == collector.constrained_json_schema(["look"], request["retask_menu"]["plan"])
        assert sent["messages"][0]["content"] == (
            "You are the onboard Altair planner. Return one x1.contingency.decision.v1 "
            "JSON object with "
            "schema, request_id, event_id, mission_id, revision, action and params. Echo "
            "the current "
            "IDs from the request and state (event_id comes from the request, not "
            "latest_event_id). Actions: "
            "continue/return/land-now/abort-transition with empty params, loiter with "
            "hold_ref, retask with "
            "plan, gimbal-retarget with pitch_deg and yaw_deg. Select only a defensible "
            "action given the "
            "observations and available evidence."
            + V2_LEGEND
            + " If you need one more observation and perception.tools lists its name, "
            "you may instead "
            "return one x1.contingency.tool.v1 JSON object with schema, tool, args={}, "
            "request_id and "
            "call_index (echo perception.call_index). The next request has the same state "
            "and ordered "
            "tool results. Treat ok=false as unavailable, never as a negative observation. "
            "When the evidence is sufficient or no calls remain, return an action object."
            " For retask use only retask_menu.plan unchanged as params.plan, after matching "
            "look and target_status to retask_menu.track in this ticket. recovery.r is "
            "[id,WhLo,WhHi,sLo,sHi,mask]; retask requires WhHi <= b[0] and sHi <= h[0] "
            "or h=[] (no hard deadline). Missing b/h is unknown."
        )
    tool, action, rejected, full = [row for row in audit if row["kind"] == "turn_result"]
    assert [row["model_output"] for row in (tool, action, rejected, full)] == raws
    assert all(
        row["request_id"] == request["request_id"] and row["call_index"] == 1
        for row in (tool, action, rejected, full)
    )
    assert tool["expanded_tool_call"] == {
        "schema": TOOL_SCHEMA,
        "request_id": request["request_id"],
        "call_index": 1,
        "tool": "look",
        "args": {},
    }
    assert action["expanded_decision"] == _full(
        request, "retask", {"plan": request["retask_menu"]["plan"]}
    )
    assert (
        tool["output_format"] == action["output_format"] == rejected["output_format"] == "compact"
    )
    assert rejected["compact_rejection"] == "compact_identity_not_allowed"
    assert "expanded_decision" not in rejected and "output_format" not in full


def test_constrained_compact_schema_matches_offers_and_exact_keys():
    jsonschema = pytest.importorskip("jsonschema")
    request = {
        "actions": list(_FIELDS),
        "hold_refs": ["hold-1"],
        "retask_menu": {"plan": {}},
        "perception": {"tools": ["look"]},
    }
    validator = jsonschema.Draft202012Validator(compact_json_schema(request))
    for obj in (
        {"t": "look"},
        {"a": "continue"},
        {"a": "loiter", "h": "hold-1"},
        {"a": "gimbal-retarget", "p": -360, "y": 360},
        {"a": "retask", "p": "menu"},
    ):
        assert validator.is_valid(obj)
    for obj in (
        {"t": "other"},
        {"t": "look", "args": {}},
        {"a": "continue", "p": 0},
        {"a": "loiter", "h": "wrong"},
        {"a": "gimbal-retarget", "p": 361, "y": 0},
        {"a": "gimbal-retarget", "p": True, "y": 0},
        {"a": "retask", "p": {}},
        {"a": "wait"},
    ):
        assert not validator.is_valid(obj)
    assert compact_json_schema({"actions": ["continue"]})["anyOf"][0]["properties"] == {
        "a": {"enum": ["continue"]},
    }
