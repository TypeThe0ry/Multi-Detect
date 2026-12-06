"""X1 compact model replies, expanded against the exact host-owned turn."""
from __future__ import annotations

from collections.abc import Mapping

from .serialization import canonical_json, strict_json_loads
from .x1_contingency_executor import DECISION_SCHEMA, MAX_DECISION_BYTES
from .x1_contingency_state import require_token

TOOL_SCHEMA = "x1.contingency.tool.v1"
_PARAM_KEYS = {
    "continue": {},
    "return": {},
    "land-now": {},
    "abort-transition": {},
    "loiter": {"h": "hold_ref"},
    "gimbal-retarget": {"p": "pitch_deg", "y": "yaw_deg"},
    "retask": {"p": "plan"},
}
_ID_KEYS = {"request_id", "event_id", "mission_id", "revision", "call_index"}

COMPACT_SYSTEM_PROMPT = (
    'You are the onboard Altair planner. Return exactly one compact JSON object. '
    'Use only an action listed in request.actions or a tool listed in request.perception.tools. '
    'Tools: {"t":"<tool name>"}. Treat ok=false as unavailable, never as a negative observation. '
    'When evidence is sufficient or no tools are offered, return an action. '
    'Actions: {"a":"continue"}, {"a":"return"}, {"a":"land-now"}, {"a":"abort-transition"}, '
    '{"a":"loiter","h":"<hold_ref from request.hold_refs>"}, '
    '{"a":"gimbal-retarget","p":-20,"y":15} (pitch and yaw in degrees; use the intended angles), '
    'or {"a":"retask","p":"menu"} when request.retask_menu.plan is present. '
    'For retask, reference the current menu; never copy its plan. '
    'Omit schema, IDs, revision, call_index, fmt and all other keys. '
    'Select only a defensible action given the observations and available evidence.'
)
COMPACT_MENU_PROMPT = (
    ' Before choosing retask, match look and target_status to retask_menu.track in this ticket. '
    'recovery.r is [id,WhLo,WhHi,sLo,sHi,mask]; retask requires WhHi <= b[0] and sHi <= h[0] '
    'or h=[] (no hard deadline). Missing b/h is unknown.'
)


class CompactTurnError(ValueError):
    """Stable, audit-safe reason for rejecting a compact turn."""


def _offered(request, key):
    value = request.get(key)
    return value if isinstance(value, (list, tuple)) else ()


def _menu_plan(request):
    menu = request.get("retask_menu")
    plan = menu.get("plan") if isinstance(menu, Mapping) else None
    return plan if isinstance(plan, dict) else None


def expand_compact_turn(obj, request):
    """Return a legacy object for a compact reply, or None for legacy input."""
    if not isinstance(obj, dict) or not ({"a", "t"} & obj.keys()):
        return None
    if _ID_KEYS & obj.keys():
        raise CompactTurnError("compact_identity_not_allowed")
    if "t" in obj:
        if set(obj) != {"t"}:
            raise CompactTurnError("compact_invalid_keys")
        tool = obj["t"]
        if not isinstance(tool, str):
            raise CompactTurnError("compact_invalid_type")
        perception = request.get("perception")
        if not isinstance(perception, Mapping) or tool not in _offered(perception, "tools"):
            raise CompactTurnError("compact_tool_not_offered")
        return {"schema": TOOL_SCHEMA, "tool": tool, "args": {},
                "request_id": request["request_id"], "call_index": perception["call_index"]}

    action = obj["a"]
    if not isinstance(action, str):
        raise CompactTurnError("compact_invalid_type")
    if action not in _PARAM_KEYS:
        raise CompactTurnError("compact_unknown_action")
    keys = _PARAM_KEYS[action]
    if set(obj) != {"a", *keys}:
        raise CompactTurnError("compact_invalid_keys")
    if action not in _offered(request, "actions"):
        raise CompactTurnError("compact_action_not_offered")
    params = {full: obj[short] for short, full in keys.items()}
    if action == "retask":
        if not isinstance(obj["p"], str):
            raise CompactTurnError("compact_invalid_type")
        if obj["p"] != "menu":
            raise CompactTurnError("compact_invalid_menu_reference")
        plan = _menu_plan(request)
        if plan is None:
            raise CompactTurnError("compact_menu_unavailable")
        params["plan"] = plan
    if action == "loiter":
        try:
            require_token(obj["h"])
        except ValueError as exc:
            raise CompactTurnError("compact_invalid_hold_ref") from exc
        if obj["h"] not in _offered(request, "hold_refs"):
            raise CompactTurnError("compact_hold_ref_not_offered")
    if action == "gimbal-retarget" and any(
        type(angle) not in (float, int) or not -360 <= angle <= 360 for angle in params.values()
    ):
        raise CompactTurnError("compact_invalid_gimbal_angle")
    state = request["state"]
    return {"schema": DECISION_SCHEMA, "action": action, "params": params,
            "request_id": request["request_id"], "event_id": request["event_id"],
            "mission_id": state["mission_id"], "revision": state["revision"]}


def compact_wire(obj):
    """Serialize an expansion within the same wire limits as a legacy reply."""
    try:
        wire = canonical_json(obj)
        size = len(wire.encode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise CompactTurnError("compact_invalid_expansion") from exc
    if size > MAX_DECISION_BYTES:
        raise CompactTurnError("compact_expansion_too_large")
    return wire


def decode_compact_turn(raw, request):
    """Probe a raw reply without changing legacy parsing or rejection behavior."""
    try:
        wire = raw.encode("utf-8") if isinstance(raw, str) else raw
        if not isinstance(wire, bytes) or len(wire) > MAX_DECISION_BYTES:
            return None
        obj = strict_json_loads(wire, name="Altair response")
    except (ValueError, RecursionError):
        return None
    expanded = expand_compact_turn(obj, request)
    return compact_wire(expanded) if expanded is not None else None


def _schema_object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def compact_json_schema(request):
    """Build the compact-only constrained JSON alternative for this turn."""
    branches = []
    perception = request.get("perception")
    tools = _offered(perception, "tools") if isinstance(perception, Mapping) else ()
    if tools:
        branches.append(_schema_object({"t": {"enum": list(tools)}}))
    actions = _offered(request, "actions")
    bare_actions = [
        action for action, keys in _PARAM_KEYS.items() if not keys and action in actions
    ]
    if bare_actions:
        branches.append(_schema_object({"a": {"enum": bare_actions}}))
    holds = _offered(request, "hold_refs")
    if "loiter" in actions and holds:
        branches.append(_schema_object({"a": {"const": "loiter"}, "h": {"enum": list(holds)}}))
    if "gimbal-retarget" in actions:
        angle = {"type": "number", "minimum": -360, "maximum": 360}
        branches.append(_schema_object({"a": {"const": "gimbal-retarget"}, "p": angle, "y": angle}))
    if "retask" in actions and _menu_plan(request) is not None:
        branches.append(_schema_object({"a": {"const": "retask"}, "p": {"const": "menu"}}))
    if not branches:
        raise CompactTurnError("compact_no_offered_turn")
    return {"anyOf": branches}
