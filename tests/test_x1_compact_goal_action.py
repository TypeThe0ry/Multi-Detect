import json

import pytest

from multidetect.autonomy.x1_compact_turn import (
    CompactTurnError,
    compact_json_schema,
    decode_compact_goal_turn,
    decode_compact_turn,
    expand_compact_turn,
)
from multidetect.autonomy.x1_goal_action import GoalAction, GoalActionLimits, compact_goal_prompt


X1_REQUEST = {
    "actions": ["continue", "return", "retask", "loiter", "gimbal-retarget", "land-now", "abort-transition"],
    "request_id": "rq-1",
    "event_id": 42,
    "state": {"mission_id": "m-1", "revision": 3},
    "hold_refs": ["hold-1"],
    "retask_menu": {"plan": {}},
    "perception": {"tools": ["look", "target_status"], "call_index": 0},
}


@pytest.mark.parametrize("kind", ["continue", "return"])
def test_bare_goal_handoff_does_not_expand_into_an_x1_decision(kind):
    raw = json.dumps({"a": kind})
    assert decode_compact_turn(raw, X1_REQUEST, goal_mode=True) == GoalAction(kind, {})
    assert json.loads(decode_compact_turn(raw, {**X1_REQUEST, "goal_mode": True})) == {
        "schema": "x1.contingency.decision.v1", "action": kind, "params": {},
        "request_id": "rq-1", "event_id": 42, "mission_id": "m-1", "revision": 3,
    }


X1_ONLY_REPLIES = [
    {"a": "retask", "p": "menu"}, {"a": "loiter", "h": "hold-1"},
    {"a": "gimbal-retarget", "p": -20, "y": 15}, {"a": "land-now"}, {"a": "abort-transition"},
    {"t": "look"}, {"t": "target_status"},
]


@pytest.mark.parametrize("obj", X1_ONLY_REPLIES)
def test_offered_x1_actions_and_tools_are_rejected_in_the_goal_profile(obj):
    assert isinstance(expand_compact_turn(obj, X1_REQUEST), dict)
    with pytest.raises(CompactTurnError, match="^compact_goal_action_not_allowed$"):
        expand_compact_turn(obj, X1_REQUEST, goal_mode=True)


@pytest.mark.parametrize(("obj", "expected"), [
    ({"a": "wait", "w": 1}, GoalAction("wait", {"wait_s": 1})),
    ({"w": 120, "a": "wait"}, GoalAction("wait", {"wait_s": 120})),
    ({"a": "degrade", "s": "shrink_radius"}, GoalAction("degrade", {"scope": "shrink_radius"})),
    ({"a": "degrade", "s": "shorter_dwell"}, GoalAction("degrade", {"scope": "shorter_dwell"})),
    ({"a": "degrade", "s": "skip_leg"}, GoalAction("degrade", {"scope": "skip_leg"})),
])
def test_goal_handoff_needs_explicit_opt_in_and_no_x1_ticket(obj, expected):
    assert expand_compact_turn(obj, {}, goal_mode=True) == expected
    assert decode_compact_turn(json.dumps(obj), {}, goal_mode=True) == expected
    advertised = {"goal_mode": True, "actions": ["wait", "degrade"]}
    with pytest.raises(CompactTurnError, match="^compact_unknown_action$"):
        decode_compact_turn(json.dumps(obj), advertised)


@pytest.mark.parametrize(("raw", "reason"), [
    ('{"a":"wait","w":0}', "compact_goal_wait_out_of_range"),
    ('{"a":"wait","w":-1}', "compact_goal_wait_out_of_range"),
    ('{"a":"wait","w":121}', "compact_goal_wait_out_of_range"),
    ('{"a":"wait","w":1.0}', "compact_goal_invalid_wait_type"),
    ('{"a":"wait","w":1e0}', "compact_goal_invalid_wait_type"),
    ('{"a":"wait","w":true}', "compact_goal_invalid_wait_type"),
    ('{"a":"wait","w":"2"}', "compact_goal_invalid_wait_type"),
    ('{"a":"wait","w":null}', "compact_goal_invalid_wait_type"),
    ('{"a":"wait"}', "compact_goal_invalid_keys"),
    ('{"a":"degrade","s":"shrink_radius","w":2}', "compact_goal_invalid_keys"),
    ('{"a":"degrade","s":1}', "compact_goal_invalid_scope_type"),
    ('{"a":"degrade","s":"Shrink_Radius"}', "compact_goal_unknown_scope"),
    ('{"a":"continue","w":1}', "compact_goal_invalid_keys"),
    ('{"a":"return","params":{}}', "compact_goal_invalid_keys"),
    ('{"a":"return","fmt":1}', "compact_goal_invalid_keys"),
    ('{"a":"wait","t":"look","w":1}', "compact_goal_action_not_allowed"),
    ('{"a":"continue","t":"look"}', "compact_goal_action_not_allowed"),
    ('{"a":"replan"}', "compact_goal_action_not_allowed"),
    ('{"a":[]}', "compact_invalid_type"),
    ('{"a":"wait","w":1,"request_id":"x"}', "compact_identity_not_allowed"),
    ('{"a":"wait","w":1,"w":2}', "compact_goal_expected_action"),
    ('{"a":"wait","w":1}' + ' ' * 6144, "compact_goal_expected_action"),
    ('{"action":"wait","params":{"wait_s":1}}', "compact_goal_expected_action"),
    *((json.dumps(obj), "compact_goal_action_not_allowed") for obj in X1_ONLY_REPLIES),
])
def test_rejected_goal_reply_audits_raw_and_reason(raw, reason):
    rows = []
    with pytest.raises(CompactTurnError, match=f"^{reason}$"):
        decode_compact_goal_turn(raw, audit=rows.append)
    assert rows == [{"message_type": "goal_compact_turn", "output_format": "compact",
                     "model_output": raw, "compact_rejection": reason}]


@pytest.mark.parametrize(("raw", "kind", "params"), [
    (b' { "a": "continue" }\n', "continue", {}),
    (b' { "a": "return" }\n', "return", {}),
    (b' { "a": "wait", "w": 1 }\n', "wait", {"wait_s": 1}),
    (b' { "s": "skip_leg", "a": "degrade" }\n', "degrade", {"scope": "skip_leg"}),
])
def test_accepted_goal_reply_audits_raw_and_handoff_without_expansion(raw, kind, params):
    rows = []
    handoff = decode_compact_goal_turn(raw, audit=rows.append)
    assert handoff == GoalAction(kind, params)
    handoff.params.clear()
    assert rows == [{"message_type": "goal_compact_turn", "output_format": "compact",
                     "model_output": raw.decode(), "goal_action": {"kind": kind, "params": params}}]


def test_goal_prompt_and_constrained_schema_are_opt_in_and_follow_configured_limits():
    jsonschema = pytest.importorskip("jsonschema")
    request = {"actions": ["continue", "wait", "degrade"]}
    expected = [{"type": "object", "properties": {"a": {"enum": ["continue"]}},
                 "required": ["a"], "additionalProperties": False}]
    assert compact_json_schema(request) == {"anyOf": expected}
    limits = GoalActionLimits(9, ("skip_leg",))
    schema = compact_json_schema({}, goal_mode=True, goal_limits=limits)
    assert compact_json_schema(X1_REQUEST, goal_mode=True, goal_limits=limits) == schema
    validator = jsonschema.Draft202012Validator(schema)
    for obj in ({"a": "continue"}, {"a": "return"}, {"a": "wait", "w": 1}, {"a": "wait", "w": 9},
                {"a": "degrade", "s": "skip_leg"}):
        assert validator.is_valid(obj)
        assert isinstance(decode_compact_turn(json.dumps(obj), {}, goal_mode=True, goal_limits=limits), GoalAction)
    for obj in ({"a": "wait", "w": 10}, {"a": "wait", "w": True}, {"a": "wait", "w": 0},
                {"a": "degrade", "s": "shrink_radius"}, {"a": "degrade", "s": "skip_leg", "w": 3},
                {"a": "continue", "w": 1}, {"a": "return", "s": "skip_leg"}, *X1_ONLY_REPLIES):
        assert not validator.is_valid(obj)
        with pytest.raises(CompactTurnError):
            decode_compact_turn(json.dumps(obj), {}, goal_mode=True, goal_limits=limits)
    assert '1 through 9' in compact_goal_prompt(limits)
    assert 'S one of "skip_leg"' in compact_goal_prompt(limits)
    assert 'shorter_dwell' not in compact_goal_prompt(limits)


def test_goal_profile_keeps_bare_actions_when_both_parameterized_kinds_are_disabled():
    limits = GoalActionLimits(0, ())
    assert compact_json_schema({}, goal_mode=True, goal_limits=limits) == {
        "anyOf": [{"type": "object", "properties": {"a": {"enum": ["continue", "return"]}},
                   "required": ["a"], "additionalProperties": False}]
    }
    prompt = compact_goal_prompt(limits)
    for kind in ("continue", "return"):
        raw = json.dumps({"a": kind}, separators=(",", ":"))
        assert raw in prompt
        assert decode_compact_turn(raw, {}, goal_mode=True, goal_limits=limits) == GoalAction(kind, {})
    assert '"wait"' not in prompt
    assert '"degrade"' not in prompt
