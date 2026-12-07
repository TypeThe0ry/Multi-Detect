"""Collector-side Altair request and receipt plumbing for X1 SITL."""
from __future__ import annotations

import json
import math
from collections import Counter, deque
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from threading import Event, Lock
from types import SimpleNamespace
from urllib.request import Request, urlopen

from multidetect.autonomy.x1_sitl_policy import RETASK_EVENT_PROFILE_ID
from multidetect.autonomy.x1_compact_turn import (
    COMPACT_MENU_PROMPT,
    COMPACT_SYSTEM_PROMPT,
    CompactTurnError,
    compact_json_schema,
    decode_compact_turn,
)
from multidetect.autonomy.x1_contingency_executor import (
    Admission,
    DECISION_SCHEMA,
    MAX_DECISION_AGE_MS,
    MAX_DECISION_BYTES,
    TicketKind,
    X1AirbornePlanAdapter,
    X1ContingencyExecutor,
    X1Envelope,
)
from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_contingency_state import X1StateBuilder
from multidetect.autonomy.x1_mission import X1PlanError
from multidetect.autonomy.x1_mission_first import Quality
from multidetect.autonomy.x1_perception_tools import TOOL_SCHEMA, ToolProtocolError
from multidetect.autonomy.x1_request_wire import V2_LEGEND, VisibleTicketFacts, render_x1_request
from multidetect.autonomy.x1_visible_recovery import JMask

from .x1_scenario_observation import injected_target_reading, same_finding, tool_identity

QUIET_CADENCE_FLIGHT_STATE_REASONS = frozenset({
    "px4_owns_or_flight_state_unknown",
    "flight_mode_or_position_unverified",
})


def _emit_audit(audit, **record):
    try:
        audit(deepcopy(record))
    except Exception:
        # An observer must not make a request or receipt fail.
        pass


def constrained_json_schema(tools, menu_plan=None):
    """GBNF-grade JSON schema for one model turn: a tool call or an action object (default-off, SITL decode option).

    llama.cpp turns it into a grammar, so braces and brackets balance by construction. Keys are in the sorted order
    the model emits. With a retask menu on the ticket, a retask turn must carry exactly the offered plan (the prompt
    already says "use retask_menu.plan unchanged"); whether to retask at all stays the model's choice, and the executor
    still validates the plan against the recipe.
    """
    tool_call = {
        "type": "object",
        "properties": {
            "args": {"type": "object", "additionalProperties": False},
            "call_index": {"type": "integer"},
            "request_id": {"type": "string"},
            "schema": {"const": TOOL_SCHEMA},
            "tool": {"enum": list(tools)},
        },
        "required": ["args", "call_index", "request_id", "schema", "tool"],
        "additionalProperties": False,
    }
    decision = {
        "type": "object",
        "properties": {
            "action": {"enum": ["continue", "return", "land-now", "abort-transition", "loiter", "retask",
                                "gimbal-retarget"]},
            "event_id": {"type": "integer"},
            "mission_id": {"type": "string"},
            "params": {"type": "object"},
            "request_id": {"type": "string"},
            "revision": {"type": "integer"},
            "schema": {"const": DECISION_SCHEMA},
        },
        "required": ["action", "event_id", "mission_id", "params", "request_id", "revision", "schema"],
        "additionalProperties": False,
    }
    if menu_plan is not None:
        retask = {**decision, "properties": {
            **decision["properties"], "action": {"const": "retask"},
            "params": {"type": "object", "properties": {"plan": {"const": menu_plan}}, "required": ["plan"],
                       "additionalProperties": False}}}
        others = {**decision, "properties": {
            **decision["properties"],
            "action": {"enum": [a for a in decision["properties"]["action"]["enum"] if a != "retask"]}}}
        branches = [retask, others]
    else:
        branches = [decision]
    return {"anyOf": [tool_call, *branches]} if tools else (
        {"anyOf": branches} if len(branches) > 1 else branches[0])


def llama_decisions(port, sentence, *, audit=None, wire_version=1, fl17_cpu_decision=False,
                    retask_cpu_decision=False, retask_deferred=False, retask_deferred_gpu=False,
                    constrained_json=False, decision_device=None, orin_emu=None, compact_output=False,
                    rq2t_prompt=None):
    """Return a backend that can synchronously audit each outbound model turn."""
    if rq2t_prompt is not None and (not compact_output or orin_emu is None or wire_version != 1):
        raise ValueError("RQ2T requires compact output and the Orin v1 decision backend")
    if retask_deferred_gpu and (retask_cpu_decision or retask_deferred or fl17_cpu_decision):
        raise ValueError("retask_deferred_gpu is mutually exclusive with CPU decision flags")
    if decision_device is not None and decision_device not in ("cpu", "gpu"):
        raise ValueError("decision_device must be 'cpu' or 'gpu'")
    if retask_deferred_gpu:
        if decision_device == "cpu":
            raise ValueError("retask_deferred_gpu requires GPU decision device")
        decision_device = "gpu"
    orin_provenance = {}
    if orin_emu is not None:
        if decision_device == "cpu" or retask_cpu_decision or retask_deferred or fl17_cpu_decision:
            raise ValueError("orin-emu requires a GPU decision backend")
        from .x1_orin_emu import DEVICE, paced_completion

        decision_device = DEVICE
        orin_provenance = orin_emu.provenance()
        from multidetect.autonomy.x1_sitl_policy import ORIN_EMU_DECISION_MS as _orin_deadline_ms

        # The event deadline is relaxed for orin-emu only; every audit row says so.
        orin_provenance.update(orin_deadline_relaxed=True, orin_event_deadline_ms=_orin_deadline_ms)
        if retask_deferred_gpu:
            from .x1_scenario import deferred_open_timing

            orin_provenance["open_timing"] = deferred_open_timing(
                retask_deferred_gpu=True, decision_device=decision_device)
    retask_budget = retask_cpu_decision or retask_deferred_gpu
    deferred = retask_deferred or retask_deferred_gpu
    latencies_lock = Lock()
    latencies_by_request: dict[str, list[float]] = {}

    def post(request):
        rendered = render_x1_request(task=sentence, base_request=request)
        tools = ""
        if wire_version == 2:
            if request.get('wire_v') != 2:
                raise ValueError('v2 model session received an unnegotiated X1 ticket')
            tools += V2_LEGEND
        if "perception" in request and not compact_output:
            tools += (
                f" If you need one more observation and perception.tools lists its name, you may instead "
                f"return one {TOOL_SCHEMA} JSON object with schema, tool, args={{}}, request_id and "
                "call_index (echo perception.call_index). The next request has the same state and ordered "
                "tool results. Treat ok=false as unavailable, never as a negative observation. "
                "When the evidence is sufficient or no calls remain, return an action object."
            )
        if "retask_menu" in request:
            tools += COMPACT_MENU_PROMPT if compact_output else (
                " For retask use only retask_menu.plan unchanged as params.plan, after matching "
                "look and target_status to retask_menu.track in this ticket. recovery.r is "
                "[id,WhLo,WhHi,sLo,sHi,mask]; retask requires WhHi <= b[0] and sHi <= h[0] "
                "or h=[] (no hard deadline). Missing b/h is unknown."
            )
        # A retask reply carries a whole plan (~520 tokens); 512 cut the closing brace off the real model's right answer.
        perception = request.get("perception")
        offered_tools = perception.get("tools", []) if isinstance(perception, dict) else []
        body = {"model": "local", "temperature": 0, "max_tokens": 1024 if retask_budget else 512,
                **({"response_format": {"type": "json_schema", "json_schema": {
                    "name": "x1_turn", "strict": True, "schema": (
                        compact_json_schema(request) if compact_output else constrained_json_schema(
                            offered_tools, (request.get("retask_menu") or {}).get("plan")))}}}
                   if constrained_json else {}), "messages": [
            {"role": "system", "content": (COMPACT_SYSTEM_PROMPT if compact_output else (
                f"You are the onboard Altair planner. Return one {DECISION_SCHEMA} JSON object with "
                "schema, request_id, event_id, mission_id, revision, action and params. Echo the current "
                "IDs from the request and state (event_id comes from the request, not latest_event_id). Actions: continue/return/land-now/abort-transition with "
                "empty params, loiter with hold_ref, retask with plan, gimbal-retarget with pitch_deg and "
                "yaw_deg. Select only a defensible action given the observations and available evidence.")) + tools},
            {"role": "user", "content": rendered.user_content},
        ]}
        if rq2t_prompt is not None:
            system, compact_user = rq2t_prompt
            body["messages"] = [
                {"role": "system", "content": system},
                {"role": "user", "content": compact_user(strict_json_loads(rendered.user_content))},
            ]
        req = Request(f"http://127.0.0.1:{port}/v1/chat/completions", json.dumps(body).encode(),
                      {"Content-Type": "application/json"})
        timeout_s = 2.5
        if fl17_cpu_decision or retask_budget or orin_emu is not None:
            # Leave time to parse and return the decision before the absolute ticket deadline.
            remaining_s = ((request["deadline_ms"] - time.monotonic_ns() // 1_000_000) / 1000
                           if orin_emu is None or "deadline_ms" in request else float("inf"))
            from multidetect.autonomy.x1_sitl_policy import (
                FL17_CPU_DECISION_MS, ORIN_EMU_DECISION_MS, RETASK_CPU_DECISION_MS, RETASK_DEFERRED_DECISION_MS)

            budget_ms = ((RETASK_DEFERRED_DECISION_MS if deferred else RETASK_CPU_DECISION_MS)
                         if retask_budget else FL17_CPU_DECISION_MS if fl17_cpu_decision else ORIN_EMU_DECISION_MS)
            timeout_s = min(budget_ms / 1000, remaining_s) - 0.25
            if timeout_s <= 0:
                raise TimeoutError("no HTTP budget remains on the ticket")
        if audit is not None:
            perception = request.get("perception")
            call_index = perception.get("call_index", 0) if isinstance(perception, dict) else 0
            identity = {"request_id": request.get("request_id"), "call_index": call_index}
            _emit_audit(audit, kind="turn_sent", **identity, request=request,
                        messages=body["messages"], body=body, body_json=req.data.decode("utf-8"),
                        **({"sent_monotonic_ns": time.monotonic_ns()} if fl17_cpu_decision or retask_budget else {}),
                        **({"decision_device": decision_device} if decision_device is not None else {}),
                        **({"request_format": "rq2t"} if rq2t_prompt is not None else {}),
                        **orin_provenance)
        started_ns = time.monotonic_ns()
        wire = None
        backend_error = None
        pacing = dict(orin_provenance)
        try:
            if orin_emu is None:
                with urlopen(req, timeout=timeout_s) as response:
                    wire = json.loads(response.read(65_536))["choices"][0]["message"]["content"]
            else:
                wire = paced_completion(req, timeout_s=timeout_s, profile=orin_emu, audit=pacing)
        except Exception as exc:
            if audit is not None:
                backend_error = {"type": type(exc).__name__, "message": str(exc)}
            raise
        finally:
            latency_ms = (time.monotonic_ns() - started_ns) / 1_000_000
            request_id = request.get("request_id")
            if isinstance(request_id, str):
                with latencies_lock:
                    if request_id not in latencies_by_request and len(latencies_by_request) >= 64:
                        latencies_by_request.pop(next(iter(latencies_by_request)))
                    latencies_by_request.setdefault(request_id, []).append(latency_ms)
            if audit is not None:
                _emit_audit(audit, kind="turn_result", **identity,
                            latency_ms=latency_ms,
                            **({"http_timeout_s": timeout_s} if fl17_cpu_decision or retask_budget or orin_emu is not None else {}),
                            **({"decision_device": decision_device} if decision_device is not None else {}),
                            model_output=wire if backend_error is None else None, backend_error=backend_error,
                            **pacing, **_compact_turn_audit(wire, request))
        return wire

    def pop_turn_latencies_ms(request_id):
        with latencies_lock:
            return list(latencies_by_request.pop(request_id, ()))

    post.x1_wire_version = wire_version
    post.x1_task = sentence
    post.x1_decision_device = decision_device
    post.x1_pop_turn_latencies_ms = pop_turn_latencies_ms
    return post


def _compact_turn_audit(wire, request):
    try:
        expanded = decode_compact_turn(wire, request)
    except CompactTurnError as exc:
        return {"output_format": "compact", "compact_rejection": str(exc)}
    if expanded is None:
        return {}
    obj = json.loads(expanded)
    field = "expanded_decision" if obj["schema"] == DECISION_SCHEMA else "expanded_tool_call"
    return {"output_format": "compact", field: obj}


def recorded_decisions(decisions):
    """Yield recorded actions while binding IDs to the current CPU fixture request."""
    choices = iter(decisions)

    def post(request):
        decision = next(choices)
        state = request["state"]
        return json.dumps({**decision, "schema": DECISION_SCHEMA, "request_id": request["request_id"],
                           "event_id": request["event_id"], "mission_id": state["mission_id"],
                           "revision": state["revision"]})
    return post


def _is_retask(wire):
    if isinstance(wire, str):
        wire = wire.encode("utf-8", errors="surrogatepass")
    if not isinstance(wire, bytes) or len(wire) > MAX_DECISION_BYTES:
        return False
    try:
        value = strict_json_loads(wire, name="Altair response")
    except (ValueError, RecursionError):
        return False
    return isinstance(value, dict) and value.get("action") == "retask"


class _ReplayPort:
    """Record dispatcher calls in memory; this port cannot reach a vehicle."""

    def __init__(self):
        self.commands = []

    def rtl(self):
        self.commands.append(("rtl",))

    def land(self):
        self.commands.append(("land",))

    def set_mode(self, mode):
        self.commands.append(("set_mode", mode))

    def loiter_at(self, centre, radius, altitude, *, speed):
        self.commands.append(("loiter_at", centre, radius, altitude, speed))
        return SimpleNamespace(ok=True, ack_result=0)  # Synthetic ACK, never a readback.

    def gimbal_control(self, *, pitch_deg, yaw_deg):
        self.commands.append(("gimbal_control", pitch_deg, yaw_deg))
        return SimpleNamespace(ok=True, ack_result=0)


class _LivePort:
    """The collector's gimbal ingress plus the native handoff writer."""

    def __init__(self, gimbal, native):
        self.gimbal, self.native = gimbal, native

    def gimbal_control(self, **angles):
        if self.gimbal is None:
            return SimpleNamespace(ok=False, ack_result=None)
        return self.gimbal.gimbal_control(**angles)

    def rtl(self):
        return self.native.rtl()

    def land(self):
        return self.native.land()

    def set_mode(self, mode):
        return self.native.set_mode(mode)

    def loiter_at(self, centre, radius, altitude, *, speed):
        return self.native.loiter_at(centre, radius, altitude, speed=speed)


class MissionFirstAuditError(RuntimeError):
    """The required SITL host event could not be persisted."""


class DecisionTick:
    """Submit on a worker. Validate and apply on the serialized collector tick.

    Without ``native_port`` a live tick cannot claim the route writer, so every
    native action is rejected with ``native_handoff_not_available``.
    """

    def __init__(self, package, profile, backend, gimbal_port, record, *, run_id, plan_digest,
                 revision=1, peer=(1, 1), now_ms=lambda: time.monotonic_ns() // 1_000_000,
                 build_proof=None, cpu_replay=False, native_port=None, decision_cadence_s=0, tool_runner=None,
                 replace_remaining=None, recorded_cadence_followup=False, audit=None, target_cadence_only=False,
                 mission_first_policy=None, mission_first_event=None, scoped_retask_task=None,
                 visible_wire=False, sitl_transport=False, fl17_cpu_decision=False,
                 retask_cpu_decision=False, retask_deferred=False, retask_deferred_gpu=False,
                 decision_device=None):
        if not math.isfinite(decision_cadence_s) or decision_cadence_s < 0:
            raise ValueError("decision cadence must be finite and nonnegative")
        if cpu_replay and (gimbal_port is not None or native_port is not None):
            raise ValueError("CPU replay cannot take a live port")
        if mission_first_policy is not None and not callable(mission_first_event):
            raise ValueError("mission-first requires a durable event sink")
        if retask_deferred_gpu and (retask_cpu_decision or retask_deferred or fl17_cpu_decision):
            raise ValueError("retask_deferred_gpu is mutually exclusive with CPU decision flags")
        if decision_device is not None and decision_device not in ("cpu", "gpu", "orin-emu"):
            raise ValueError("unknown decision_device")
        if retask_deferred_gpu:
            if decision_device == "cpu":
                raise ValueError("retask_deferred_gpu requires GPU decision device")
            decision_device = decision_device or "gpu"
        retask_budget = retask_cpu_decision or retask_deferred_gpu
        deferred = retask_deferred or retask_deferred_gpu
        self._mission_first_event = mission_first_event
        self._policy_configured = mission_first_policy is not None
        self.scoped_retask_task = scoped_retask_task if self._policy_configured else None
        self.pending_retask = None
        self.pending_deferred = False
        self.deferred_base = None
        self.deferred_boundary = None
        self._deferred_source_audit = None
        self.retask_deferred = deferred
        self.retask_deferred_gpu = bool(retask_deferred_gpu)
        self.decision_device = decision_device
        self.installed_visible_retask = None
        if self._policy_configured:
            self._policy_identity = {
                "policy_id": mission_first_policy.profile_id,
                "template_sha256": mission_first_policy.template_sha256,
                "scope_sha256": mission_first_policy.scope_sha256,
            }
        replay_port = _ReplayPort() if cpu_replay else None
        self.replay_commands = replay_port.commands if replay_port is not None else None
        self.native = native_port
        if replay_port is not None:
            port, claim = replay_port, (lambda: True)
        elif native_port is not None:
            port, claim = _LivePort(gimbal_port, native_port), native_port.claim
        else:
            port, claim = gimbal_port, (lambda: False)
        self.builder = X1StateBuilder(vehicle_system=peer[0], vehicle_component=peer[1])
        self.executor = X1ContingencyExecutor(
            X1AirbornePlanAdapter(revision, replace_remaining=replace_remaining or (lambda *_: False)),
            port, package, X1Envelope(profile, mission_first_policy=mission_first_policy), claim_native=claim,
            capabilities=frozenset(package.document["capabilities"]),
            sitl_transport=sitl_transport is True and not cpu_replay,
            session_wire_version=getattr(backend, 'x1_wire_version', 1) if visible_wire is True else 1,
            fl17_cpu_decision=fl17_cpu_decision, retask_cpu_decision=retask_budget,
            retask_deferred=deferred,
            orin_emu_decision=decision_device == "orin-emu",
        )
        if self.executor.visible_wire_enabled and self.native is not None:
            self.native.audit_wire_v2 = True
        if self.executor.visible_wire_enabled:
            # The pinned tokenizer is loaded lazily; warm it now so the first event ticket does not pay ~0.6 s.
            try:
                from multidetect.autonomy.x1_request_wire import _pinned_tokenizer

                _pinned_tokenizer()
            except Exception:  # noqa: BLE001 - warm-up only; the render path reports the real error
                pass
        self.mission_id = package.mission_id
        self.revision = revision
        self.backend, self.record, self.now_ms = backend, record, now_ms
        self.audit = audit
        self.tool_runner = tool_runner
        self.tool_cancel = None
        self.run_id, self.plan_digest = run_id, plan_digest
        self.build_proof = build_proof
        evidence = package.document.get("x1_live_evidence", {})
        self.provenance = {key: evidence[key] for key in ("basis", "assumed_bounds_sha256") if key in evidence}
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="x1-altair-decision")
        self.future = None
        self.pending = None
        self.last_requested = 0
        self.last_submit_ms = None
        self.cadence_s = decision_cadence_s
        self.recorded_cadence_followup = recorded_cadence_followup
        self.target_cadence_only = target_cadence_only
        self.last_followup_event = 0
        self.recent_receipts = deque(maxlen=4)
        self.quiet_cadence_rejected_continue = Counter()
        self.last_admission = None
        self.last_recovery = None
        self.last_retask_observe_radius_m = None  # loiter_observe radius_m of the current retask menu, if any
        self.reply_latencies_ms = []  # request-to-reply ms for every admitted reply (read by --goal-mode)
        self.installed_retask = None

    def _mark(self, kind, **fields):
        self.record({"message_type": f"scenario_decision_{kind}",
                     "receive_monotonic_ns": time.monotonic_ns(), **fields})

    def _post_direct_decision(self, request):
        current = deepcopy(request)
        raw = self.backend(request)
        expanded = decode_compact_turn(raw, current)
        return raw if expanded is None else expanded

    def tick(self, frame, *, mav_rows=(), observations=(), events=(), event_current=True, wind=None,
             mission_progress=None, mode=None, cadence_active=True, step_boundary=None, perception=None,
             ticket_kind: TicketKind | None = None, visible_ticket=None, visible_retask=None,
             visible_forecast=None, deferred_boundary=None):
        """Associate supplied progress with a ticket kind. Current events retain priority.

        With no kind, progress is cadence-only as before. Explicit event progress
        is offered only with a current event and does not schedule cadence.
        """
        if ticket_kind is not None and ticket_kind not in ("event", "cadence"):
            raise ValueError("ticket_kind must be event or cadence")
        cadence_progress = None if ticket_kind == "event" else mission_progress
        now = frame.t_ms if self.executor.visible_wire_enabled else self.now_ms()
        for row in sorted(mav_rows, key=lambda row: row["receive_monotonic_ns"]):
            stamp = row["receive_monotonic_ns"] // 1_000_000
            # The builder clock includes our previous snapshot. Admit each new
            # sample once and only if it arrived after that snapshot.
            if getattr(self, "last_tick_ms", 0) < stamp <= now:
                self.builder.ingest_mavlink(stamp, row)
        for group, values, source in observations:
            self.builder.observe(now, group, values, source=source)
        for event, source in events:
            confidence = wind.confidence if event == "wind_step" and wind is not None else None
            self.builder.event(now, event, source=source, confidence=confidence)
        snapshot = self.builder.snapshot(now, mission_id=self.mission_id, revision=self.revision)
        if wind is not None:
            # This tick's selected reading already carries its own kinematic timestamp.
            snapshot["telemetry"]["wind"] = wind.telemetry(now)
        self.last_tick_ms = now
        event_id = snapshot["latest_event_id"]
        event_due = (event_current and snapshot["events"] and event_id != self.last_requested
                     and now - snapshot["events"][-1]["t_ms"] <= MAX_DECISION_AGE_MS)
        target_cadence_due = (self.target_cadence_only and event_due and event_id != self.last_followup_event
                              and snapshot["events"][-1]["type"] == "target_found")
        if self.target_cadence_only and event_due and snapshot["events"][-1]["type"] == "target_found":
            event_due = False
        phase = cadence_progress["phase"] if cadence_progress is not None else None
        remaining_sha = (cadence_progress["remaining_plan_sha256"]
                         if cadence_progress is not None else self.plan_digest)
        mav_leg = snapshot["telemetry"]["leg"]
        signature = {
            "event": event_id,
            "step": (frame.active_motion_index, mav_leg["seq"] if mav_leg else None, remaining_sha),
            "mode": (mode, frame.vtol_state, phase, frame.px4_failsafe, frame.armed_in_air,
                     self.executor.native_owner),
            "revision": (frame.mission_id, frame.revision, self.executor.mission.plan_version),
        }
        if self.pending is not None:
            request, offered, previous, offered_detection = self.pending
            cadence = request.get("trigger") == "cadence"
            changed = next((key for key in ("step", "mode", "revision") if signature[key] != previous[key]), None)
            retask = False
            if (step_boundary is not None and self.future.done() and not self.future.cancelled()
                    and self.future.exception() is None):
                reply = self.future.result()
                retask = _is_retask(reply.wire if self.tool_runner is not None else reply)
            previous_index = previous["step"][0]
            # A deferred ticket rides through the FW legs between its opening and the retask boundary.
            deferred_wait = bool(self.pending_deferred and type(frame.active_motion_index) is int
                                 and self.deferred_boundary is not None
                                 and frame.active_motion_index < self.deferred_boundary)
            # The planned phase may change when the cursor advances. The
            # actual PX4 mode, VTOL state, command owner and revision may not.
            safe_boundary = (
                retask and step_boundary and changed == "step"
                and ((frame.active_motion_index == self.deferred_boundary) if self.pending_deferred
                     else (type(previous_index) is int and frame.active_motion_index == previous_index + 1
                           and signature["step"][1] == previous["step"][1]))
                and event_id == previous["event"] and (cadence_active if cadence else event_current)
                and signature["mode"][:2] == previous["mode"][:2]
                and signature["mode"][3:] == previous["mode"][3:]
                and signature["revision"] == previous["revision"]
            )
            if cadence and event_id != previous["event"]:
                self._finish(request, now, Admission("rejected", "preempted_by_event"))
            elif cadence and ((changed and not safe_boundary) or not cadence_active):
                self._finish(request, now, Admission("rejected", f"cadence_{changed or 'flight_state'}_changed"))
            elif (self.cadence_s > 0 or retask) and changed and not safe_boundary and not deferred_wait:
                self._finish(request, now, Admission("rejected", f"event_{changed}_changed"),
                             source_frame=replace(frame, event_id=request["event_id"]) if self.pending_deferred else None)
            elif self.pending_deferred and event_id != previous["event"]:
                # A newer event owns the single worker; the held deferred ticket never starves it.
                self._mark("deferred_preempted", request_id=request["request_id"], by_event=event_id)
                self._finish(request, now, Admission("rejected", "deferred_preempted"),
                             source_frame=replace(frame, event_id=request["event_id"]))
            elif now > request["deadline_ms"]:
                self._finish(request, now, Admission("rejected", "decision_timeout"),
                             source_frame=replace(frame, event_id=request["event_id"]) if self.pending_deferred else None)
            elif self.future.done():
                if retask and step_boundary is False and (cadence_active if cadence else event_current):
                    return
                if retask and deferred_wait:
                    return  # an intermediate leg boundary: the retask is decided at the boundary tick only
                current_id = request["event_id"] if cadence else event_id if event_current else 0
                current_reading = injected_target_reading(perception)
                # The reading at hand is this tick's own look; it must be the offered target.
                finding = (current_reading if same_finding(offered_detection, current_reading,
                                                           deferred=self.pending_deferred) else None)
                reply_now = self.now_ms() if self.executor.visible_wire_enabled else now
                self._apply_reply(request, offered, replace(frame, event_id=current_id), reply_now,
                                  finding=finding, visible_retask=visible_retask)
                if self.revision != frame.revision:
                    self.future = None
                    return
        # A running call may not be cancellable. Drain it without accepting its
        # reply, then give the current event first use of the single worker.
        if self.future is not None and self.future.done():
            self.future = None
        if self.future is not None or (self.tool_runner is not None and self.tool_runner.backend_busy):
            return
        interval_s = max(1, self.cadence_s) * (1 if phase == "cruise" else 0.5)
        # The recorded cadence variant gets one immediate follow-up after the
        # event ticket drains, within the same short-lived sample's age budget.
        followup = (self.recorded_cadence_followup and perception is not None and event_current
                    and event_id == self.last_requested and event_id > self.last_followup_event
                    and snapshot["events"] and snapshot["events"][-1]["type"] == "target_found")
        cadence_due = (self.cadence_s > 0 and cadence_active and cadence_progress is not None
                       and (followup or target_cadence_due or self.last_submit_ms is None
                            or (now - self.last_submit_ms) / 1000 >= interval_s))
        if not event_due and not cadence_due:
            return
        if (event_due and not cadence_due and self.retask_deferred and visible_forecast is not None
                and self.scoped_retask_task is not None and self.tool_runner is not None
                and snapshot["events"] and snapshot["events"][-1]["type"] == "target_found"):
            # A deferred ticket is opened only where its evidence is verified: a serial boundary tick whose path
            # readback confirms the installed suffix. The event stays due (3 s) for the next such tick.
            path = getattr(getattr(getattr(getattr(frame, "mission_first_inputs", None), "visible_proof", None),
                                   "capture", None), "path", None)
            if not (step_boundary is True and getattr(path, "suffix_envelope_verified", False) is True):
                return
        holds = dict(frame.hold_sites)
        if event_due:
            progress = mission_progress if ticket_kind == "event" else None
        else:
            progress = {**cadence_progress, "recent_receipts": list(self.recent_receipts)}
        last_event = snapshot["events"][-1] if snapshot["events"] else None
        deferred_open = bool(
            event_due and self.retask_deferred and visible_forecast is not None and type(deferred_boundary) is int
            and self.scoped_retask_task is not None and self.tool_runner is not None
            and step_boundary is True and last_event is not None and last_event["type"] == "target_found")
        request = self.executor.open_request(snapshot, run_id=self.run_id, hold_refs=tuple(holds),
                                             remaining_plan_sha256=self.plan_digest if event_due else remaining_sha,
                                             mission_progress=progress,
                                             ticket_kind="event" if event_due else "cadence",
                                             **({"deferred": True, "boundary_index": deferred_boundary}
                                                if deferred_open else {}))
        # The boundary proves its candidate against the event-level request: the rendered one names the suffix
        # installed at the leg's start, which is not the suffix installed at the boundary.
        self.deferred_base = request if deferred_open else None
        self.deferred_boundary = deferred_boundary if deferred_open else None
        visible_proof = getattr(getattr(frame, "mission_first_inputs", None), "visible_proof", None)
        preview = None
        if visible_proof is not None:
            key = (request["request_id"], request["event_id"], snapshot["mission_id"],
                   snapshot["revision"], request["remaining_plan_sha256"])
            self.record({"message_type": "scenario_visible_pr2a", **visible_proof.ledger(request_key=key)})
            preview = visible_ticket(frame, request) if visible_ticket is not None else None
            if preview is not None:
                from multidetect.autonomy.x1_visible_recovery import PRODUCER_ID

                capture = visible_proof.capture
                path_ledger = asdict(preview)
                flight_ledger = path_ledger.pop("flight")
                if path_ledger.get("native_route_sha256") is None:
                    path_ledger.pop("native_route_sha256", None)
                if preview.compact_progress is None:
                    for name in ("compact_progress", "continue_provenance", "verified_flags"):
                        path_ledger.pop(name)
                recovery = preview.recovery()
                self.record({"message_type": "scenario_visible_pr2b", "basis": "ASSUMED_SIM",
                             "scope": "SITL-only", "producer_id": PRODUCER_ID, "confidence": "T+D",
                             "frame_id": capture.scope.frame.frame_id,
                             "clock_readback_sha256": getattr(capture.clock, "audit_sha256", None),
                             "path_readback_sha256": getattr(capture.path, "source_sha256", None),
                             "recovery_preview": {k: v for k, v in recovery.items() if k != "u"},
                             **path_ledger})
                if flight_ledger is not None:
                    self.record({"message_type": "scenario_visible_pr2c", "request_key": key,
                                 "frame_id": capture.scope.frame.frame_id,
                                 "installed_suffix_sha256": preview.installed_suffix_sha256,
                                 "confidence": "T+D", "assumptions": "真机必须重新实测",
                                 **flight_ledger})
        self.pending_retask = None
        self.pending_deferred = deferred_open
        if deferred_open:
            # The final FW leg has just started: offer the forecast. The boundary tick proves the real candidate.
            self.pending_retask = visible_forecast(frame, request, injected_target_reading(perception), preview)
            if self.pending_retask is not None:
                self.record({"message_type": "scenario_deferred_forecast", "basis": "ASSUMED_SIM",
                             "scope": "SITL-only", "request_key": self.pending_retask.key,
                             "first_seen_ms": self.pending_retask.reading.first_seen_ms,
                             "captured_ms": self.pending_retask.reading.captured_ms,
                             "forecast_j": self.pending_retask.path.j,
                             "receive_monotonic_ns": time.monotonic_ns()})
            else:
                self.pending_deferred = False
        elif (self.scoped_retask_task is not None and visible_retask is not None
                and self.tool_runner is not None):
            self.pending_retask = visible_retask(
                frame, request, injected_target_reading(perception))
            if self.pending_retask is not None:
                from .x1_visible_retask import PRODUCER_ID

                candidate = self.pending_retask
                if not self.executor.visible_wire_enabled:
                    request.update(candidate.wire())  # Existing PR2d scoped path.
                self.record({"message_type": "scenario_visible_pr2d", "producer_id": PRODUCER_ID,
                             "basis": "ASSUMED_SIM", "scope": "SITL-only",
                             "confidence": "A (fault finding)+T+D",
                             "request_key": (*candidate.key[:4], candidate.previous_suffix_sha256),
                             "receive_monotonic_ns": time.monotonic_ns(),
                             "frame_id": candidate.frame_stamp.frame_id,
                             "observation_source": "fault",
                             "observation": {k: v for k, v in asdict(candidate.reading).items()
                                             if k != "first_seen_ms" or v is not None},
                             "plan_sha256": candidate.plan_sha256,
                             "install_cas": candidate.install_template(),
                             "j": candidate.path.j})
        if self.executor.visible_wire_enabled:
            try:
                request = self._render_visible_ticket(request, frame, visible_proof, preview, cadence_progress)
            except (ValueError, ImportError, OSError, RuntimeError) as exc:
                self._finish(request, now, Admission('rejected', 'visible_v2_render_failed'),
                             error=type(exc).__name__, detail=str(exc))
                if event_due:
                    self.last_requested = event_id
                self.last_submit_ms = now
                return
        if self.executor.visible_wire_enabled:
            evidence_gaps = self._visible_evidence_gaps(request, frame, visible_proof, preview)
            self._mark("evidence_gaps", request_sha256=canonical_sha256(request),
                       frame_id=str(frame.frame_id), **evidence_gaps)
        def _emit_audits():
            # Shadow audits only; they run after the model request is submitted so the first turn is not delayed.
            if self.audit is None:
                return
            if self.executor.visible_wire_enabled:
                request_sha = canonical_sha256({k: v for k, v in request.items() if k != 'perception'})
                if self.pending_deferred:
                    # Deferred tickets are decided at the boundary frame, not the leg-start ticket-open frame.
                    # Defer wire_v2_source evaluation until apply/finalization so live boundary eligibility
                    # (and any genuine boundary veto) is audited against the actual decision frame.
                    self._deferred_source_audit = (request['request_id'], request_sha, evidence_gaps)
                else:
                    energy = {}

                    def source_proof(decision, source):
                        if decision.action == 'retask':
                            # This only checks source-frame envelope eligibility. Live
                            # admission still requires both actual tools and a fresh CAS proof.
                            candidate = self.pending_retask
                            if (candidate is None or self._policy_identity["policy_id"] != RETASK_EVENT_PROFILE_ID
                                    or not candidate.matches_plan(decision.plan)):
                                raise X1PlanError('source_retask_unverified', 'no exact scoped offer')
                            proof = visible_retask(source, request, candidate.reading,
                                                   offered=candidate, decision=decision, source_only=True)
                            if proof is None:
                                raise X1PlanError('source_retask_unverified', 'no bound source motion proof')
                            return proof
                        proof = self.build_proof(decision, source) if self.build_proof else None
                        if self.executor.fl17_cpu_decision and decision.action == "return" and proof is not None:
                            energy.update(available_energy_wh=proof.available_energy_wh,
                                          required_energy_wh=proof.required_energy_wh)
                        return proof

                    audit = self.executor.preview_visible_admission(request, build_proof=source_proof)
                    _emit_audit(self.audit, kind='wire_v2_source', request_id=request['request_id'],
                                request_sha256=request_sha, evidence_gaps=evidence_gaps, **audit,
                                **({"executor_energy": energy} if energy else {}))
            _emit_audit(self.audit, kind="request_opened", request_id=request["request_id"], request=request)
        if event_due:
            self.last_requested = event_id
        elif followup or target_cadence_due:
            self.last_followup_event = event_id
        if event_due or target_cadence_due or (step_boundary is not None and perception is not None):
            # The audit record has the original sample, not the backend input.
            sample = {**request, "scenario_observation": perception} if perception is not None else request
            self._mark("request", request=sample)
        self.last_submit_ms = now
        self.pending = request, holds, signature, injected_target_reading(perception)
        if self.tool_runner is None:
            self.future = self.pool.submit(self._post_direct_decision, request)
        else:
            self.tool_cancel = Event()
            self.future = self.pool.submit(self.tool_runner.run_window, request, self.backend,
                                           request["deadline_ms"], cancelled=self.tool_cancel,
                                           **({"deferred": True} if self.pending_deferred else {}))
        _emit_audits()

    @staticmethod
    def _visible_evidence_gaps(request, frame, proof, preview):
        """Audit the final wire fields alongside their producer-specific gaps."""
        facts = request["recovery"]
        captured = proof.capture.gaps if proof is not None else ()
        paths = preview.gaps if preview is not None else ()
        reasons = (*captured, *paths)

        def codes(*groups, fallback):
            return list(dict.fromkeys(code for group, code in reasons if group in groups)) or [fallback]

        motion = getattr(frame, "mission_first_inputs", None)
        unavailable = ("motion_clock_unverified" if motion is not None and motion.quality is not Quality.VERIFIED
                       else "visible_capture_unavailable")
        blocked = unavailable if proof is None else "recovery_preview_unavailable"
        omissions = {}
        if "b" not in facts:
            omissions["b"] = [proof.battery_proof.reason if proof is not None else unavailable]
        if "h" not in facts:
            clock_reason = preview.clock.reason if preview is not None else blocked
            omissions["h"] = list(dict.fromkeys([clock_reason, *codes("h", fallback=clock_reason)]))
        for field, action in (("c", "continue"), ("l", "return"), ("n", "land-now")):
            if field not in facts:
                groups = ("position", "paths", action)
                if field in {"l", "n"}:
                    groups += ("position_truth", "mc_recovery" if field == "l" else "mc_descent")
                omissions[field] = codes(*groups, fallback="path_not_produced" if preview is not None else blocked)
        if "u" not in facts:
            omissions["u"] = [preview.flight.reason if preview is not None and preview.flight is not None
                              else "flight_loss_proof_unavailable"]
        if "p" not in facts:
            omissions["p"] = ["plan_clock_unverified"]
        if "r" not in facts:
            omissions["r"] = ["no_bound_retask_offer"]
        if "s" not in facts:
            omissions["s"] = ["no_compact_installed_suffix_progress"]
        if not facts["f"] & 2:
            omissions["f_control"] = codes("f", "position", "paths",
                                           fallback="no_executable_path" if preview is not None else blocked)
        truth = proof.capture.scope.position_truth if proof is not None else None
        return {"omissions": omissions, "producer_gaps": reasons,
                "position_truth_status": truth.publisher_status if truth is not None else None,
                "position_truth_sha256": truth.truth_source_sha256 if truth is not None else None,
                "distance_error_m": proof.constants.distance_error_m if proof is not None else None,
                "battery_reason": proof.battery_proof.reason if proof is not None else None,
                **((proof.capture.diagnostics or {}) if proof is not None else {})}

    def _render_visible_ticket(self, request, frame, proof, preview, progress=None):
        """Integrate producer fragments without filling producer gaps with guesses."""
        fragments = proof.recovery_b() if proof is not None else {}
        flags = 0
        budget = self.executor.package.document['budget']
        if preview is not None:
            fragments.update(preview.recovery())
            flags |= preview.verified_flags
            if preview.compact_progress is not None and 'mission_progress' not in request:
                fragments['s'] = preview.compact_progress
            if preview.installed_suffix_sha256 is not None:
                flags |= 1
                # On an event, the legacy digest identifies the base plan, not the suffix.
                request = {**request, 'remaining_plan_sha256': preview.installed_suffix_sha256}
                if 'mission_progress' in request:
                    request['mission_progress'] = {**request['mission_progress'],
                        'remaining_plan_sha256': preview.installed_suffix_sha256}
            if preview.native_route_sha256 is not None:
                request = {**request, 'remaining_plan_sha256': preview.native_route_sha256}
            if any(path.j[-1] & JMask.ACTION_EXECUTABLE for path in preview.paths):
                flags |= 2
            if fragments.get('u', [None])[0] == 2:
                flags |= 32  # PR2c verifies the exact complete list digest for tag 2.
        plan = getattr(getattr(frame, 'mission_first_inputs', None), 'plan_remaining_s', None)
        # The separately visible plan budget is never a substitute for h.
        if plan is not None and plan.lower is not None and plan.upper is not None:
            fragments['p'] = (plan.lower, plan.upper)
        offer = self.pending_retask
        if offer is not None:
            scoped_wire = offer.wire()
            scoped = scoped_wire['recovery']
            for common in 'bh':
                if common in fragments and common in scoped and list(fragments[common]) != list(scoped[common]):
                    raise ValueError(f'scoped retask and recovery have different frozen {common}')
                if common in scoped:
                    fragments[common] = scoped[common]
            fragments['r'] = scoped['r']
            # Producer validates the installed identity and sole authorized recipe.
            flags |= scoped['f']
            request = {**request, 'retask_menu': scoped_wire['retask_menu']}
            if request['remaining_plan_sha256'] != offer.previous_suffix_sha256:
                raise ValueError('retask suffix not confirmed by the ticket path producer')
            self.pending_retask = replace(offer, key=(*offer.key[:4], offer.previous_suffix_sha256))
        if (not flags & 1 and request.get('trigger') != 'cadence'
                and (preview is None or preview.native_route_sha256 is None)):
            request = {**request, 'remaining_plan_sha256': None}
        if flags & 1 and 's' not in fragments and 'mission_progress' not in request and progress is not None:
            phases = ('takeoff', 'transition', 'cruise', 'hold', 'approach')
            stage, phase = progress.get('step_index'), progress.get('phase')
            if type(stage) is int and 0 <= stage <= 63 and phase in phases:
                fragments['s'] = (stage, phases.index(phase))
        fragments['f'] = flags
        profile = self.executor.envelope.profile
        fragments['q'] = (
            max(budget['reserve_energy_wh'], profile.endurance.reserve_fraction * profile.endurance.battery_wh),
            budget['reserve_time_s'],
        )
        # The old cap remains live. Encode the pre-qualification in bit 3;
        # never alter the physical battery interval to hide that policy cap.
        limit = min(budget['energy_wh'], profile.endurance.battery_wh)
        from multidetect.autonomy.x1_request_wire import recovery_values

        fragments = recovery_values(fragments, quantizing=True)
        q = fragments['q']

        def qualify(row, *, energy_reserve, time_reserve):
            if (row[1] is None or row[3] is None or row[1] + energy_reserve > limit
                    or row[3] + time_reserve > budget['time_s']):
                row[4] &= ~(int(JMask.ACTION_EXECUTABLE) | int(JMask.IMMEDIATE))
            return row
        if 'c' in fragments:
            qualify(fragments['c'], energy_reserve=q[0], time_reserve=q[1])
        if 'l' in fragments:
            fragments['l'] = [row[:3] + qualify(row[3:], energy_reserve=q[0], time_reserve=0)
                              for row in fragments['l']]
        if (preview is not None and preview.compact_progress is not None
                and not any(row[-1] & JMask.ACTION_EXECUTABLE for row in fragments.get('l', ()))):
            fragments['f'] &= ~32
        for k in {'n', 'r'} & fragments.keys():
            fragments[k] = fragments[k][:1] + qualify(fragments[k][1:],
                energy_reserve=q[0] if k == 'r' else 0, time_reserve=q[1] if k == 'r' else 0)
        # Goal-mode reads the same numbers the model was shown: reserves q and the c/r demand rows (wh_lo, wh_hi, t_lo, t_hi, mask).
        menu_plan = (request.get("retask_menu") or {}).get("plan") or {}
        radii = [st["params"]["radius_m"] for st in menu_plan.get("steps", ())
                 if st.get("skill") == "loiter_observe" and isinstance((st.get("params") or {}).get("radius_m"), (int, float))]
        self.last_retask_observe_radius_m = radii[0] if radii else None
        self.last_recovery = {"q": list(q), **{k: list(fragments[k]) for k in ('c', 'r') if k in fragments}}
        rendered = render_x1_request(task=self.backend.x1_task, base_request=request,
                                     wire=VisibleTicketFacts(**fragments))
        self.executor.bind_visible_request(rendered.user_content, replace(frame, event_id=request['event_id']))
        return dict(rendered.request)

    def _emit_deferred_source_audit(self, request, eval_frame, eval_now_ms, *, source_proof=None):
        pending = self._deferred_source_audit
        self._deferred_source_audit = None
        if pending is None or self.audit is None or not self.executor.visible_wire_enabled:
            return
        request_id, request_sha, evidence_gaps = pending
        ticket = getattr(self.executor, "_ticket", None)
        if ticket is None or ticket.request_id != request_id:
            return
        audit = self.executor.preview_visible_admission(
            request,
            build_proof=source_proof,
            frame=eval_frame,
            now_ms=eval_now_ms if eval_frame is not None else None,
        )
        _emit_audit(self.audit, kind='wire_v2_source', request_id=request_id,
                    request_sha256=request_sha, evidence_gaps=evidence_gaps, **audit)

    def _apply_reply(self, request, offered, frame, now, *, finding, visible_retask=None):
        proof = None
        proved = None
        injected_results = ()
        visible_turn = None
        scoped = self.pending_retask
        proof_request = request
        was_deferred = self.pending_deferred
        deferred_candidate = None
        deferred_candidate_ready = False
        deferred_candidate_finding_ne = None

        def resolve_deferred_candidate(current_frame):
            nonlocal deferred_candidate, deferred_candidate_ready, deferred_candidate_finding_ne
            if deferred_candidate_ready and current_frame.retask_finding_ne == deferred_candidate_finding_ne:
                return deferred_candidate
            candidate = (visible_retask(current_frame, self.deferred_base, finding)
                         if visible_retask is not None and finding is not None else None)
            deferred_candidate = candidate
            deferred_candidate_ready = True
            deferred_candidate_finding_ne = current_frame.retask_finding_ne
            return candidate

        def record_proof(decision, current_frame):
            nonlocal proof, proved, scoped, proof_request
            if decision.action == "retask" and self.scoped_retask_task is not None:
                if scoped is None:
                    raise X1PlanError(
                        "retask_candidate_not_offered", "no scoped candidate on this ticket")
                if self.pending_deferred:
                    # The held forecast is not an offer: prove the real candidate on this boundary tick, and
                    # take it only if it is the forecast's ticket, plan and finding at no more Wh or seconds.
                    from .x1_visible_retask import candidate_within_forecast

                    proof_request = self.deferred_base
                    candidate = resolve_deferred_candidate(current_frame)
                    if not candidate_within_forecast(candidate, scoped):
                        from .x1_visible_retask import candidate_vs_forecast

                        self._mark("deferred_candidate_refused", request_id=request["request_id"],
                                   checks=candidate_vs_forecast(candidate, scoped))
                        raise X1PlanError(
                            "retask_candidate_stale", "boundary candidate is not within the deferred forecast")
                    scoped = self.pending_retask = candidate
                if not scoped.matches_plan(decision.plan):
                    raise X1PlanError(
                        "retask_candidate_plan_mismatch", "plan differs from the bound recipe")
                if (not scoped.tools_match(injected_results, finding if self.pending_deferred else None)
                        or not same_finding(finding, scoped.reading, deferred=self.pending_deferred)):
                    raise X1PlanError(
                        "retask_candidate_tools_mismatch", "both same-ticket fault readings required")
                if not scoped.resources_reachable():
                    raise X1PlanError(
                        "retask_candidate_resources_unproven", "physical resources not proven")
                if visible_retask is None:
                    raise X1PlanError("retask_candidate_stale", "no fresh scoped runtime evidence")
                proof = visible_retask(
                    current_frame, proof_request, finding, offered=scoped, decision=decision)
                if proof is None:
                    raise X1PlanError(
                        "retask_candidate_stale", "runtime evidence or install slot changed")
            else:
                proof = self.build_proof(decision, current_frame)
            proved = decision, current_frame
            return proof

        try:
            reply = self.future.result()
            if self.tool_runner is not None:
                reply.check_fresh(now)
                wire = reply.wire
                injected_results = reply.injected_results
                visible_turn = getattr(reply, 'visible_turn', None)
            else:
                wire = reply
        except CompactTurnError as exc:
            self._finish(request, now, Admission("rejected", "invalid_decision"),
                         source_frame=frame if was_deferred else None)
            self._mark("error", request_id=request["request_id"], trigger=request.get("trigger", "event"),
                       error=type(exc).__name__, reason=str(exc))
            return
        except ToolProtocolError as exc:
            reason = str(exc)
            receipt_reason = "decision_timeout" if reason == "window_timeout" else "tool_protocol_error"
            self._finish(request, now, Admission("rejected", receipt_reason),
                         source_frame=frame if was_deferred else None)
            self._mark("error", request_id=request["request_id"], trigger=request.get("trigger", "event"),
                       error=type(exc).__name__, reason=reason)
            return
        except TimeoutError:
            self._finish(request, now, Admission("rejected", "decision_timeout"),
                         source_frame=frame if was_deferred else None)
            return
        except Exception as exc:
            self._finish(request, now, Admission("rejected", "backend_error"),
                         source_frame=frame if was_deferred else None, error=type(exc).__name__)
            return
        if isinstance(wire, str) and len(wire.encode("utf-8", errors="surrogatepass")) > MAX_DECISION_BYTES:
            wire = ""
        holds = {ref: site for ref, site in frame.hold_sites.items() if offered.get(ref) == site}
        if was_deferred and self._deferred_source_audit is not None:
            source_eval_frame = replace(frame, hold_sites=holds)

            def deferred_source_proof(decision, current_frame):
                if decision.action == 'retask':
                    forecast = self.pending_retask
                    if (forecast is None or not self._policy_configured
                            or self._policy_identity["policy_id"] != RETASK_EVENT_PROFILE_ID
                            or not forecast.matches_plan(decision.plan)):
                        raise X1PlanError('source_retask_unverified', 'no exact scoped offer')
                    from .x1_visible_retask import candidate_within_forecast

                    candidate = resolve_deferred_candidate(current_frame)
                    if not candidate_within_forecast(candidate, forecast):
                        raise X1PlanError(
                            'retask_candidate_stale', 'boundary candidate is not within the deferred forecast')
                    if not candidate.resources_reachable():
                        raise X1PlanError('retask_candidate_resources_unproven', 'physical resources not proven')
                    if visible_retask is None:
                        raise X1PlanError('retask_candidate_stale', 'no fresh scoped runtime evidence')
                    source_proof = visible_retask(
                        current_frame, self.deferred_base, candidate.reading,
                        offered=candidate, decision=decision, source_only=True)
                    if source_proof is None:
                        raise X1PlanError('source_retask_unverified', 'no bound source motion proof')
                    return source_proof
                return self.build_proof(decision, current_frame) if self.build_proof else None

            self._emit_deferred_source_audit(request, source_eval_frame, now, source_proof=deferred_source_proof)
        if _is_retask(wire) and frame.retask_finding_ne is not None and (
            finding is None or (self.tool_runner is not None and not any(
                row["tool"] == "target_status" and (
                    tool_identity("target_status", row["data"]) == tool_identity("target_status", finding.data("target_status"))
                    if self.pending_deferred else row["data"] == finding.data("target_status"))
                for row in injected_results
            ))
        ):
            frame = replace(frame, retask_finding_ne=None, retask_finding_error_m=None)
        proof_builder = record_proof if self.build_proof or self.scoped_retask_task is not None else None
        native_history = (self.native.history if self.executor.visible_wire_enabled and self.native is not None
                          else ())
        native_before = len(native_history)
        admission = self.executor.apply(
            wire, replace(frame, hold_sites=holds), now_ms=now, build_proof=proof_builder,
            **({'visible_turn': visible_turn} if self.executor.visible_wire_enabled else {}))
        if self.executor.last_visible_audit is not None:
            self.record({'message_type': 'scenario_visible_pr3', 'frame_id': frame.frame_id,
                         'request_id': request['request_id'], 'live_status': admission.status,
                         'live_reason': admission.reason, **self.executor.last_visible_audit})
        wire = wire.decode("utf-8", errors="replace") if isinstance(wire, bytes) else wire if isinstance(wire, str) else None
        self.last_admission = admission, proof, now, wire
        cadence_continue = request.get("trigger") == "cadence" and admission.action == "continue"
        trace = {}
        prefetch_sha = getattr(reply, "host_prefetch_sha256", None)
        if prefetch_sha is not None:
            trace.update(host_prefetch=True, host_prefetch_sha256=prefetch_sha)
        if self.executor.fl17_cpu_decision and admission.action == "return" and proof is not None:
            trace["executor_energy"] = {"available_energy_wh": proof.available_energy_wh,
                                        "required_energy_wh": proof.required_energy_wh}
        if self.executor.visible_wire_enabled and admission.action in {'return', 'land-now'}:
            trace['native_commands'] = [dict(row) for row in native_history[native_before:]]
        if self.provenance and not cadence_continue:
            trace["motion_proof"] = asdict(proof) if proof is not None else None
        if not cadence_continue:
            trace["wire"] = wire
            if injected_results:
                trace["injected_tool_results"] = injected_results
        if admission.status == "installed" and self.executor.visible_wire_enabled and scoped is not None:
            audit = self.executor.last_visible_audit
            trace["retask_admission"] = {
                "key": list(audit["submitted"]), "plan_sha256": scoped.plan_sha256,
                "wire_plan_sha256": canonical_sha256(json.loads(wire)["params"]["plan"]),
                "request_key": scoped.key, "suffix_sha256": scoped.suffix_sha256,
                "source_frame_id": scoped.frame_stamp.frame_id,
            }
        self._finish(request, now, admission, policy_audit=self.executor.last_policy_audit, **trace)
        if admission.status == "installed":
            if scoped is not None:
                from .x1_visible_retask import PRODUCER_ID

                self.installed_visible_retask = scoped
                if was_deferred:
                    self.record({"message_type": "scenario_visible_pr2d", "producer_id": PRODUCER_ID,
                                 "basis": "ASSUMED_SIM", "scope": "SITL-only",
                                 "confidence": "A (fault finding)+T+D",
                                 "request_key": (*scoped.key[:4], scoped.previous_suffix_sha256),
                                 "receive_monotonic_ns": time.monotonic_ns(),
                                 "frame_id": scoped.frame_stamp.frame_id,
                                 "observation_source": "fault",
                                 "observation": {k: v for k, v in asdict(scoped.reading).items()
                                                 if k != "first_seen_ms" or v is not None},
                                 "plan_sha256": scoped.plan_sha256,
                                 "install_cas": scoped.install_template(),
                                 "j": scoped.path.j})
                self.record({"message_type": "scenario_visible_pr2d_cas", "basis": "ASSUMED_SIM",
                             "producer_id": PRODUCER_ID, "request_key": scoped.key,
                             "status": "installed_slot_awaiting_readback",
                             "receive_monotonic_ns": time.monotonic_ns(),
                             **scoped.install_template()})
            self.installed_retask = proved
            self.revision = self.executor.mission.plan_version
            self.plan_digest = (scoped.plan_sha256 if scoped is not None
                                else canonical_sha256(json.loads(wire)["params"]["plan"]))
            self.record({"message_type": "scenario_plan_replaced", "request_id": request["request_id"],
                         "previous_revision": frame.revision, "revision": self.revision,
                         "step_index": frame.active_motion_index, "plan_sha256": self.plan_digest,
                         "receive_monotonic_ns": time.monotonic_ns()})

    def _finish(self, request, now, admission, *, policy_audit=None, source_frame=None, **trace):
        if self._deferred_source_audit is not None:
            self._emit_deferred_source_audit(request, source_frame, now)
        if self.tool_cancel is not None:
            self.tool_cancel.set()
            self.tool_cancel = None
        self.executor.discard_request(request["request_id"])
        self.pending = None
        self.pending_retask = None
        self.pending_deferred = False
        self.deferred_base = None
        self.deferred_boundary = None
        self._deferred_source_audit = None
        receipt = {"request_id": request["request_id"], "event_id": request["event_id"],
                   "trigger": request.get("trigger", "event"), **asdict(admission)}
        self.recent_receipts.append(receipt)
        suppressed = (not self._policy_configured and request.get("trigger") == "cadence" and admission.action == "continue"
                      and admission.status == "rejected" and admission.reason in QUIET_CADENCE_FLIGHT_STATE_REASONS)
        latency_ms = now - request["state"]["t_ms"]
        self.reply_latencies_ms.append(latency_ms)
        if suppressed:
            self.quiet_cadence_rejected_continue[admission.reason] += 1
        else:
            progress = request.get("mission_progress")
            if progress is not None:
                trace.update(phase=progress["phase"], step_index=progress["step_index"])
            event = {**receipt, "latency_ms": latency_ms, **self.provenance, **trace}
            if self.decision_device is not None:
                event["decision_device"] = self.decision_device
                pop_latencies = getattr(self.backend, "x1_pop_turn_latencies_ms", None)
                if callable(pop_latencies):
                    model_latencies = pop_latencies(request["request_id"])
                    if model_latencies:
                        event["model_latency_ms"] = round(sum(model_latencies), 3)
            if self._policy_configured:
                try:
                    event.update(run_id=self.run_id, mission_first_policy=self._policy_identity,
                                 mission_id=self.mission_id, revision=self.revision, plan_sha256=self.plan_digest,
                                 mission_first_evaluated=policy_audit is not None)
                    if policy_audit is not None:
                        event["mission_first_audit"] = deepcopy(policy_audit)
                    if self._mission_first_event(event) is not True:
                        raise OSError("mission-first event write not acknowledged")
                    self._mark("receipt", **event)
                    if self.audit is not None:
                        self.audit(deepcopy({"kind": "receipt", "suppressed": False, **event}))
                except Exception as exc:
                    raise MissionFirstAuditError("required mission-first decision event lost") from exc
            else:
                self._mark("receipt", **event)
        if self.audit is not None and not self._policy_configured:
            _emit_audit(self.audit, kind="receipt", request_id=receipt["request_id"],
                        status=admission.status, action=admission.action, reason=admission.reason,
                        latency_ms=latency_ms, suppressed=suppressed)

    def close(self):
        if self.pending is not None:
            request, _, _, _ = self.pending
            self._finish(request, self.now_ms(), Admission("rejected", "collector_exit"))
        if self.quiet_cadence_rejected_continue:
            self._mark("cadence_summary",
                       quiet_continue_rejected_count=sum(self.quiet_cadence_rejected_continue.values()),
                       by_reason=dict(self.quiet_cadence_rejected_continue))
        self.pool.shutdown(wait=False, cancel_futures=True)


MAVLINK_TYPES = ("BATTERY_STATUS", "WIND_COV", "SYS_STATUS", "HEARTBEAT", "GPS_RAW_INT",
                 "ESTIMATOR_STATUS", "EXTENDED_SYS_STATE", "VFR_HUD", "TERRAIN_REPORT", "MISSION_CURRENT")


class GimbalIngress:
    """Reuse the collector's existing single gimbal writer and readback loop."""

    hold = None

    def gimbal_control(self, *, pitch_deg, yaw_deg):
        hold = self.hold
        if hold is None or hold.awaiting_readback or hold.session.poll() not in {"idle", "ready"}:
            return SimpleNamespace(ok=False, ack_result=1)
        previous_target, previous_stamp = hold.target, hold.sent_vehicle_ms
        hold.target = {"pitch": pitch_deg, "yaw": yaw_deg, "roll": 0.0}
        hold.sent_vehicle_ms = None
        try:
            hold.tick()
        finally:
            if not hold.awaiting_readback:
                hold.target, hold.sent_vehicle_ms = previous_target, previous_stamp
        return SimpleNamespace(ok=hold.awaiting_readback, ack_result=None)
