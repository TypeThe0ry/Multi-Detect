"""Owned SITL transport and one-shot measurement gate. No policy issuance or selector call."""

from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from math import atan2, hypot
from hashlib import sha256
from types import SimpleNamespace
import time

from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, render_x1_request
from multidetect.autonomy.x1_visible_calibration import FrameStamp, MAX_AGE_US
from multidetect.sim_teacher.x1_native_handoff import (
    ACK_TIMEOUT_S, AUTO_LOITER, CONFIRM_TIMEOUT_S, NativeHandoffPort, px4_mode,
)
from multidetect.sim_teacher.x1_mc_stress import TOUCHDOWN_SETTLE_S
from multidetect.sim_teacher.streams import MavlinkReader
from multidetect.sim_teacher.x1_scenario import CollectorScenario, SitlScenarioTransport, wind_baseline
from multidetect.sim_teacher.x1_visible_provider import SitlVisibleProvider, _mav
from scripts.x1_phase_cell_scope import (
    DIRECT_RTL_SCENARIOS, FULL_PACK_SCENARIOS, PREDICTION_GATE_SCENARIOS, PREARM_FULL_PCT_MIN, PROFILES,
    battery_sufficiency_required_wh, finite,
)
PREARM_STATIONARY_MPS = 0.01  # Existing touchdown certificate stationary-spawn predicate.
# In the 50 passing archives, prepare() began 61.4-100.6 s after episode creation,
# with truth already flowing; in five aborts it began at 32.7-41.2 s with empty
# truth windows. A 90 s bound starts after provider.prepare() and conservatively
# waits for a pre-command anchor without changing any anchor predicate or abort
# reason. No early-prepare run has succeeded, so readiness time is untested and
# this bound is not a guarantee of eventual truth availability.
PREARM_ANCHOR_TIMEOUT_S = 90.0

OFFBOARD = (6, 0)
STREAM_PERIOD_S = 0.05  # Existing SetpointStreamer default cadence.
PRESTREAM_S = 1.0  # PX4's OFFBOARD entry requirement, also used by the collector.
MAV_CMD_DO_SET_MODE = 176
MAV_CMD_SET_MESSAGE_INTERVAL = 511
HEARTBEAT_INTERVAL_US = 100_000
STAGING_DATUM_BOUND_M = 1.0  # Max horizontal translation norm and absolute vertical translation.
STAGING_POSITION_SKEW_MS = 50  # One stream period, as in the plan tracking replay.
# Bounded integral correction for OFFBOARD staging setpoints on the gate's own measured errors.
# For PX4's observed first-order Z lag (~1.0 s), Ki = 0.25 s^-1 is critically damped (zeta = 1.0):
# a 0.25 m sag enters +-0.16 m tolerance in ~2.6 s, settles to <0.02 m within 10 s with zero
# overshoot, and holds <0.007 m steady-state tracking error under 0.05 m / 30 s drift.
STAGING_INTEGRAL_KI_PER_S = 0.25
STAGING_INTEGRAL_BOUND_M = 1.0  # Anti-windup clamp: max |height| and horizontal norm integral correction.
STAGING_INTEGRAL_MAX_DT_S = 0.25  # Cap single-step dt after transient stale gaps or host pauses.
STAGING_HORIZONTAL_INTEGRAL_SPEED_MAX_MPS = 0.5  # Gate XY integral while slewing to avoid transit windup.
# Existing per-stream freshness bounds (unchanged): 500 ms for fast pose/battery streams,
# 3000 ms for HOME_POSITION, and 1500 ms (CollectorScenario._fresh_sample default) for
# HEARTBEAT / EXTENDED_SYS_STATE.
CONTROL_STREAM_BOUNDS_MS = (
    ('LOCAL_POSITION_NED', MAX_AGE_US / 1000),
    ('GLOBAL_POSITION_INT', MAX_AGE_US / 1000),
    ('HOME_POSITION', 3000),
    ('HEARTBEAT', 1500),
    ('EXTENDED_SYS_STATE', 1500),
    ('BATTERY_STATUS', MAX_AGE_US / 1000),
)
# Observed staging inter-arrival periods at ~0.81x SITL RTF (land-h83-hover archive):
# LOCAL_POSITION_NED / GLOBAL_POSITION_INT ~23 ms median (40.6 Hz), BATTERY_STATUS /
# EXTENDED_SYS_STATE ~117 ms median (8.1 Hz), HEARTBEAT ~1189 ms median / 1614 ms max
# (0.82 Hz; 114 ms overrun past the 1500 ms bound), HOME_POSITION ~2417 ms median /
# 2725 ms max (0.41 Hz vs 3000 ms bound). A 3.0 s consecutive stale budget (matching
# ACK_TIMEOUT_S) rides through transient RTF dips or 1-2 missed slow-stream packets
# during staging while still failing closed promptly on a real telemetry stall.
STAGING_STALE_BUDGET_S = 3.0
# Bounded pre-supersede retries for stationary hover cells (command_speed_mps == 0)
# when host stall pushes elapsed proof age past MAX_AGE_US before route ownership is claimed.
# Moving cells (command_speed_mps != 0) remain strictly single-attempt.
DISPATCH_MAX_ATTEMPTS = 5


# Pinned hand-over lead (s) for the moving cells; measured AUTO.LOITER confirm latency 0.355 s in land-h83-moving (flight 20261206T152732Z).
LOITER_HANDOVER_LEAD_S = 0.4
# Full-pack RTL approach only. 2.5 × 0.623 m (worst first 5 s including the
# post-veto tail, Dec 6 archive), rounded up. Prelaunch sweeps cap this value.
RTL_TRANSIT_CROSS_TRACK_M = 1.60
RTL_START_SETTLE_MPS = 0.30  # Each horizontal velocity component in route axes.
RTL_START_SETTLE_MS = 1000  # Continuous, distinct vehicle pose samples.
RTL_START_SETTLE_MAX_GAP_MS = 250

# Time (s) the raw ESC/truth readers keep running after the settle window ends so the logged chains cover it.
ESC_TAIL_DRAIN_S = 1.5

class PhaseAbort(RuntimeError):
    pass


@dataclass
class StagingIntegralState:
    """Bounded integral correction state for OFFBOARD staging only (never after AUTO.LOITER)."""

    height_z_m: float = 0.0  # NED-down correction added to position_ned_m[2] (negative commands higher altitude).
    along_m: float = 0.0  # Along-track correction added to target along_m while speed == 0.
    cross_m: float = 0.0  # Cross-track correction added to target cross_m while speed == 0.
    last_monotonic_s: float | None = None
    last_dt_s: float = 0.0
    last_mode: tuple | None = None
    last_speed_mps: float | None = None
    resets: int = 0
    last_reset_reason: str | None = None
    clamped: bool = False


@dataclass(frozen=True)
class StageFrame:
    radius_m: float
    height_m: float
    along_m: float
    cross_m: float
    along_velocity_mps: float
    speed_upper_mps: float
    mode: tuple
    control_ok: bool
    corridor_ok: bool
    geofence_ok: bool
    battery_pct: int | None
    cross_velocity_mps: float | None = None


def rtl_runup_screen(stage, target, parameters, *, direct=False):
    """Check necessary acceleration distance before the mode command."""
    start, trigger, limit = (stage[k] for k in ('start_along_m', 'loiter_along_m', 'limit_along_m'))
    command, speed = stage['command_speed_mps'], target['entry_speed_mps']
    nominal, ceiling, jerk, vmax = (parameters[k] for k in (
        'MPC_ACC_HOR', 'MPC_ACC_HOR_MAX', 'MPC_JERK_AUTO', 'MPC_XY_VEL_MAX',
    ))
    lead_s = 0 if direct else LOITER_HANDOVER_LEAD_S
    runup, lead = trigger - start, command * lead_s
    ideal, hard = speed**2 / (2 * nominal), speed**2 / (2 * ceiling)
    # Reference distance if acceleration ramps from zero at the AUTO jerk pin.
    # OFFBOARD velocity setpoints are not assumed to follow that AUTO profile.
    ramp_s = min(nominal / jerk, (2 * speed / jerk)**0.5)
    ramp_v = jerk * ramp_s**2 / 2
    jerk_reference = jerk * ramp_s**3 / 6 + max(0, speed**2 - ramp_v**2) / (2 * nominal)
    reason = None
    if speed > vmax or command > vmax:
        reason = 'xy_velocity_cap'
    elif runup < hard:
        reason = 'hard_acceleration_distance'
    elif runup - lead < ideal:
        reason = ('nominal_acceleration_distance_before_rtl_send' if direct
                  else 'nominal_acceleration_distance_before_loiter_send')
    return dict(reason=reason, start_along_m=start, loiter_along_m=trigger, limit_along_m=limit,
                runup_m=runup, runout_m=limit - trigger, lead_s=lead_s, lead_m=lead,
                before_send_m=runup - lead, target_speed_mps=speed, command_speed_mps=command,
                command_margin_mps=round(command - speed, 6), xy_velocity_cap_mps=vmax,
                hard_min_m=hard, nominal_min_m=ideal, auto_jerk_reference_m=jerk_reference,
                accel_nominal_mps2=nominal, accel_limit_mps2=ceiling, auto_jerk_mps3=jerk,
                nominal_latest_start_m=trigger - lead - ideal)


@dataclass
class RtlStartSettle:
    since_ms: int | None = None
    last_ms: int | None = None

    def update(self, pose_ms, eligible):
        if not eligible or type(pose_ms) is not int:
            self.since_ms = self.last_ms = None
            return False
        if self.last_ms is None or not 0 <= pose_ms - self.last_ms <= RTL_START_SETTLE_MAX_GAP_MS:
            self.since_ms = pose_ms
        self.last_ms = pose_ms
        return pose_ms - self.since_ms >= RTL_START_SETTLE_MS


def stage_rejection(frame, stage, cell, target, *, floor, pad_radius, direct=False):
    """Evaluate the entry frame against its grid bin and reviewed point."""
    if not frame.control_ok or frame.mode != (OFFBOARD if direct else AUTO_LOITER):
        return 'airborne_mc_or_offboard_unconfirmed' if direct else 'airborne_mc_or_auto_loiter_unconfirmed'
    speed_miss = 'entry_speed_mps_miss' if direct else 'loiter_transition_removed_target_speed'
    if not frame.corridor_ok or not finite(frame.cross_m) or abs(frame.cross_m) > stage['cross_track_m']:
        return 'route_fence'
    if not frame.geofence_ok:
        return 'geofence'
    if (type(frame.battery_pct) is not int or not 0 <= frame.battery_pct <= 100
            or (floor is not None and frame.battery_pct != floor)):
        return 'battery_floor'
    for attr, tol in (('radius_m', 'radius_tolerance_m'), ('height_m', 'height_tolerance_m'),
                      ('speed_upper_mps', 'speed_tolerance_mps')):
        axis = 'entry_speed_mps' if attr == 'speed_upper_mps' else attr
        value = getattr(frame, attr)
        grid = cell[axis]
        if not finite(value) or abs(value - target[axis]) > stage[tol] or (
            len(grid) > 1 and not grid[0] <= value <= grid[-1]
        ):
            return speed_miss if axis == 'entry_speed_mps' else f'{axis}_miss'
    if cell['action'] == 'land-now' and (frame.radius_m >= pad_radius or frame.speed_upper_mps > 2):
        return 'same_datum_pad_or_speed'
    if target['entry_speed_mps'] and frame.along_velocity_mps * stage['command_speed_mps'] <= 0:
        return speed_miss
    return None


def reserve_rejection(*, elapsed_s, battery_lower_wh, counter_used_wh, stage, budget, scope=None):
    if not all(finite(v) and v >= 0 for v in (elapsed_s, battery_lower_wh, counter_used_wh)):
        return 'reserve_inputs_unverified'
    if elapsed_s + stage['native_time_upper_s'] + budget['reserve_time_s'] > budget['time_s']:
        return 'time_reserve'
    if scope is not None and scope.get('scenario_id') in FULL_PACK_SCENARIOS:
        required = battery_sufficiency_required_wh(scope, budget, stage)
        if required is None:
            return 'reserve_inputs_unverified'
        remaining = Fraction(str(battery_lower_wh)) - Fraction(str(counter_used_wh))
        return 'energy_reserve' if remaining <= required else None
    remaining = min(budget['energy_wh'], battery_lower_wh) - counter_used_wh
    if stage['native_energy_upper_wh'] + budget['reserve_energy_wh'] > remaining:
        return 'energy_reserve'
    return None


def energy_gate_frame(scope, stage, budget, battery_lower_wh=None, counter_used_upper_wh=None):
    required = battery_sufficiency_required_wh(scope, budget, stage)
    remaining = margin = None
    if all(finite(v) and v >= 0 for v in (battery_lower_wh, counter_used_upper_wh)):
        remaining = Fraction(str(battery_lower_wh)) - Fraction(str(counter_used_upper_wh))
        if required is not None:
            margin = remaining - required
    return dict(battery_lower_wh=battery_lower_wh, counter_used_upper_wh=counter_used_upper_wh,
                required_wh=None if required is None else float(required),
                remaining_wh=None if remaining is None else float(remaining),
                margin_wh=None if margin is None else float(margin))


class MeasurementReadbacks(SitlVisibleProvider):
    """Use the pinned physical listeners without issuing a mission-first capability."""

    def __init__(self, scope, template, profile, bounds, terrain, nonce):
        identity_pins = SimpleNamespace(profile_id=scope['profile_id'], world_sha256=scope['world_sha256'],
                                        dem_sha256=scope['dem_sha256'], image_id=scope['image_id'], run_nonce=nonce)
        self._init_readbacks(identity_pins, template, profile, terrain=terrain, revision=1, home=(0., 0.),
                             pad=scope['pad'], truth_seed=None, truth_diagnostics=True,
                             electrical_bounds=bounds)
        self.fault_pct = scope.get('fault_floor_pct')
        self.mc_battery = self.fault_pct is not None
        self._truth_seed = scope['inherited_physical_inputs']['seed']
        self._trace_process_binding = True

    def battery_generation_ok(self, parameters):
        if parameters is None:
            return False
        if self.fault_pct is None:
            return parameters.generation == 0 and (parameters.drain_s, parameters.floor_pct) == (1800, 50)
        return parameters.generation == 1

    def evidence(self, state, now_ns, point):
        """Capture geometry, truth, raw voltage and the ESC fingerprint in one frame."""
        provider = self
        with provider.lock:
            parameters = provider.parameters
            if not self.battery_generation_ok(parameters):
                return None, 'battery_fault_generation_unbound'
            local, _ = _mav(state, 'LOCAL_POSITION_NED', provider.peer, now_ns)
            global_row, _ = _mav(state, 'GLOBAL_POSITION_INT', provider.peer, now_ns)
            gps, _ = _mav(state, 'GPS_RAW_INT', provider.peer, now_ns)
            hb, _ = _mav(state, 'HEARTBEAT', provider.peer, now_ns, max_age_us=1_500_000)
            if not all((local, global_row, gps, hb)):
                return None, 'position_or_heartbeat_missing'
            base_hrt = local['time_boot_ms'] * 1000
            clocks = (base_hrt, global_row['time_boot_ms'] * 1000, gps['time_usec'])
            hrt = max(clock for clock in clocks if 0 <= clock - base_hrt <= MAX_AGE_US)
            stamp = FrameStamp(provider.identity, str(now_ns), hrt, now_ns // 1000, parameters.generation,
                               parameters.parameter_sha256, parameters.generation)
            raw = provider._battery(state, now_ns, stamp, hb)
            battery = provider.producer.produce(stamp, parameters, raw)
            position, path, gaps = provider._position(state, now_ns, stamp, point, hb, provider.reset_state)
            reading = provider._electrical.reading(hrt, stamp.received_us)
        if path is None or path.native_home_ne_amsl is None or path.altitude_error_m > 3:
            return None, 'home_or_position_unbound:' + str(gaps)
        truth, reason = provider.mc_bounds_readback(position, path)
        if truth is None or truth.residual_m > position.fix_and_sync_bound_m:
            return None, reason or 'position_truth_residual_exceeds_bound'
        if battery.b is None or reading is None:
            return None, battery.reason if battery.b is None else 'same_frame_counter_unbound'
        return (stamp, path, truth, raw, battery, reading), None


class PhaseCellScenario(CollectorScenario):
    def __init__(self, *, scenario_id, opt_in, scope, plan, cell, provider, site, package, faults,
                 swept_transit_cross_track_m=None):
        if opt_in is not True or scenario_id not in PROFILES or scope['scenario_id'] != scenario_id:
            raise ValueError('phase_cell_explicit_scenario_opt_in_required')
        self.full_pack = scenario_id in FULL_PACK_SCENARIOS
        if self.full_pack and faults:
            raise ValueError('phase_cell_full_pack_requires_empty_fault_schedule')
        super().__init__(faults, clearance=lambda *_: None)
        self.scope, self.plan, self.cell, self.provider = scope, plan, cell, provider
        self.site, self.package = site, package
        self.stage = plan['staging']
        self._swept_transit_cross_track_m = swept_transit_cross_track_m
        self.motion_evidence = SimpleNamespace(mc_battery=True, basis='ASSUMED_SIM')
        north, east = package.document['places']['poi:yard']
        self.direction = (north / hypot(north, east), east / hypot(north, east))
        self.landing = None
        self.dispatched = False
        self.abort_reason = None
        self.dispatch_frame_ns = None
        self.dispatch_origin_ms = None
        self.crossing = False
        self._closed = False
        self._last_stream_ages_ms = None
        self._last_stream_ages_ns = None
        self._last_stale_info = None
        self._staging_stale_since = None
        self._staging_deadline = None
        self._dispatch_timings = None
        self._dispatch_supersede_ns = None
        self._dispatch_attempt = None
        self._staging_integral = StagingIntegralState()

    def bind(self, docker, container, world, reader, connection, record, episode_id, *, clock):
        self.reader, self.clock, self.record = reader, clock, record
        self.target_peer = (connection.target_system, connection.target_component or 1)
        if self.target_peer != (1, 1):
            raise PhaseAbort('unexpected_sitl_peer')
        self.connection, self.route = connection, self.route_gate.wrap(connection)
        self.runtime = (docker, container, world)
        self.transport = SitlScenarioTransport.in_container(
            docker, container, wind=None, battery_sample=self.battery_pct, clearance=lambda: None,
            link_lock=self.heartbeat_lock, battery_cut_until_boot_exit=not self.full_pack,
        )
        native_link = SimpleNamespace(mav=SimpleNamespace(command_long_send=self.send_native))
        self.native = NativeHandoffPort(native_link, reader, self.route_gate, record,
                                        peer=self.target_peer, wait_ack=self.wait_peer_ack)
        self.native.audit_wire_v2 = True

    def mark(self, kind, **fields):
        self.record(dict(message_type=kind, receive_monotonic_ns=time.monotonic_ns(), **fields))

    def _stream_ages_ms(self, state, now_ns, samples=None):
        received_map = getattr(state, 'received_monotonic_ns', None) or {}
        ages = {}
        for name, _ in CONTROL_STREAM_BOUNDS_MS:
            received = received_map.get(name)
            if received is None and samples is not None:
                sample = samples.get(name)
                if isinstance(sample, dict):
                    received = sample.get('receive_monotonic_ns')
            ages[name] = round((now_ns - received) / 1e6, 3) if type(received) is int else None
        return ages

    def _current_stream_ages_ms(self, now_ns=None, state=None):
        if state is not None and now_ns is not None:
            if (getattr(self, '_last_stream_ages_ns', None) == now_ns
                    and getattr(self, '_last_stream_ages_ms', None) is not None):
                return dict(self._last_stream_ages_ms)
            return self._stream_ages_ms(state, now_ns)
        cached = getattr(self, '_last_stream_ages_ms', None)
        if cached is not None and (now_ns is None or getattr(self, '_last_stream_ages_ns', None) == now_ns):
            return dict(cached)
        reader = getattr(self, 'reader', None)
        if reader is not None:
            try:
                live_state = reader.latest_control_state()
                return self._stream_ages_ms(live_state, time.monotonic_ns() if now_ns is None else now_ns)
            except Exception:
                pass
        return {name: None for name, _ in CONTROL_STREAM_BOUNDS_MS}

    def _stale_details(self, stale_streams, stream_ages):
        primary = stale_streams[0]
        bounds = dict(CONTROL_STREAM_BOUNDS_MS)
        return dict(
            stale_stream=primary,
            stale_streams=list(stale_streams),
            stale_age_ms=stream_ages[primary],
            stale_bound_ms=bounds[primary],
            stream_ages_ms=dict(stream_ages),
            stream_bounds_ms=bounds,
        )

    def _handle_staging_stale(self, *, phase, deadline):
        stale = dict(self._last_stale_info)
        now_s = time.monotonic()
        since = getattr(self, '_staging_stale_since', None)
        if since is None:
            since = now_s
            self._staging_stale_since = since
        duration_s = round(max(0.0, now_s - since), 6)
        details = dict(
            **stale,
            phase=phase,
            stale_duration_s=duration_s,
            stale_budget_s=STAGING_STALE_BUDGET_S,
        )
        self.mark('phase_cell_stage_stale', **details)
        if duration_s >= STAGING_STALE_BUDGET_S or now_s >= deadline:
            self.abort(
                f"stale_control_frame:{stale['stale_stream']}",
                **details,
                staging_deadline_reached=now_s >= deadline,
            )
        return details

    def _abort_if_stale_at_deadline(self, *, phase):
        since = getattr(self, '_staging_stale_since', None)
        stale_info = getattr(self, '_last_stale_info', None)
        if since is not None and stale_info:
            stale = dict(stale_info)
            self.abort(
                f"stale_control_frame:{stale['stale_stream']}",
                **stale,
                phase=phase,
                stale_duration_s=round(max(0.0, time.monotonic() - since), 6),
                stale_budget_s=STAGING_STALE_BUDGET_S,
                staging_deadline_reached=True,
            )

    def abort(self, reason, **fields):
        self.abort_reason = reason
        self.route_gate.claim('phase_cell_abort')
        if 'stream_ages_ms' not in fields:
            fields['stream_ages_ms'] = self._current_stream_ages_ms()
        self.mark('phase_cell_abort', reason=reason, dispatched=self.dispatched, **fields)
        raise PhaseAbort(reason)

    def _warm_wire_v2(self):
        # The pinned wire-v2 tokenizer (18 MB JSON) is loaded lazily by render_x1_request();
        # warm it outside the 500 ms proof-freshness window so dispatch never pays ~0.65 s + GIL stall.
        try:
            from multidetect.autonomy.x1_request_wire import _pinned_tokenizer

            _pinned_tokenizer()
        except Exception:  # noqa: BLE001 - warm-up only; render_x1_request reports the real error
            pass

    def prepare(self):
        self._warm_wire_v2()
        docker, container, world = self.runtime
        self.transport.prepare(self.faults)
        if wind_baseline(world)[1] != (0, 0, 0):
            self.abort('still_air_unverified')
        self.provider.prepare(docker=docker, container=container, world=world, peer=self.target_peer,
                              command=self.transport.command, get_param=self.transport._get_param,
                              record=self.record, still_air=True, watchdog=None, watchdog_margin_s=None)
        if self.provider.identity is None or self.provider.guards is None:
            self.abort('prearm_process_or_parameter_binding_missing')
        readback = {name: self.provider.guards[name] for name in self.scope['parameters']}
        if readback != self.scope['parameters']:
            self.abort('native_parameters_mismatch')
        try:
            self.transport.command('/opt/px4-gazebo/bin/px4-logger', 'on')
        except (OSError, RuntimeError) as exc:
            self.mark('phase_cell_ulog_unavailable', reason=str(exc))
        if self.full_pack:
            if not self.provider.battery_generation_ok(self.provider.parameters):
                self.abort('nominal_battery_parameters_unverified')
        else:
            self.transport.visible_battery_change = lambda: self.provider.battery_change(self.transport._get_param)
        deadline = time.monotonic() + PREARM_ANCHOR_TIMEOUT_S
        anchor = None
        while time.monotonic() < deadline:
            with self.provider.lock:
                samples = self.provider._truth_samples
                electrical = self.provider._electrical
                anchor = dict(esc_prearm=bool(electrical._prearm), esc_invalid=bool(electrical._invalid),
                              truth_seen=bool(samples), truth_stationary=None, full_pack=self.full_pack,
                              battery_fresh=None, heartbeat_fresh=None, battery_guard_passed=None)
                if electrical._prearm and not electrical._invalid and samples:
                    anchor['truth_stationary'] = (
                        hypot(*(samples[-1].row[k] for k in ('vx', 'vy', 'vz'))) <= PREARM_STATIONARY_MPS
                    )
                truth_exited_us = getattr(self.provider, '_truth_exited_us', None)
                truth_terminal = truth_exited_us is not None
                if truth_terminal:
                    anchor['truth_terminal'] = True
                    anchor['truth_thread'] = self.provider._truth_thread_state()
                if anchor.get('truth_terminal'):
                    # A dead poller cannot establish a live pre-arm truth anchor, even if
                    # its cache still contains an otherwise stationary sample.
                    self.abort('stationary_prearm_truth_or_esc_anchor_missing', prearm_predicates=anchor)
                if anchor['truth_stationary'] is True:
                    battery = {}
                    if self.full_pack:
                        state, now = self.reader.latest_control_state(), time.monotonic_ns()
                        wire = self._fresh_sample('BATTERY_STATUS', MAX_AGE_US / 1000, state=state, now_ns=now)
                        hb = self._fresh_sample('HEARTBEAT', state=state, now_ns=now)
                        anchor['battery_fresh'], anchor['heartbeat_fresh'] = bool(wire), bool(hb)
                        anchor['battery_guard_passed'] = bool(
                            wire and hb and not (hb['base_mode'] & 128) and wire.get('id') == 0
                            and wire.get('fault_bitmask') == 0 and type(wire.get('battery_remaining')) is int
                            and PREARM_FULL_PCT_MIN <= wire['battery_remaining'] <= 100
                        )
                        if not anchor['battery_guard_passed']:
                            # Keep waiting for the pinned simulator's disarmed full-pack publication.
                            battery = None
                        else:
                            battery = dict(initial_battery_pct=wire['battery_remaining'], generation=0,
                                           battery_readback=asdict(self.provider.parameters),
                                           battery_wire_ns=wire['receive_monotonic_ns'])
                    if battery is not None:
                        self.mark('phase_cell_prearm', parameters=self.provider.guards, peer=list(self.target_peer),
                                  scope_sha256=self.scope['scope_sha256'], px4_revision=self.provider.identity.px4_revision,
                                  boot_sha256=sha256(electrical._boot.encode()).hexdigest(),
                                  identity_boot_sha256=sha256(self.provider.identity.boot.encode()).hexdigest(),
                                  truth_hrt_us=samples[-1].row['timestamp'], **battery)
                        return
            time.sleep(STREAM_PERIOD_S)
        self.abort('stationary_prearm_truth_or_esc_anchor_missing', prearm_predicates=anchor)

    def wait_peer_ack(self, command, timeout_s, *, after_ns):
        deadline = time.monotonic() + timeout_s
        while True:
            self.reader.raise_if_failed()
            entry = self.reader.state.command_acks.get(command)
            if entry is not None and entry[1] >= after_ns:
                row = MavlinkReader._mapping(entry[0])
                if (row.get('_source_system'), row.get('_source_component')) == self.target_peer:
                    return row
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(STREAM_PERIOD_S, remaining))

    def send_native(self, *args):
        # This sits directly at the one native transport write: strictly single-shot fail-closed.
        t_send_start = time.monotonic_ns()
        frame, state, now, point, _ = self.read_frame(require_floor=True)
        stream_ages = self._current_stream_ages_ms(now, state)
        if self.route_gate.owner != 'native' or self.dispatched or self.dispatch_frame_ns is None:
            self.abort('route_ownership_unavailable', stream_ages_ms=stream_ages)
        if not 0 <= now - self.dispatch_frame_ns <= MAX_AGE_US * 1000:
            self.abort('entry_proof_stale_at_dispatch', stream_ages_ms=stream_ages)
        snapshot = self.provider.parameters
        generation = 0 if self.full_pack else 1
        direct = self.scope.get('scenario_id') in DIRECT_RTL_SCENARIOS
        if frame.mode != (OFFBOARD if direct else AUTO_LOITER) or snapshot is None or snapshot.generation != generation:
            self.abort('entry_mode_or_fault_generation_changed', stream_ages_ms=stream_ages)
        if direct and args != (*self.target_peer, self.scope['handover']['command'], 0, *([0] * 7)):
            self.abort('entry_native_command_mismatch', stream_ages_ms=stream_ages)
        reason = stage_rejection(frame, self.stage, self.cell, self.plan['target'],
                                 floor=self.scope.get('fault_floor_pct'), pad_radius=self.scope['pad']['radius_m'],
                                 direct=direct)
        if reason:
            self.abort(reason, stream_ages_ms=stream_ages)
        if self.full_pack:
            budget = self.package.document['budget']
            long200 = self.scope.get('scenario_id') in PREDICTION_GATE_SCENARIOS
            evidence, reason = self.provider.evidence(state, now, point)
            if evidence is None:
                gate_mark = {'energy_gate': energy_gate_frame(self.scope, self.stage, budget)} if long200 else {}
                self.mark('phase_cell_precommand_reserve', frame_id=str(now), allowed=False, reason=reason,
                          stream_ages_ms=stream_ages, **gate_mark)
                self.abort(reason or 'reserve_inputs_unverified', stream_ages_ms=stream_ages)
            stamp, path, truth, raw, battery, reading = evidence
            frame = replace(frame, speed_upper_mps=path.ground_speed_upper_mps)
            reason = stage_rejection(frame, self.stage, self.cell, self.plan['target'],
                                     floor=None, pad_radius=self.scope['pad']['radius_m'], direct=direct)
            if self.cell['action'] not in path.verified_native_actions:
                reason = reason or 'native_action_readback_unverified'
            if self.cell['action'] == 'land-now' and (
                max(frame.radius_m, hypot(*truth.truth_ne_amsl[:2])) + truth.residual_m + 1 + 5
                >= self.scope['pad']['radius_m']
            ):
                reason = reason or 'same_datum_pad_sweep'
            boot_ms = self.clock()
            elapsed_s = boot_ms / 1000 if type(boot_ms) is int and boot_ms >= self.dispatch_origin_ms else None
            reason = reason or reserve_rejection(elapsed_s=elapsed_s, battery_lower_wh=battery.b[0],
                counter_used_wh=reading.used_wh_upper, stage=self.stage, budget=budget,
                scope=self.scope)
            if time.monotonic_ns() - now > MAX_AGE_US * 1000:
                reason = reason or 'entry_proof_stale_at_dispatch'
            gate_mark = {'energy_gate': energy_gate_frame(
                self.scope, self.stage, budget, battery.b[0], reading.used_wh_upper,
            )} if long200 else {}
            self.mark('phase_cell_precommand_reserve', frame_id=stamp.frame_id, frame=asdict(frame),
                      frame_hrt_us=stamp.hrt_us, parameter_sha256=stamp.parameter_sha256, generation=stamp.fault_generation,
                      battery=asdict(raw), battery_wh=battery.b, counter=asdict(reading), elapsed_s=elapsed_s,
                      allowed=reason is None, reason=reason, stream_ages_ms=stream_ages, **gate_mark)
            if reason:
                self.abort(reason, stream_ages_ms=stream_ages)
        if direct:
            # Route ownership is already native. Re-read the peer mode after
            # the reserve check and charge both pose receipt and proof age to the write.
            heartbeat = self._fresh_sample('HEARTBEAT')
            if heartbeat is None or px4_mode(heartbeat['custom_mode']) != OFFBOARD or not heartbeat['base_mode'] & 128:
                self.abort('entry_mode_or_fault_generation_changed', stream_ages_ms=stream_ages)
            sources = dict(decision_ns=self.dispatch_frame_ns, precommand_ns=now,
                           local_ns=state.received_monotonic_ns.get('LOCAL_POSITION_NED'),
                           global_ns=state.received_monotonic_ns.get('GLOBAL_POSITION_INT'),
                           setpoint_ns=getattr(self, '_direct_last_setpoint_ns', None))
            t_write = time.monotonic_ns()
            proof_age_ns = self.scope['handover']['max_proof_age_ms'] * 1_000_000
            if any(type(source_ns) is not int or not 0 <= t_write - source_ns <= proof_age_ns
                   for source_ns in sources.values()):
                self.abort('entry_proof_stale_at_dispatch', stream_ages_ms=stream_ages)
            self.dispatched = True
            self.connection.mav.command_long_send(*args)
            self.mark('phase_cell_native_write', frame_id=str(now), stream_ages_ms=stream_ages,
                      stream_bounds_ms=dict(CONTROL_STREAM_BOUNDS_MS), attempt=self._dispatch_attempt,
                      write_ns=t_write, mode_before=list(OFFBOARD), heartbeat_ns=heartbeat['receive_monotonic_ns'],
                      **sources)
            return
        t_write = time.monotonic_ns()
        timings = dict(getattr(self, '_dispatch_timings', None) or {})
        supersede_ns = getattr(self, '_dispatch_supersede_ns', None)
        if supersede_ns is not None:
            timings['write_ms'] = round((t_write - supersede_ns) / 1e6, 3)
            timings['total_ms'] = round((t_write - self.dispatch_frame_ns) / 1e6, 3)
        else:
            timings['write_ms'] = round((t_write - t_send_start) / 1e6, 3)
            timings['total_ms'] = round((now - self.dispatch_frame_ns) / 1e6, 3)
        self.dispatched = True
        self.mark('phase_cell_native_write', frame_id=str(now), stream_ages_ms=stream_ages,
                  stream_bounds_ms=dict(CONTROL_STREAM_BOUNDS_MS),
                  attempt=getattr(self, '_dispatch_attempt', 1),
                  stage_timings_ms=timings)
        self.connection.mav.command_long_send(*args)

    def _rtl_moving(self):
        return self.full_pack and self.cell['action'] == 'return' and self.stage['command_speed_mps'] > 0

    def _cross_track_limit(self, along, *, allow_ground):
        stage = self.stage
        swept = getattr(self, '_swept_transit_cross_track_m', None)
        # HOME -> start only. From start through trigger/runout (or as soon as
        # velocity control starts), and at all native/entry reads, use the signed gate.
        if (swept is not None and not allow_ground and not self.crossing and not self.dispatched
                and self._rtl_moving() and 0 <= along < stage['start_along_m']):
            return max(stage['cross_track_m'], min(RTL_TRANSIT_CROSS_TRACK_M, swept))
        return stage['cross_track_m']

    def _read_control_frame(self, *, require_floor=False, allow_ground=False, abort_on_stale=True):
        self.check()
        self.reader.raise_if_failed()
        state, now = self.reader.latest_control_state(), time.monotonic_ns()
        args = dict(state=state, now_ns=now)
        local = self._fresh_sample('LOCAL_POSITION_NED', MAX_AGE_US / 1000, **args)
        global_row = self._fresh_sample('GLOBAL_POSITION_INT', MAX_AGE_US / 1000, **args)
        home = self._fresh_sample('HOME_POSITION', 3000, **args)
        hb = self._fresh_sample('HEARTBEAT', **args)
        ext = self._fresh_sample('EXTENDED_SYS_STATE', **args)
        wire = self._fresh_sample('BATTERY_STATUS', MAX_AGE_US / 1000, **args)
        samples = {
            'LOCAL_POSITION_NED': local,
            'GLOBAL_POSITION_INT': global_row,
            'HOME_POSITION': home,
            'HEARTBEAT': hb,
            'EXTENDED_SYS_STATE': ext,
            'BATTERY_STATUS': wire,
        }
        stream_ages = self._stream_ages_ms(state, now, samples)
        self._last_stream_ages_ms = stream_ages
        self._last_stream_ages_ns = now
        stale = [name for name, _ in CONTROL_STREAM_BOUNDS_MS if samples[name] is None]
        if stale:
            details = self._stale_details(stale, stream_ages)
            self._last_stale_info = details
            if abort_on_stale:
                self.abort(f"stale_control_frame:{details['stale_stream']}", **details)
            return None
        self._staging_stale_since = None
        self._last_stale_info = None
        # After touchdown PX4 re-sets HOME from the landing position (observed: lat/alt jump 66.8 s after the command in
        # land-h83-moving); the post-contact settle reads (allow_ground, landed) must not abort on that.
        on_ground = allow_ground and ext.get('landed_state') == 1
        if not on_ground and not self.provider._home(home, global_row):
            self.abort('same_home_datum_unverified', stream_ages_ms=stream_ages)
        if wire.get('id') != 0 or wire.get('fault_bitmask') != 0:
            self.abort('battery_veto', stream_ages_ms=stream_ages)
        pct = wire.get('battery_remaining')
        floor = self.scope.get('fault_floor_pct')
        minimum = self.scope['initial_battery']['nominal_floor_pct'] if self.full_pack else floor
        armed = bool(hb['base_mode'] & 128)
        settled_disarm = allow_ground and ext.get('landed_state') == 1 and not armed
        if (type(pct) is not int or not minimum <= pct <= 100
                or (floor is not None and require_floor and pct != floor and not settled_disarm)):
            self.abort('battery_floor', stream_ages_ms=stream_ages)
        control = bool(ext.get('vtol_state') == 3 and ext.get('landed_state') == 2 and armed)
        # Post-command only (allow_ground): the native descent reports landed_state 4 (LANDING) while still armed in the expected
        # AUTO mode, so mode loss must stay detectable (control_ok feeds tick()'s native_mode_lost_while_airborne check).
        landing_native = bool(allow_ground and armed and ext.get('vtol_state') == 3 and ext.get('landed_state') == 4)
        # After the native command (allow_ground) PX4 reports landed_state 4 (LANDING) while AUTO.LAND/RTL descends, then 1.
        if not control and not (allow_ground and ext.get('vtol_state') == 3 and ext.get('landed_state') in (1, 4)):
            self.abort('airborne_mc_unconfirmed', stream_ages_ms=stream_ages)
        point = (*self.site.terrain.local_from_wgs84(global_row['lat'] / 1e7, global_row['lon'] / 1e7),
                 global_row['alt'] / 1000)
        north, east, altitude = point
        if not all(map(finite, point)) or not all(finite(local.get(k)) for k in ('vx', 'vy', 'vz')):
            self.abort('nonfinite_position_or_velocity', stream_ages_ms=stream_ages)
        origin_alt = self.provider.home[2]
        a, b = self.direction
        along, cross = north * a + east * b, -north * b + east * a
        local_hrt = local['time_boot_ms'] * 1000
        gps = self._fresh_sample('GPS_RAW_INT', MAX_AGE_US / 1000, **args)
        clocks = (global_row['time_boot_ms'] * 1000, gps['time_usec'] if gps else local_hrt)
        vehicle_age_us = max((dt for clock in clocks if 0 <= (dt := clock - local_hrt) <= MAX_AGE_US), default=0)
        host_age_s = (now - local['receive_monotonic_ns']) / 1e9
        speed = hypot(local['vx'], local['vy'], local['vz']) + 2 * max(vehicle_age_us / 1e6, host_age_s)
        corridor = self.package.document['x1_planning']['corridor']
        radius = hypot(north, east)
        corridor_ok = (corridor['north_min_m'] <= north <= corridor['north_max_m']
                       and corridor['east_min_m'] <= east <= corridor['east_max_m']
                       and radius <= self.package.document['x1_planning']['max_distance_from_home_m'])
        safety = self.site.source['mission_compile_runtime']['safety_policy']
        centre = safety['geofence_center']
        fence_ne = self.site.terrain.local_from_wgs84(centre['latitude_deg'], centre['longitude_deg'])
        fence_ok = (hypot(north - fence_ne[0], east - fence_ne[1]) <= safety['geofence_radius_m']
                    and altitude - origin_alt <= safety['maximum_relative_altitude_m'])
        frame = StageFrame(radius, altitude - origin_alt, along, cross, local['vx'] * a + local['vy'] * b,
                           speed, px4_mode(hb['custom_mode']), control or landing_native, corridor_ok, fence_ok, pct,
                           cross_velocity_mps=-local['vx'] * b + local['vy'] * a)
        limit = self.stage['limit_along_m']
        speed = self.stage['command_speed_mps']
        lo = min(self.stage['start_along_m'], limit, 0)
        hi = max(self.stage['start_along_m'], limit, 0)
        beyond = (along < lo - self.stage['radius_tolerance_m'] or along > hi + self.stage['radius_tolerance_m']
                  or (self.crossing and not self.dispatched and (along > limit if speed > 0 else along < limit)))
        cross_limit = self._cross_track_limit(along, allow_ground=allow_ground)
        if not corridor_ok or not finite(cross) or abs(cross) > cross_limit or beyond:
            self.abort('route_fence', stream_ages_ms=stream_ages, along_m=along, cross_m=cross,
                       cross_limit_m=cross_limit, package_corridor_ok=corridor_ok, beyond=beyond)
        if not fence_ok:
            self.abort('geofence', stream_ages_ms=stream_ages)
        return frame, state, now, point, (local, global_row)

    def read_frame(self, *, require_floor=False, allow_ground=False, abort_on_stale=True):
        return self._read_control_frame(require_floor=require_floor, allow_ground=allow_ground,
                                        abort_on_stale=abort_on_stale)

    def _read_staging_frame(self, *, abort_on_stale=True):
        result = self._read_control_frame(abort_on_stale=abort_on_stale)
        if result is None:
            return None, None
        frame, _, now, point, (local, global_row) = result
        stream_ages = self._current_stream_ages_ms(now)
        local_ms, global_ms = local.get('time_boot_ms'), global_row.get('time_boot_ms')
        datum = dict(local_boot_ms=local_ms, global_boot_ms=global_ms, offset_bound_m=STAGING_DATUM_BOUND_M,
                     max_position_skew_ms=STAGING_POSITION_SKEW_MS)
        reason = None
        if (type(local_ms) is not int or type(global_ms) is not int or min(local_ms, global_ms) < 0
                or abs(local_ms - global_ms) > STAGING_POSITION_SKEW_MS):
            reason = 'staging_datum_position_skew'
        elif not all(finite(local.get(axis)) for axis in ('x', 'y', 'z')):
            reason = 'staging_datum_local_position_invalid'
        else:
            # DEM-local N/E and AMSL minus the DEM pad elevation are the gate's
            # positions. PX4's local NED controller uses a different origin.
            datum.update(north_offset_m=point[0] - local['x'], east_offset_m=point[1] - local['y'],
                         height_offset_m=frame.height_m + local['z'])
            if (hypot(datum['north_offset_m'], datum['east_offset_m']) > STAGING_DATUM_BOUND_M
                    or abs(datum['height_offset_m']) > STAGING_DATUM_BOUND_M):
                reason = 'staging_datum_offset_exceeds_bound'
        if reason:
            self.mark('phase_cell_stage_datum_rejected', reason=reason, stream_ages_ms=stream_ages, **datum)
            self.abort(reason, stream_ages_ms=stream_ages)
        return frame, datum

    def read_staging_frame(self):
        return self._read_staging_frame(abort_on_stale=True)

    def _integral_state(self):
        state = getattr(self, '_staging_integral', None)
        if state is None:
            state = StagingIntegralState()
            self._staging_integral = state
        return state

    def _integral_snapshot(self):
        state = self._integral_state()
        return dict(
            height_z_m=state.height_z_m,
            height_m=-state.height_z_m,
            along_m=state.along_m,
            cross_m=state.cross_m,
            bound_m=STAGING_INTEGRAL_BOUND_M,
            ki_per_s=STAGING_INTEGRAL_KI_PER_S,
            clamped=state.clamped,
            resets=state.resets,
            last_reset_reason=state.last_reset_reason,
        )

    def _reset_staging_integral(self, *, reason, axes='all', mode=None, previous_mode=None,
                                command_speed_mps=None, emit=True):
        state = self._integral_state()
        before = dict(height_z_m=state.height_z_m, along_m=state.along_m, cross_m=state.cross_m)
        if axes == 'all':
            state.height_z_m = 0.0
            state.along_m = 0.0
            state.cross_m = 0.0
            state.last_monotonic_s = None
            state.last_dt_s = 0.0
            state.clamped = False
            if mode is not None:
                state.last_mode = tuple(mode)
            state.last_speed_mps = command_speed_mps
        elif axes == 'horizontal':
            state.along_m = 0.0
            state.cross_m = 0.0
            state.clamped = abs(state.height_z_m) >= STAGING_INTEGRAL_BOUND_M
            if mode is not None:
                state.last_mode = tuple(mode)
            state.last_speed_mps = command_speed_mps
        else:
            raise ValueError(f'unknown staging integral axes: {axes}')
        state.resets += 1
        state.last_reset_reason = reason
        if emit:
            after = dict(height_z_m=state.height_z_m, along_m=state.along_m, cross_m=state.cross_m)
            self.mark(
                'phase_cell_stage_integral_reset',
                reason=reason,
                axes=axes,
                before=before,
                after=after,
                target_mode=list(mode) if mode is not None else None,
                previous_mode=list(previous_mode) if previous_mode is not None else None,
                command_speed_mps=command_speed_mps,
                resets=state.resets,
            )
        return state

    def _update_staging_integral(self, frame, *, target_along_m, target_height_m, command_speed_mps):
        state = self._integral_state()
        now_s = time.monotonic()
        if frame.mode != OFFBOARD:
            return self._reset_staging_integral(
                reason=f'mode_not_offboard:{list(frame.mode)}',
                axes='all',
                mode=frame.mode,
                previous_mode=state.last_mode,
                command_speed_mps=command_speed_mps,
            )
        if state.last_mode is not None and state.last_mode != frame.mode:
            self._reset_staging_integral(
                reason=f'mode_change:{list(state.last_mode)}->{list(frame.mode)}',
                axes='all',
                mode=frame.mode,
                previous_mode=state.last_mode,
                command_speed_mps=command_speed_mps,
            )
        state.last_mode = frame.mode

        # Reset horizontal (along/cross) integral whenever commanded speed changes (e.g. XY position
        # hold 0 -> XY velocity crossing). Keep height integral active across 0 -> speed because Z
        # remains position-controlled continuously during crossing; zeroing Z integral at crossing
        # start would inject a ~0.25 m downward step over a ~1 s crossing and breach +-0.16 m.
        if state.last_speed_mps is not None and state.last_speed_mps != command_speed_mps:
            self._reset_staging_integral(
                reason=f'speed_change:{state.last_speed_mps}->{command_speed_mps}',
                axes='horizontal',
                mode=frame.mode,
                command_speed_mps=command_speed_mps,
            )
        state.last_speed_mps = command_speed_mps

        if state.last_monotonic_s is None:
            state.last_monotonic_s = now_s
            state.last_dt_s = 0.0
            return state
        raw_dt = now_s - state.last_monotonic_s
        state.last_monotonic_s = now_s
        if not finite(raw_dt) or raw_dt <= 0.0:
            state.last_dt_s = 0.0
            return state
        dt = min(raw_dt, STAGING_INTEGRAL_MAX_DT_S)
        state.last_dt_s = dt

        # Height integral: frame.height_m = height_offset_m - local_z.
        # height_err = frame.height_m - target_height_m (negative when sagging below target).
        # Adding height_err * Ki * dt to NED z_cmd makes z_cmd more negative (commands higher).
        height_err = frame.height_m - target_height_m
        height_clamped = False
        if finite(height_err):
            next_z = state.height_z_m + height_err * STAGING_INTEGRAL_KI_PER_S * dt
            if abs(next_z) >= STAGING_INTEGRAL_BOUND_M:
                next_z = max(-STAGING_INTEGRAL_BOUND_M, min(STAGING_INTEGRAL_BOUND_M, next_z))
                height_clamped = True
            state.height_z_m = next_z

        # Horizontal (along/cross-track) integral: only active while holding XY position (speed == 0)
        # and near the horizontal target at low speed so long-range transits never wind up into the fence.
        horiz_clamped = False
        if command_speed_mps == 0:
            along_err = frame.along_m - target_along_m
            cross_err = frame.cross_m
            band = max(1.5 * self.stage['radius_tolerance_m'], STAGING_INTEGRAL_BOUND_M)
            if (finite(along_err) and finite(cross_err)
                    and abs(along_err) <= band
                    and abs(frame.along_velocity_mps) <= STAGING_HORIZONTAL_INTEGRAL_SPEED_MAX_MPS):
                next_along = state.along_m - along_err * STAGING_INTEGRAL_KI_PER_S * dt
                next_cross = state.cross_m - cross_err * STAGING_INTEGRAL_KI_PER_S * dt
                norm = hypot(next_along, next_cross)
                if norm >= STAGING_INTEGRAL_BOUND_M:
                    scale = STAGING_INTEGRAL_BOUND_M / norm
                    next_along *= scale
                    next_cross *= scale
                    horiz_clamped = True
                state.along_m = next_along
                state.cross_m = next_cross
        else:
            state.along_m = 0.0
            state.cross_m = 0.0

        state.clamped = height_clamped or horiz_clamped
        return state

    def send_setpoint(self, datum, along, speed, *, stream_ages_ms=None, stale_hold=False):
        # Always use PX4's local NED controller. For crossing, XY velocity and Z position are active.
        a, b = self.direction
        ignore_velocity = 8 | 16 | 32
        ignore_xy_position_and_vz = 1 | 2 | 32
        mask = (ignore_xy_position_and_vz if speed else ignore_velocity) | (64 | 128 | 256 | 2048)
        integral = self._integral_state()
        if integral.last_speed_mps is not None and integral.last_speed_mps != speed:
            self._reset_staging_integral(
                reason=f'speed_change:{integral.last_speed_mps}->{speed}',
                axes='horizontal',
                mode=integral.last_mode,
                command_speed_mps=speed,
            )
        if speed:
            north_corr, east_corr = 0.0, 0.0
        else:
            north_corr = a * integral.along_m - b * integral.cross_m
            east_corr = b * integral.along_m + a * integral.cross_m
        z_corr = integral.height_z_m
        position = (
            a * along - datum['north_offset_m'] + north_corr,
            b * along - datum['east_offset_m'] + east_corr,
            datum['height_offset_m'] - self.plan['target']['height_m'] + z_corr,
        )
        self.route.mav.set_position_target_local_ned_send(
            0, *self.target_peer, 1, mask, *position, a * speed, b * speed, 0, 0, 0, 0, atan2(b, a), 0,
        )
        ages = self._current_stream_ages_ms() if stream_ages_ms is None else stream_ages_ms
        extra = {'stale_hold': True} if stale_hold else {}
        self.mark(
            'phase_cell_stage_setpoint',
            position_ned_m=position,
            command_speed_mps=speed,
            stream_ages_ms=ages,
            integral_height_z_m=z_corr,
            integral_height_m=-z_corr,
            integral_along_m=0.0 if speed else integral.along_m,
            integral_cross_m=0.0 if speed else integral.cross_m,
            integral_correction_ned_m=(north_corr, east_corr, z_corr),
            integral_bound_m=STAGING_INTEGRAL_BOUND_M,
            integral_ki_per_s=STAGING_INTEGRAL_KI_PER_S,
            integral_dt_s=0.0 if stale_hold else integral.last_dt_s,
            integral_clamped=integral.clamped,
            **datum,
            **extra,
        )

    def stage_mode(self, mode, previous, *, hold=None, datum=None):
        self._reset_staging_integral(
            reason=f'mode_change:{list(previous)}->{list(mode)}',
            axes='all',
            mode=mode,
            previous_mode=previous,
            command_speed_mps=hold[1] if hold is not None else None,
        )
        sent = time.monotonic_ns()
        self.route.mav.command_long_send(*self.target_peer, MAV_CMD_DO_SET_MODE, 0, 1, *mode, 0, 0, 0, 0)
        ack = None
        if hold is None:
            ack = self.native.wait_ack(MAV_CMD_DO_SET_MODE, ACK_TIMEOUT_S, after_ns=sent)
        self.mark('phase_cell_stage_mode_send', requested=list(mode), before=previous, sent_ns=sent,
                  integral_state=self._integral_snapshot(),
                  stream_ages_ms=self._current_stream_ages_ms())
        deadline = time.monotonic() + CONFIRM_TIMEOUT_S
        while time.monotonic() < deadline:
            if hold is not None:
                next_frame, next_datum = self._read_staging_frame(abort_on_stale=False)
                if next_frame is None:
                    self._handle_staging_stale(phase='stage_mode_hold', deadline=deadline)
                    if datum is not None:
                        self.send_setpoint(datum, *hold, stale_hold=True)
                    ack = self.native.wait_ack(MAV_CMD_DO_SET_MODE, STREAM_PERIOD_S, after_ns=sent) or ack
                    ack_value = ack.get('result') if isinstance(ack, dict) else getattr(ack, 'result', None)
                    if ack_value not in (None, 0):
                        self.abort('staging_mode_ack_denied')
                    continue
                datum = next_datum
                self.send_setpoint(datum, *hold)
                ack = self.native.wait_ack(MAV_CMD_DO_SET_MODE, STREAM_PERIOD_S, after_ns=sent) or ack
            ack_value = ack.get('result') if isinstance(ack, dict) else getattr(ack, 'result', None)
            if ack_value not in (None, 0):
                self.abort('staging_mode_ack_denied')
            result = self._read_control_frame(abort_on_stale=False)
            if result is None:
                self._handle_staging_stale(phase='stage_mode_confirm', deadline=deadline)
                if hold is None:
                    time.sleep(STREAM_PERIOD_S)
                continue
            frame, state, now, *_ = result
            hb_stamp = state.received_monotonic_ns['HEARTBEAT']
            if ack_value == 0 and hb_stamp > sent and frame.mode == mode:
                self.mark('phase_cell_stage_mode_confirmed', mode=list(mode), ack_result=0,
                          heartbeat_ns=hb_stamp, frame=asdict(frame),
                          integral_state=self._integral_snapshot(),
                          stream_ages_ms=self._current_stream_ages_ms(now))
                return
            if hold is None:
                time.sleep(STREAM_PERIOD_S)
        self._abort_if_stale_at_deadline(phase='stage_mode')
        self.abort('staging_mode_unconfirmed')

    def start(self):
        stage, target = self.stage, self.plan['target']
        direct = self.scope.get('scenario_id') in DIRECT_RTL_SCENARIOS
        start, trigger, speed = (stage[k] for k in ('start_along_m', 'loiter_along_m', 'command_speed_mps'))
        runup = rtl_runup_screen(stage, target, self.scope['parameters'], direct=direct) if self._rtl_moving() else None
        settle = RtlStartSettle()
        if runup is not None:
            self.mark('phase_cell_staging_runup_screen', cell_id=self.cell.get('cell_id'), **runup)
            if runup['reason'] is not None:
                self.abort('staging_runup_infeasible', runup=runup)
        origin = self.clock()
        if origin is None:
            self.abort('staging_clock_missing')
        self.mark('scenario_clock_started', origin_boot_ms=origin)
        # The mode-confirm latency of the AUTO.LOITER hand-over is the HEARTBEAT period (~1.2 s at 1 Hz), which makes the
        # radius at the command frame of moving cells random (land-h85-moving: 1.03 s, land-h83-moving: 0.36 s). Ask PX4 for a
        # 10 Hz HEARTBEAT (MAV_CMD_SET_MESSAGE_INTERVAL); the request and the observed rate are recorded either way.
        if not direct:
            self.route.mav.command_long_send(*self.target_peer, MAV_CMD_SET_MESSAGE_INTERVAL, 0, 0, HEARTBEAT_INTERVAL_US,
                                             0, 0, 0, 0, 0)
            self.mark('phase_cell_heartbeat_interval_request', message_id=0, interval_us=HEARTBEAT_INTERVAL_US)
        deadline = time.monotonic() + stage['stage_deadline_s']
        self._staging_deadline = deadline
        self._staging_stale_since = None
        self._last_stale_info = None
        self._staging_integral = StagingIntegralState()
        while True:
            frame, datum = self._read_staging_frame(abort_on_stale=False)
            if frame is not None:
                break
            self._handle_staging_stale(phase='prestream_init', deadline=deadline)
            time.sleep(STREAM_PERIOD_S)
        until = time.monotonic() + PRESTREAM_S
        while time.monotonic() < until:
            self.send_setpoint(datum, start, 0, stale_hold=getattr(self, '_staging_stale_since', None) is not None)
            time.sleep(STREAM_PERIOD_S)
            next_frame, next_datum = self._read_staging_frame(abort_on_stale=False)
            if next_frame is None:
                self._handle_staging_stale(phase='prestream', deadline=deadline)
            else:
                frame, datum = next_frame, next_datum
        self.stage_mode(OFFBOARD, frame.mode, hold=(start, 0), datum=datum)
        fault_applied = fault_observed = False
        while time.monotonic() < deadline:
            next_frame, next_datum = self._read_staging_frame(abort_on_stale=False)
            if next_frame is None:
                settle.update(None, False)
                self._handle_staging_stale(phase='staging', deadline=deadline)
                integral = self._integral_state()
                integral.last_monotonic_s = None
                integral.last_dt_s = 0.0
                self.send_setpoint(datum, start, speed if self.crossing else 0, stale_hold=True)
                time.sleep(STREAM_PERIOD_S)
                continue
            frame, datum = next_frame, next_datum
            if frame.mode != OFFBOARD:
                self._reset_staging_integral(
                    reason=f'mode_lost:{list(frame.mode)}',
                    axes='all',
                    mode=frame.mode,
                    previous_mode=OFFBOARD,
                )
                self.abort('offboard_control_lost')
            clock = self.clock()
            if clock is None or clock < origin:
                self.abort('staging_clock_reset')
            elapsed = clock - origin
            if self.full_pack:
                battery_ready = elapsed >= self.scope['initial_battery']['staging_not_before_ms']
            else:
                fault = self.faults[0]
                if elapsed >= fault.end_ms:
                    self.abort('battery_fault_window_expired')
                if not fault_applied and elapsed >= fault.at_ms:
                    # Keep PX4's OFFBOARD stream live while the scoped parameter write runs.
                    self.start_fault(origin)
                    fault_applied = True
                if fault_applied and not fault_observed and frame.battery_pct == self.scope['fault_floor_pct']:
                    fault_observed = self.provider.generation == 1 and self.provider.parameters is not None
                    if fault_observed:
                        self.mark('phase_cell_fault_observed', generation=1, battery_pct=frame.battery_pct,
                                  boot_ms=clock, parameter_sha256=self.provider.parameters.parameter_sha256)
                if fault_observed and frame.battery_pct != self.scope['fault_floor_pct']:
                    self.abort('battery_floor')
                battery_ready = fault_observed
            at_start = (abs(frame.along_m - start) <= stage['radius_tolerance_m']
                        and abs(frame.height_m - target['height_m']) <= stage['height_tolerance_m'])
            if speed and not self.crossing:
                ready = battery_ready and at_start
                if runup is not None:
                    # The widened signed position window is not usable run-up.
                    # Require strict cross-track and enough actual distance before mode send.
                    pose_ms = datum['local_boot_ms']
                    eligible = (ready and abs(frame.cross_m) <= stage['cross_track_m']
                                and frame.along_m <= runup['nominal_latest_start_m']
                                and all(finite(v) and abs(v) <= RTL_START_SETTLE_MPS for v in (
                                    frame.along_velocity_mps, frame.cross_velocity_mps)))
                    ready = settle.update(pose_ms, eligible)
                    if ready:
                        self.mark('phase_cell_stage_settled', first_boot_ms=settle.since_ms, boot_ms=pose_ms,
                                  dwell_ms=pose_ms - settle.since_ms, frame=asdict(frame))
                if ready:
                    self.crossing = True
            # Legacy cells lead the trigger to account for LOITER mode-confirm latency.
            # Direct RTL uses the nominal crossing and checks the entry state before writing.
            lead = 0 if direct else abs(speed) * LOITER_HANDOVER_LEAD_S
            crossed = frame.along_m + lead >= trigger if speed > 0 else frame.along_m - lead <= trigger
            if battery_ready and ((self.crossing and crossed) or (not speed and at_start)):
                if direct:
                    self.mark('phase_cell_direct_rtl_trigger', cell_id=self.cell['cell_id'], frame=asdict(frame))
                    self._direct_last_setpoint_ns = time.monotonic_ns()
                    self.send_setpoint(datum, start, speed)
                elif runup is not None:
                    self.mark('phase_cell_loiter_trigger', cell_id=self.cell.get('cell_id'),
                              lead_s=runup['lead_s'], lead_m=lead, command_speed_mps=speed,
                              command_margin_mps=runup['command_margin_mps'], frame=asdict(frame))
                if not direct:
                    self.stage_mode(AUTO_LOITER, frame.mode)
                self.dispatch(origin)
                return
            cmd_speed = speed if self.crossing else 0
            self._update_staging_integral(
                frame,
                target_along_m=start,
                target_height_m=target['height_m'],
                command_speed_mps=cmd_speed,
            )
            self.send_setpoint(datum, start, cmd_speed)
            time.sleep(STREAM_PERIOD_S)
        self._abort_if_stale_at_deadline(phase='staging')
        self.abort('staging_deadline')

    def start_fault(self, origin):
        def record(row):
            self.record(row)
        # The timeline starts at staging origin and executes the original offset once.
        self.worker.start(self.faults, self.clock, self.transport, record, origin_ms=origin)

    def dispatch(self, origin):
        # Warm wire-v2 tokenizer and extract static inputs BEFORE taking the proof frame
        # so the pinned 500 ms freshness window only covers frame-dependent checks.
        direct = self.scope.get('scenario_id') in DIRECT_RTL_SCENARIOS
        if not direct:  # prepare() already warmed the tokenizer before starting the OFFBOARD stream.
            self._warm_wire_v2()
        floor = self.scope.get('fault_floor_pct')
        pad_radius = self.scope['pad']['radius_m']
        target = self.plan['target']
        action = self.cell['action']
        cell_id = self.cell.get('cell_id')
        budget = self.package.document.get('budget')
        wire_q = (budget['reserve_energy_wh'], budget['reserve_time_s']) if budget is not None else None
        wire_task = 'Measure the reviewed Iowa SITL phase cell.'
        is_stationary = self.stage['command_speed_mps'] == 0
        max_attempts = DISPATCH_MAX_ATTEMPTS if is_stationary else 1
        deadline = getattr(self, '_staging_deadline', None)
        max_age_ns = MAX_AGE_US * 1000

        for attempt in range(1, max_attempts + 1):
            # Let the persistent uORB poller commit a fresh raw-voltage/reset sample BEFORE the proof frame is taken
            # (0 ms when already fresh; bounded wait; never accepts a stale/missing sample: FrameStamp.age still vetoes).
            wait_fresh = getattr(self.provider, 'wait_for_fresh_uorb', None)
            if callable(wait_fresh) and not direct:
                wait_fresh()
            t_start = time.monotonic_ns()
            if is_stationary and attempt < max_attempts:
                # A slow stream (HEARTBEAT is 1 Hz with jitter: its age exceeds the 1500 ms bound ~5-10% of the time) is not
                # an abort for a stationary cell BEFORE the point of no return: wait one stream period and re-take the frame.
                result = self.read_frame(require_floor=True, abort_on_stale=False)
                if result is None:
                    self.mark('phase_cell_dispatch_retry', attempt=attempt, reason='stale_control_frame',
                              **dict(self._last_stale_info or {}))
                    time.sleep(STREAM_PERIOD_S)
                    continue
                frame, state, now, point, _ = result
            else:
                frame, state, now, point, _ = self.read_frame(require_floor=True)
            t_frame = time.monotonic_ns()
            stream_ages = self._current_stream_ages_ms(now, state)
            reason = stage_rejection(frame, self.stage, self.cell, target,
                                     floor=floor, pad_radius=pad_radius, direct=direct)
            evidence, gap = self.provider.evidence(state, now, point)
            t_evidence = time.monotonic_ns()
            stamp = path = truth = raw = battery = reading = None
            if evidence is not None:
                stamp, path, truth, raw, battery, reading = evidence
                if reason in (None, 'loiter_transition_removed_target_speed', 'entry_speed_mps_miss'):
                    frame = replace(frame, speed_upper_mps=path.ground_speed_upper_mps)
                    reason = stage_rejection(frame, self.stage, self.cell, target,
                                             floor=floor, pad_radius=pad_radius, direct=direct)
                if action not in path.verified_native_actions:
                    reason = reason or 'native_action_readback_unverified'
                if action == 'land-now' and (
                    max(frame.radius_m, hypot(*truth.truth_ne_amsl[:2])) + truth.residual_m + 1 + 5
                    >= pad_radius
                ):
                    reason = reason or 'same_datum_pad_sweep'
            else:
                reason = reason or gap
            active_budget = budget if budget is not None else self.package.document['budget']
            active_q = wire_q if wire_q is not None else (
                active_budget['reserve_energy_wh'], active_budget['reserve_time_s'],
            )
            boot_ms = self.clock()
            elapsed_s = boot_ms / 1000 if type(boot_ms) is int and boot_ms >= origin else None
            if battery is not None:
                reason = reason or reserve_rejection(
                    elapsed_s=elapsed_s, battery_lower_wh=battery.b[0],
                    counter_used_wh=reading.used_wh_upper, stage=self.stage,
                    budget=active_budget, scope=self.scope,
                )
            if self.scope.get('scenario_id') in PREDICTION_GATE_SCENARIOS:
                self.mark('phase_cell_staged_reserve', frame_id=stamp.frame_id if stamp else str(now),
                          frame_hrt_us=stamp.hrt_us if stamp else None, allowed=reason is None, reason=reason,
                          energy_gate=energy_gate_frame(self.scope, self.stage, active_budget,
                              battery.b[0] if battery is not None else None,
                              reading.used_wh_upper if reading is not None else None))
            if reason == 'energy_reserve' and battery is not None and reading is not None:
                # Read-only observation: the measured values behind the fail-closed energy gate.
                required = battery_sufficiency_required_wh(self.scope, active_budget, self.stage)
                used = Fraction(str(reading.used_wh_upper))
                self.mark('phase_cell_energy_reserve_rejection', frame_id=stamp.frame_id, frame_hrt_us=stamp.hrt_us,
                          parameter_sha256=stamp.parameter_sha256, generation=stamp.fault_generation,
                          battery=asdict(raw), battery_wh=battery.b, counter=asdict(reading), elapsed_s=elapsed_s,
                          required_wh=None if required is None else float(required),
                          remaining_wh=float(Fraction(str(battery.b[0])) - used),
                          shortfall_wh=None if required is None else float(required - (Fraction(str(battery.b[0])) - used)))
            t_reserve = time.monotonic_ns()
            request = render_x1_request(
                task=wire_task,
                base_request={'request_id': str(now)},
                wire=VisibleTicketFacts(b=battery.b if battery else None, q=active_q),
            )
            t_wire = time.monotonic_ns()
            frame_dict = asdict(frame)
            counter_dict = asdict(reading) if reading is not None else None
            t_pre_decision = time.monotonic_ns()
            elapsed_ns = t_pre_decision - now
            stage_timings = {
                'frame_ms': round((t_frame - t_start) / 1e6, 3),
                'evidence_ms': round((t_evidence - t_frame) / 1e6, 3),
                'reserve_ms': round((t_reserve - t_evidence) / 1e6, 3),
                'wire_ms': round((t_wire - t_reserve) / 1e6, 3),
                'elapsed_to_decision_ms': round(elapsed_ns / 1e6, 3),
            }
            stale_before_supersede = reason is None and not 0 <= elapsed_ns <= max_age_ns
            if stale_before_supersede:
                deadline_reached = deadline is not None and time.monotonic() >= deadline
                if is_stationary and attempt < max_attempts and not deadline_reached:
                    # Discard this attempt BEFORE claiming route ownership or emitting
                    # single-shot decision/supersede markers; re-take a fresh frame in LOITER.
                    self.mark(
                        'phase_cell_dispatch_retry',
                        attempt=attempt,
                        max_attempts=max_attempts,
                        frame_id=str(now),
                        cell_id=cell_id,
                        action=action,
                        stationary=True,
                        reason='entry_proof_stale_at_dispatch',
                        elapsed_ms=round(elapsed_ns / 1e6, 3),
                        budget_ms=MAX_AGE_US / 1000,
                        stage_timings_ms=dict(stage_timings),
                        stream_ages_ms=stream_ages,
                    )
                    continue

            if evidence is not None:
                self.mark('scenario_sitl_electrical_counter', status='bound', applies=False,
                          generation=stamp.fault_generation, basis='ASSUMED_SIM', scope='SITL-only',
                          bounds_sha256=self.provider.electrical_bounds.sha256,
                          review_sha256=self.provider.electrical_bounds.review_sha256,
                          frame_id=stamp.frame_id, frame_received_us=stamp.received_us,
                          frame_hrt_us=stamp.hrt_us, parameter_sha256=stamp.parameter_sha256,
                          raw_voltage_v=raw.voltage_v, raw_voltage_source_us=raw.source_us,
                          counter=counter_dict)
            self.mark('phase_cell_wire_v2', request=dict(request.request), user_content=request.user_content,
                      frame_id=str(now), gaps={'l': ['new_scope_has_no_approved_coverage'],
                                              **({'b': [gap]} if gap else {})})
            self.mark('phase_cell_decision', frame=frame_dict, frame_id=str(now),
                      cell_id=cell_id if cell_id is not None else self.cell['cell_id'],
                      allowed=reason is None, reason=reason, action=action, origin_boot_ms=origin,
                      elapsed_s=elapsed_s, battery_lower_wh=battery.b[0] if battery else None,
                      counter_used_wh=reading.used_wh_upper if reading else None,
                      attempt=attempt, max_attempts=max_attempts,
                      stage_timings_ms=dict(stage_timings), stream_ages_ms=stream_ages)
            t_decision = time.monotonic_ns()
            stage_timings['decision_ms'] = round((t_decision - t_wire) / 1e6, 3)
            if reason:
                self.abort(reason, stream_ages_ms=stream_ages, attempt=attempt,
                           max_attempts=max_attempts, stage_timings_ms=dict(stage_timings))
            post_decision_ns = t_decision - now
            if stale_before_supersede or not 0 <= post_decision_ns <= max_age_ns:
                deadline_reached = deadline is not None and time.monotonic() >= deadline
                self.abort('entry_proof_stale_at_dispatch', stream_ages_ms=stream_ages,
                           attempt=attempt, max_attempts=max_attempts, stationary=is_stationary,
                           elapsed_ms=round(post_decision_ns / 1e6, 3), budget_ms=MAX_AGE_US / 1000,
                           staging_deadline_reached=deadline_reached,
                           stage_timings_ms=dict(stage_timings))
            if self.dispatched or self.route_gate.owner is not None or not self.native.claim():
                self.abort('route_ownership_unavailable', stream_ages_ms=stream_ages,
                           attempt=attempt, stage_timings_ms=dict(stage_timings))
            t_supersede = time.monotonic_ns()
            stage_timings['supersede_ms'] = round((t_supersede - t_decision) / 1e6, 3)
            stage_timings['elapsed_to_supersede_ms'] = round((t_supersede - now) / 1e6, 3)
            self.mark('collector_route_superseded', owner=self.route_gate.owner, step_index=0,
                      phase='phase_cell', attempt=attempt, stage_timings_ms=dict(stage_timings))
            if not 0 <= time.monotonic_ns() - now <= max_age_ns:
                self.abort('entry_proof_stale_at_dispatch', stream_ages_ms=stream_ages,
                           attempt=attempt, max_attempts=max_attempts,
                           stage_timings_ms=dict(stage_timings))
            self.dispatch_frame_ns, self.dispatch_origin_ms = now, origin
            self._dispatch_timings = dict(stage_timings)
            self._dispatch_supersede_ns = t_supersede
            self._dispatch_attempt = attempt
            receipt = self.native.rtl() if action == 'return' else self.native.land()
            if receipt.ack_result != 0:
                self.abort('native_ack_not_accepted', stream_ages_ms=stream_ages)
            return

    def tick(self, *_args, **_kwargs):
        if not self.dispatched:
            return
        self.native.poll()
        frame, *_ = self.read_frame(require_floor=True, allow_ground=True)
        if (self.native.confirmed('return', 'land-now') and frame.control_ok
                and tuple(self.native.pending['expected_mode']) != frame.mode):
            self.abort('native_mode_lost_while_airborne')

    def finish_native(self, *args, check=lambda: None, **kwargs):
        landing = super().finish_native(*args, check=check, **kwargs)
        start_ms = self.clock()
        if start_ms is None:
            self.abort('settle_clock_missing')
        start_ns = time.monotonic_ns()
        deadline = time.monotonic() + CONFIRM_TIMEOUT_S + TOUCHDOWN_SETTLE_S
        while time.monotonic() < deadline:
            check()
            self.tick()
            current_ms = self.clock()
            if current_ms is None or current_ms < start_ms or self.native.landed() is None:
                self.abort('settle_contact_or_clock_lost')
            if current_ms - start_ms >= TOUCHDOWN_SETTLE_S * 1000:
                self.mark('phase_cell_settle', start_ns=start_ns, end_ns=time.monotonic_ns(),
                          start_boot_ms=start_ms, end_boot_ms=current_ms)
                # The persistent ESC reader lags the control clock (0.56 s in land-h85-hover under load); the archive verifier
                # requires the raw ESC chain to reach the settle end within MAX_AGE_US, so let it drain before closing.
                time.sleep(ESC_TAIL_DRAIN_S)
                self.landing = landing
                return landing
            time.sleep(STREAM_PERIOD_S)
        self.abort('settle_deadline')

    def close(self, *, completed=False):
        if self._closed:
            return
        self._closed = True
        try:
            self.worker.close(completed=completed, terminal_native_return=bool(self.landing))
        finally:
            self.provider.close()
