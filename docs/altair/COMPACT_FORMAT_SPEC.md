# X1 compact model output v1 — FL18 training contract and FL19 goal profile

Scope is X1 SITL (`ASSUMED_SIM`). The compact contract covers one model turn. For X1 executor turns, the host accepts compact and full replies and sends legacy `x1.contingency.decision.v1` decisions and `x1.contingency.tool.v1` calls to the existing validators. The default model profile keeps the full-format system prompt, user prompt and constrained schema byte-identical. `--decision-compact-output` opts into the compact system prompt. It can be combined with `--decision-constrained-json` to constrain generation to the compact grammar. Both flags are available on the autonomy demo and closed-loop suite. Host acceptance of the two X1 formats is independent of generation profile. The FL19 compact goal profile uses a separate, explicitly enabled goal-layer callback.

## Grammar and field map

Emit one JSON object, without Markdown fences or trailing text. Compact v1 is identified by the presence of a top-level `a` (action) or `t` (tool). `a` and `t` are mutually exclusive. There is no `fmt` field. Request `wire_v` describes the request and is independent of model-output format. Member order is immaterial to the host. FL18 targets use the key order shown below and no extra whitespace.

| Full `action` | Full `params` | Compact assistant target |
| --- | --- | --- |
| `continue` | `{}` | `{"a":"continue"}` |
| `return` | `{}` | `{"a":"return"}` |
| `land-now` | `{}` | `{"a":"land-now"}` |
| `abort-transition` | `{}` | `{"a":"abort-transition"}` |
| `loiter` | `{"hold_ref":"hold-1"}` | `{"a":"loiter","h":"hold-1"}` |
| `gimbal-retarget` | `{"pitch_deg":-20,"yaw_deg":15.25}` | `{"a":"gimbal-retarget","p":-20,"y":15.25}` |
| `retask` | `{"plan":<current request.retask_menu.plan object>}` | `{"a":"retask","p":"menu"}` |

`h` for `loiter` is an exact member of `request.hold_refs`, matching `[A-Za-z0-9_.:-]{1,48}`. `p` and `y` for `gimbal-retarget` are JSON numbers in degrees, inclusive from −360 to +360. `p` for `retask` is the literal string `menu`.

| Goal action `a` | Compact field | `GoalAction.params` | Compact assistant target |
| --- | --- | --- | --- |
| `continue` | None | `{}` | `{"a":"continue"}` |
| `return` | None | `{}` | `{"a":"return"}` |
| `wait` | `w`, integer seconds | `{"wait_s":N}` | `{"a":"wait","w":30}` |
| `degrade` | `s`, exact scope string | `{"scope":S}` | `{"a":"degrade","s":"shrink_radius"}` |

Goal mode requires a caller opt-in and accepts only the four actions in the goal
table. `continue` and `return` require exactly the `a` key and hand off empty
parameters to the goal layer. The same objects in plain X1 expand into legacy
executor decisions. Plain X1 rejects `wait` and `degrade` with
`compact_unknown_action`. Retask goes through the X1 executor round.
`wait.w` ranges from `1` through `120` inclusive
under the default `GoalConfig`. The compact upper bound is the integer floor of
the active `GoalConfig.max_wait_s`. Forms such as `1.0`, `1e0`, `true`, and `"1"`
are rejected. The default exact `degrade.s` values are `shrink_radius`,
`shorter_dwell`, and `skip_leg`. The callback uses `GoalConfig.degrade_scopes`
if the host supplies a different scope list.

| Full `tool` | Full `args` | Compact assistant target |
| --- | --- | --- |
| `look` | `{}` | `{"t":"look"}` |
| `target_status` | `{}` | `{"t":"target_status"}` |
| `gimbal_state` | `{}` | `{"t":"gimbal_state"}` |
| `terrain_ahead` | `{}` | `{"t":"terrain_ahead"}` |
| `route_status` | `{}` | `{"t":"route_status"}` |
| `battery_status` | `{}` | `{"t":"battery_status"}` |
| `detect` | `{}` | `{"t":"detect"}` |

Each tool must occur in the current `request.perception.tools`. `detect` is offered on detector-enabled turns only. At the call limit the host sends an empty tool list. Tool requests consume slots and produce the same ordered results as their full equivalents.

| Full envelope field | Source for expanded action | Source for expanded tool |
| --- | --- | --- |
| `schema` | Literal `x1.contingency.decision.v1` | Literal `x1.contingency.tool.v1` |
| `request_id` | `request.request_id` | `request.request_id` |
| `event_id` | `request.event_id` | Absent |
| `mission_id` | `request.state.mission_id` | Absent |
| `revision` | `request.state.revision` | Absent |
| `call_index` | Absent | `request.perception.call_index`, zero-based |
| `action`, `params` | Mapping above | Absent |
| `tool`, `args` | Absent | Mapping above |

## Expansion and rejection

1. Parse the JSON with the current strict loader and raw size limit of 6,144 UTF-8 bytes. Duplicate keys, malformed JSON and non-finite JSON values fail closed. On an X1 turn, a parsed object containing neither `a` nor `t` follows the existing full-format path with its original wire bytes and validation. The goal callback requires compact goal JSON.
2. For compact replies, require the exact key set, types, enumerants and current action, hold or tool offers above. `request_id`, `event_id`, `mission_id`, `revision` and `call_index` supplied in a compact reply are rejected even when their values match. Full replies keep the existing echoed identity and mismatch checks.
3. An opted-in goal reply produces a `GoalAction` with `kind` and `params` and ends decoding at that hand-off. It has no full wire object, schema, or X1 identity fields.
4. For an X1 action or tool, build the corresponding full object from the current host-owned request. The decision event is `request.event_id`, including a cadence ticket's synthetic event ID. For retask, use the complete `request.retask_menu.plan` JSON value with every nested value and array in its original order. Canonical serialization normalizes key order and whitespace. No other plan source or cached ticket enters expansion.
5. Serialize the X1 object using the existing canonical JSON convention and enforce the same 6,144-byte decision limit on the expansion. Pass the full object through the existing tool/final-decision validators and executor path. `select_v2`, proofs, vetoes, freshness, reserve checks and the binding/hash inputs operate on the same full object as before. A reference can expand successfully and still be vetoed at admission.

| Explicit compact rejection | Condition |
| --- | --- |
| `compact_identity_not_allowed` | Any envelope identity field in a compact reply |
| `compact_invalid_keys` | Missing required or extra key for the recognized shape, including mixed `a` and `t` or `fmt` on X1 turns |
| `compact_invalid_type` | Non-string action, tool name or retask reference |
| `compact_unknown_action` | Action outside the current action enum, including `wait` and `degrade` in plain X1 |
| `compact_goal_action_not_allowed` | Goal callback sees any `t` key or an action outside `continue`, `return`, `wait` and `degrade` |
| `compact_goal_invalid_keys` | Missing or extra key for a goal action |
| `compact_goal_invalid_wait_type` | `w` is not an integer JSON token |
| `compact_goal_wait_out_of_range` | `w` is below 1 or greater than the configured cap |
| `compact_goal_invalid_scope_type` | `s` is not a string |
| `compact_goal_unknown_scope` | `s` is not in the configured goal-layer scope list |
| `compact_goal_expected_action` | The goal-only callback received no decodable compact goal action, for example full-format JSON, duplicate keys or oversized input |
| `compact_action_not_offered` | Known action missing from `request.actions` |
| `compact_tool_not_offered` | Tool missing from `request.perception.tools` or perception absent |
| `compact_invalid_hold_ref` | Hold reference fails the legacy token rule |
| `compact_hold_ref_not_offered` | Well-formed hold reference missing from `request.hold_refs` |
| `compact_invalid_gimbal_angle` | Angle outside [−360, +360], boolean or other non-number |
| `compact_invalid_menu_reference` | Retask reference is a string other than `menu` |
| `compact_menu_unavailable` | No current menu with a plan object |
| `compact_invalid_expansion` | Expanded object cannot be serialized as canonical UTF-8 JSON |
| `compact_expansion_too_large` | Expanded wire exceeds 6,144 bytes |

Tool-window rejections use the existing `tool_protocol_error` receipt and record the explicit reason on the error event. The direct collector uses `invalid_decision` and records the explicit reason on its error event. The legacy parser and admission reasons still apply after expansion, such as `invalid_final_action` for an invalid embedded plan in a tool window. Malformed raw JSON uses the existing raw rejection path. `compact_no_offered_turn` is a host-side constrained-schema construction error when the request offers no representable turns.

The live `turn_result` row preserves the raw `model_output` string and its existing `request_id`/`call_index` binding to `turn_sent`. A recognized compact turn adds `output_format: "compact"` and the parsed `expanded_decision` or `expanded_tool_call` object. A compact expansion rejection adds `compact_rejection` instead of an expansion object. Presence of an expansion is evidence of wire translation only. The receipt and source/admission audit rows determine authorization. Existing full rows retain their fields. Where present, the legacy receipt `wire`, declared plan SHA and canonical wire-plan SHA continue to refer to the full decision. The offline harvester re-expands raw compact text against the saved `turn_sent.request`.

## Retask example

This excerpt shows the fields used by the expander. Training records keep the entire request and its evidence. The plan is the archived post-retask episode's survey plan.

```json
{
  "request_id": "episode-0000-68bf5c36:49",
  "event_id": 4503599627370545,
  "state": {"mission_id":"x1-test","revision":1},
  "actions": ["continue","retask"],
  "retask_menu": {"plan":{"plan_version":1,"goal":"Inspect the detected survey marker, then return home and land.","report":[],"steps":[{"id":"approach","skill":"fw_goto_waypoint","params":{"target_ref":"finding:1","altitude_agl_m":85},"on_success":"observe","on_fail":"home"},{"id":"observe","skill":"loiter_observe","params":{"target_ref":"finding:1","altitude_agl_m":85,"radius_m":65,"duration_s":14},"on_success":"transition","on_fail":"home"},{"id":"transition","skill":"back_transition","params":{},"on_success":"home","on_fail":"home"},{"id":"home","skill":"return_home","params":{},"on_success":null,"on_fail":null}]}}
}
```

Assistant target

```json
{"a":"retask","p":"menu"}
```

Expanded decision (`params.plan` is exactly the request value)

```json
{"action":"retask","params":{"plan":{"plan_version":1,"goal":"Inspect the detected survey marker, then return home and land.","report":[],"steps":[{"id":"approach","skill":"fw_goto_waypoint","params":{"target_ref":"finding:1","altitude_agl_m":85},"on_success":"observe","on_fail":"home"},{"id":"observe","skill":"loiter_observe","params":{"target_ref":"finding:1","altitude_agl_m":85,"radius_m":65,"duration_s":14},"on_success":"transition","on_fail":"home"},{"id":"transition","skill":"back_transition","params":{},"on_success":"home","on_fail":"home"},{"id":"home","skill":"return_home","params":{},"on_success":null,"on_fail":null}]}},"schema":"x1.contingency.decision.v1","request_id":"episode-0000-68bf5c36:49","event_id":4503599627370545,"mission_id":"x1-test","revision":1}
```

For a tool example, `{"t":"target_status"}` with the same `request_id`, offered tool `target_status` and `perception.call_index = 1` expands to

```json
{"schema":"x1.contingency.tool.v1","tool":"target_status","args":{},"request_id":"episode-0000-68bf5c36:49","call_index":1}
```

## FL18 prompt profile

Use the following exact system text as one line. The code-fence newline is outside the string.

```text
You are the onboard Altair planner. Return exactly one compact JSON object. Use only an action listed in request.actions or a tool listed in request.perception.tools. Tools: {"t":"<tool name>"}. Treat ok=false as unavailable, never as a negative observation. When evidence is sufficient or no tools are offered, return an action. Actions: {"a":"continue"}, {"a":"return"}, {"a":"land-now"}, {"a":"abort-transition"}, {"a":"loiter","h":"<hold_ref from request.hold_refs>"}, {"a":"gimbal-retarget","p":-20,"y":15} (pitch and yaw in degrees; use the intended angles), or {"a":"retask","p":"menu"} when request.retask_menu.plan is present. For retask, reference the current menu; never copy its plan. Omit schema, IDs, revision, call_index, fmt and all other keys. Select only a defensible action given the observations and available evidence.
```

If request `wire_v` is `2`, append this exact suffix, including its first ASCII space.

```text
 X1 wire 2: b=remaining Wh, h=hard time left ([] means no independent cutoff), p=plan time, q=reserve Wh/s, s=stage/phase. c=installed suffix, l=landing options, n=immediate landing, r=retask; path rows end in [WhLo,WhHi,sLo,sHi,mask]. mask bits 0/1/2/3 mean terrain/obstacle/survey/executable, 4/5 mean collisions, 6 energy needed to keep control, 7 immediate. f bits 0..5 mean installed, control, tasks complete, auto recovery, complete retask set, complete landing set. u=[tag,sLo,sHi,...] is sustainable flight; 1 proves all delays, 2 uses the complete l set. Missing means unknown. Return is home (pad 0) only.
```

If `retask_menu` is present, append this exact suffix after the wire legend if present. Its first ASCII space is part of the suffix.

```text
 Before choosing retask, match look and target_status to retask_menu.track in this ticket. recovery.r is [id,WhLo,WhHi,sLo,sHi,mask]; retask requires WhHi <= b[0] and sHi <= h[0] or h=[] (no hard deadline). Missing b/h is unknown.
```

Keep the existing user message (`{"task":...,"request":...}` as rendered by the current request profile), tool-result snapshots, offer lists, event/revision boundaries, and labels. Convert only assistant message JSON to the compact form for this profile. A full retask label converts only if its `params.plan` equals the same turn's `request.retask_menu.plan` and the existing label is valid. Reject or leave unmatched retask examples on the full profile. The `look` → `target_status` → `retask` training sequence has three separate assistant targets, each paired with its own current request. A reference is eligible only with the visible evidence required by the original label. Retain existing full-profile examples with their original prompt and targets.

## FL19 compact goal profile

Use the `compact_goal_prompt(limits)` system text for all four callback targets. With the default goal limits the exact text is one line.

```text
You are the Altair goal planner. Return exactly one compact JSON object. Goal actions: {"a":"continue"} or {"a":"return"} or {"a":"wait","w":N} with integer seconds 1 through 120 or {"a":"degrade","s":S} with S one of "shrink_radius", "shorter_dwell", "skip_leg". Omit all other keys. Retask belongs to the X1 executor round.
```

Examples at the default limits:

```jsonl
{"a":"continue"}
{"a":"return"}
{"a":"wait","w":1}
{"a":"wait","w":120}
{"a":"degrade","s":"shrink_radius"}
{"a":"degrade","s":"shorter_dwell"}
{"a":"degrade","s":"skip_leg"}
```

Keep these examples with the goal prompt profile. Existing FL18 executor targets
use the X1 compact profile above. Existing full-format labels keep their prompt
and envelope.

### Goal-sitl callback

`CollectorScenario.attach_goal` in `src/multidetect/sim_teacher/x1_scenario.py`
installs the goal decider. `CollectorScenario._goal_step` reaches it through
`GoalHost.step` and `GoalSession.step`. With `GOAL-SITL.patch`, the FL19 caller can
use `attach_goal(compact_reply=post_goal, ...)`, where
`post_goal(obs, session, *, system_prompt, response_schema) -> str | bytes`
returns unmodified assistant JSON for the supplied goal observation. The
callback can use `response_schema` with the existing JSON Schema-to-GBNF
mechanism. `attach_goal` accepts either `compact_reply` or the existing native
`decider` argument. The scripted CLI scenarios still use their existing deciders.

The hook derives the profile limits from `session.config`, calls
`decode_compact_goal_turn(raw, goal_limits=limits, audit=record)` from
`multidetect.autonomy.x1_compact_turn`, and converts its typed result from
`multidetect.autonomy.x1_goal_action` to
`GoalDecision(GoalMove(action.kind), "compact goal reply", dict(action.params))`.
The callback returns this decision to `GoalSession.step`, which applies its
existing time/energy margins, decision and wait/degrade budgets, and fallback.
A rejected reply is audited before the hook's existing fallback to a goal-layer
return. X1 executor turns have their own decoder profile.

The `goal_compact_turn` audit row contains `output_format: "compact"`, the raw
`model_output` (including whitespace) and `goal_action: {"kind": ..., "params": ...}`.
Rejected replies carry `compact_rejection`. For invalid UTF-8 bytes the audit
uses a backslash-escaped display. A recorded hand-off describes the proposal.
The existing goal-step rows report the decision after session checks.

### Constrained goal generation

Use `compact_json_schema({}, goal_mode=True, goal_limits=limits)` for the goal-only
callback. The schema offers only goal actions regardless of X1 request offers.
Each bare action requires exactly `a`. The `w` field has type `integer` and the
configured inclusive bounds, and `s` is an enum of the configured scopes. With
no available wait seconds or scopes, the corresponding branch is omitted.
`continue` and `return` remain available even when both branches are omitted.
The default goal GBNF uses canonical assistant key order. The strict decoder
remains authoritative, including for reordered keys and JSON integer token
spelling.

```gbnf
root         ::= ws (goal-bare | goal-wait | goal-degrade) ws
goal-bare    ::= "{" ws "\"a\"" ws ":" ws ("\"continue\"" | "\"return\"") ws "}"
goal-wait    ::= "{" ws "\"a\"" ws ":" ws "\"wait\"" ws "," ws "\"w\"" ws ":" ws wait-seconds ws "}"
goal-degrade ::= "{" ws "\"a\"" ws ":" ws "\"degrade\"" ws "," ws "\"s\"" ws ":" ws scope ws "}"
wait-seconds ::= [1-9] | [1-9] [0-9] | "1" [01] [0-9] | "120"
scope        ::= "\"shrink_radius\"" | "\"shorter_dwell\"" | "\"skip_leg\""
ws           ::= [ \t\n\r]*
```

## Compact JSON Schema alternative

This example enables all X1 executor and tool variants. For each live turn the generator filters `t.enum` to offered tools and removes that branch when none are offered. It filters the no-parameter `a.enum` to offered actions and removes that branch when empty. `h.enum` lists current holds and the `loiter` branch requires both that offer and an offered hold. The `gimbal-retarget` branch requires the action offer. The `retask` branch requires the action offer and a current menu plan object. The host remains authoritative for these checks, strict JSON parsing and legacy runtime validation. The ordered `properties` match the FL18 target key order.

```json
{
  "anyOf": [
    {
      "type": "object",
      "properties": {
        "t": {
          "enum": [
            "look",
            "target_status",
            "gimbal_state",
            "terrain_ahead",
            "route_status",
            "battery_status",
            "detect"
          ]
        }
      },
      "required": [
        "t"
      ],
      "additionalProperties": false
    },
    {
      "type": "object",
      "properties": {
        "a": {
          "enum": [
            "continue",
            "return",
            "land-now",
            "abort-transition"
          ]
        }
      },
      "required": [
        "a"
      ],
      "additionalProperties": false
    },
    {
      "type": "object",
      "properties": {
        "a": {
          "const": "loiter"
        },
        "h": {
          "enum": [
            "hold-1"
          ]
        }
      },
      "required": [
        "a",
        "h"
      ],
      "additionalProperties": false
    },
    {
      "type": "object",
      "properties": {
        "a": {
          "const": "gimbal-retarget"
        },
        "p": {
          "type": "number",
          "minimum": -360,
          "maximum": 360
        },
        "y": {
          "type": "number",
          "minimum": -360,
          "maximum": 360
        }
      },
      "required": [
        "a",
        "p",
        "y"
      ],
      "additionalProperties": false
    },
    {
      "type": "object",
      "properties": {
        "a": {
          "const": "retask"
        },
        "p": {
          "const": "menu"
        }
      },
      "required": [
        "a",
        "p"
      ],
      "additionalProperties": false
    }
  ]
}
```

## Token comparison

The archived December 6, 2026 `retask-live-20261206T114951Z` final turn logged 228 decode tokens. The repo-pinned LiquidAI LFM3-Omni-2B `tokenizer.json` (`41927bd314d17d7d7fadb44e10cd0919f7b71528d7741596d8cbd15c6945ec44`), using `encode(text, add_special_tokens=False)`, counts 226 tokens in that same full response text and 10 in `{"a":"retask","p":"menu"}`. This is 216 fewer content tokens (95.6%). The same tokenizer counts 5 for `{"t":"look"}` and 6 for `{"t":"target_status"}`. The five archived final rows measured 227–230 decode tokens and contain 225–228 content tokens. Compact decode latency and live token counts require model execution with the compact profile.
