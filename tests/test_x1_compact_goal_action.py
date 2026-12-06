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
    ('{"a":"wait","t":"look","w":1}', "compact_invalid_keys"),
    ('{"a":"wait","w":1,"request_id":"x"}', "compact_identity_not_allowed"),
    ('{"a":"wait","w":1,"w":2}', "compact_goal_expected_action"),
    ('{"a":"wait","w":1}' + ' ' * 6144, "compact_goal_expected_action"),
    ('{"action":"wait","params":{"wait_s":1}}', "compact_goal_expected_action"),
    ('{"a":"continue"}', "compact_action_not_offered"),
])
def test_rejected_goal_reply_audits_raw_and_reason(raw, reason):
    rows = []
    with pytest.raises(CompactTurnError, match=f"^{reason}$"):
        decode_compact_goal_turn(raw, audit=rows.append)
    assert rows == [{"message_type": "goal_compact_turn", "output_format": "compact",
                     "model_output": raw, "compact_rejection": reason}]


def test_accepted_goal_reply_audits_raw_and_handoff_without_expansion():
    rows = []
    raw = b' { "s": "skip_leg", "a": "degrade" }\n'
    handoff = decode_compact_goal_turn(raw, audit=rows.append)
    handoff.params["scope"] = "shorter_dwell"
    assert rows == [{"message_type": "goal_compact_turn", "output_format": "compact",
                     "model_output": raw.decode(),
                     "goal_action": {"kind": "degrade", "params": {"scope": "skip_leg"}}}]


def test_goal_prompt_and_constrained_schema_are_opt_in_and_follow_configured_limits():
    jsonschema = pytest.importorskip("jsonschema")
    request = {"actions": ["continue", "wait", "degrade"]}
    expected = [{"type": "object", "properties": {"a": {"enum": ["continue"]}},
                 "required": ["a"], "additionalProperties": False}]
    assert compact_json_schema(request) == {"anyOf": expected}
    limits = GoalActionLimits(9, ("skip_leg",))
    schema = compact_json_schema({}, goal_mode=True, goal_limits=limits)
    assert compact_json_schema(request, goal_mode=True, goal_limits=limits)["anyOf"] == expected + schema["anyOf"]
    validator = jsonschema.Draft202012Validator(schema)
    for obj in ({"a": "wait", "w": 1}, {"a": "wait", "w": 9}, {"a": "degrade", "s": "skip_leg"}):
        assert validator.is_valid(obj)
        assert isinstance(decode_compact_turn(json.dumps(obj), {}, goal_mode=True, goal_limits=limits), GoalAction)
    for obj in ({"a": "wait", "w": 10}, {"a": "wait", "w": True}, {"a": "wait", "w": 0},
                {"a": "degrade", "s": "shrink_radius"}, {"a": "degrade", "s": "skip_leg", "w": 3}):
        assert not validator.is_valid(obj)
        with pytest.raises(CompactTurnError):
            decode_compact_turn(json.dumps(obj), {}, goal_mode=True, goal_limits=limits)
    assert '1 through 9' in compact_goal_prompt(limits)
    assert 'S one of "skip_leg"' in compact_goal_prompt(limits)
    assert 'shorter_dwell' not in compact_goal_prompt(limits)


def test_goal_profile_has_no_variants_if_host_disables_both_kinds():
    limits = GoalActionLimits(0, ())
    with pytest.raises(CompactTurnError, match="^compact_no_offered_turn$"):
        compact_json_schema({}, goal_mode=True, goal_limits=limits)
    with pytest.raises(ValueError, match="^compact_no_offered_turn$"):
        compact_goal_prompt(limits)
