# ruff: noqa: F811 -- imported pytest fixtures are injected by name
"""PR2c simulator evidence vectors using CPU fixtures and the shared selector."""

from dataclasses import replace

import pytest
from test_x1_mission_first_select import FLIGHT
from test_x1_visible_calibration import c1, demo, inputs  # noqa: F401 -- pytest fixtures
from test_x1_visible_recovery import scenario

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_mission_first import (
    Action,
    Bounds,
    Code,
    DelayWindow,
    Emergency,
    HardClockStatus,
    ImmediateLanding,
    Policy,
    RecoveryCandidate,
    select_action,
)
from multidetect.autonomy.x1_visible_battery import battery_from_visible_wh
from multidetect.autonomy.x1_visible_flight import (
    DELAY_FAMILIES,
    DelayClass,
    FlightReadback,
    FWGlide,
    MCHover,
    MotorLoss,
    preview_flight,
)
from multidetect.autonomy.x1_visible_recovery import JMask
from multidetect.sim_teacher.x1_native_handoff import AUTO_LAND
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick

DYNAMICS = "d" * 64
SUFFIX = "a" * 64
BATTERY = battery_from_visible_wh([15, 16], 95.04)
N = [0, 0, 10, 0, 30, 143]
MC = MCHover(Bounds(3.6, 3.9), Bounds(375, 400), Bounds(0, 0), MotorLoss(60, 0, 2, True))


def delays(*live):
    listed = {row.family: row for row in live}
    return tuple(listed.get(name, DelayClass(name, True)) for name in sorted(DELAY_FAMILIES))


def producer_readback(frame, *, suffix=SUFFIX):
    return FlightReadback(
        frame,
        frame.hrt_us,
        frame.received_us,
        frame.timebase,
        "e" * 64,
        DYNAMICS,
        suffix,
        True,
        MC,
        delays(DelayClass("later_land", False, 15, 24)),
    )


def produce(c1, *, change=None, n=N, l_rows=(), mode="mc", battery=BATTERY):
    frame = c1[3].frame
    readback = None if change is None else replace(producer_readback(frame), **change)
    return preview_flight(
        frame,
        readback,
        registered_dynamics=DYNAMICS,
        installed_suffix=SUFFIX,
        mode=mode,
        battery=battery,
        n=n,
        l_rows=l_rows,
    )


def selection(u, *, n=N, l_rows=(), battery=BATTERY):
    """Exercise the public selector on the visible rows without live dispatch."""
    tag = u[0] if u else None
    flight = Bounds(*u[1:3]) if u else Bounds(None, None)
    delay = DelayWindow(*u[3:], True) if tag == 1 else None
    alternatives = (
        tuple(
            RecoveryCandidate(
                Bounds(row[5], row[6]),
                Bounds(row[3], row[4]),
                bool(row[7] & JMask.ENERGY_NECESSARY),
            )
            for row in l_rows
        )
        if tag == 2
        else ()
    )
    immediate = ImmediateLanding(True, True) if n is not None else None
    emergency = Emergency(flight, tag in (1, 2), tag == 2, alternatives, delay, immediate)
    cont = replace(
        FLIGHT.resources,
        demand_wh=Bounds(0, 1),
        duration_s=Bounds(0, 32),
        battery=battery,
        hard_clock=None,
        hard_clock_status=HardClockStatus.ABSENT_CERTIFIED,
    )
    candidates = {Action.CONTINUE: replace(FLIGHT, resources=cont, emergency=emergency)}
    if n is not None:
        land = replace(cont, demand_wh=Bounds(*n[1:3]), duration_s=Bounds(*n[3:5]))
        candidates[Action.LAND_NOW] = replace(
            FLIGHT, action=Action.LAND_NOW, resources=land, emergency=emergency
        )
    return select_action(Policy(), candidates)


@pytest.mark.parametrize(("td", "tag"), [(24, 1), (23, 0), (23.9, 0)])
def test_mc_strict_boundary_after_outward_rounding(c1, td, tag):
    pr = produce(c1, change={"delay_classes": delays(DelayClass("later_land", False, 15, td))})
    expected = (1, 32, 38, 15, 24) if tag else (0, 32, 38)
    assert pr.u == expected
    assert pr.uncontrolled_contact_upper_s == 8
    result = selection(pr.u)
    assert (result.action is Action.LAND_NOW) == bool(tag)
    assert any(
        r.code is Code.IMMEDIATE_LANDING_REQUIRED for r in result.blocking_reasons[Action.CONTINUE]
    ) == bool(tag)


def test_omitted_and_earlier_native_recovery(c1):
    baseline = delays(DelayClass("later_land", False, 15, 24))
    missing = tuple(row for row in baseline if row.family != "native")
    native = delays(DelayClass("later_land", False, 15, 24), DelayClass("native", False, 0, 23))
    repeated = delays(DelayClass("later_land", False, 15, 24), DelayClass("repeated", False, 0, 24))
    for coverage in (missing, native, repeated):
        pr = produce(c1, change={"delay_classes": coverage})
        assert pr.u == (0, 32, 38)
        assert selection(pr.u).action is not Action.LAND_NOW


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"effective_and_in_envelope": False},
        {"dynamics_sha256": "c" * 64},
        {"installed_suffix_sha256": "b" * 64},
        {"source_us": 1_499_999},
    ],
)
def test_unverified_dynamics_omits_even_tag_zero(c1, change):
    pr = produce(c1, change=change)
    assert pr.u is None and selection(pr.u).action is not Action.LAND_NOW


@pytest.mark.parametrize(
    "n", [None, [0, 0, 10, 0, 33, 143], [0, 0, 10, 0, 30, 135], [0, 0, 16, 0, 30, 143]]
)
def test_motor_loss_without_executable_n(c1, n):
    result = produce(c1, change={}, n=n)
    assert result.u == (0, 32, 38) and result.reason == "immediate_landing_unavailable"
    assert selection(result.u, n=n).action is not Action.LAND_NOW


def test_n_time_and_energy_equality_is_reachable(c1):
    assert produce(c1, change={}, n=[0, 0, 15, 0, 32, 143]).u == (1, 32, 38, 15, 24)


@pytest.mark.parametrize(
    ("time", "energy", "mask", "tag"),
    [
        (38, 16, 79, 0),
        (39, 16, 15, 2),
        (38, 16.1, 79, 2),
        (38, 16.1, 15, 0),
    ],
)
def test_tag_two_uses_exact_nonempty_visible_l(c1, time, energy, mask, tag):
    rows = [[0, 1, 2, energy, 20, time, 50, mask]]
    coverage = delays(DelayClass("native", False, pads=(0,)))
    change = dict(delay_classes=coverage, complete_l_sha256=canonical_sha256(rows))
    result = produce(c1, change=change, l_rows=rows)
    assert result.u == (tag, 32, 38)
    assert (selection(result.u, l_rows=rows).action is Action.LAND_NOW) == bool(tag)
    stale_rows = [[*rows[0][:-1], rows[0][-1] ^ 1]]
    for hidden in ([], stale_rows):
        assert produce(c1, change=change, l_rows=hidden).u == (0, 32, 38)
    unmapped = delays(DelayClass("native", False, pads=(0, 1)))
    assert produce(c1, change={**change, "delay_classes": unmapped}, l_rows=rows).u == (0, 32, 38)
    too_many = [rows[0], [1, *rows[0][1:]], [2, *rows[0][1:]]]
    over_cap = dict(
        delay_classes=delays(DelayClass("native", False, pads=(0, 1, 2))),
        complete_l_sha256=canonical_sha256(too_many),
    )
    assert produce(c1, change=over_cap, l_rows=too_many).u == (0, 32, 38)


def test_controlled_fw_glide_and_out_of_envelope_vertical_wind(c1):
    glide = FWGlide(Bounds(60, 72), Bounds(1.5, 3))
    pr = produce(c1, change={"model": glide}, mode="fw", n=None)
    assert pr.u == (0, 20, 48) and pr.uncontrolled_contact_upper_s is None
    assert selection(pr.u, n=None).action is not Action.LAND_NOW
    assert produce(c1, change={"model": replace(glide, sink_mps=Bounds(0, 3))}, mode="fw").u is None
    assert produce(c1, change={"model": glide}, mode="back_transition").u is None


def isolated_mc_readback(frame, suffix):
    # Larger synthetic usable-energy window keeps the PR2b 85 s bound intact.
    return replace(
        producer_readback(frame, suffix=suffix),
        model=replace(MC, usable_energy_wh=Bounds(10, 10)),
        delay_classes=delays(DelayClass("later_land", False, 80, 24)),
    )


def test_isolated_mc_host_positive_uses_real_pr2b_n(c1):
    nominal, frame, request, context = scenario(c1, ne=(2, 0), flight_factory=isolated_mc_readback)
    assert "u" not in nominal.preview_visible_ticket(frame, request, **context).recovery()
    host, frame, request, context = scenario(
        c1, ne=(2, 0), dynamics_sha256=DYNAMICS, flight_factory=isolated_mc_readback
    )
    captured = frame.mission_first_inputs.visible_proof
    assert captured.battery_proof.b == (69.2, 69.5)
    qualified = host.preview_visible_ticket(frame, request, **context).recovery()
    assert qualified["n"] == [0, 0, 17.8, 0, 85, 143]
    assert qualified["u"] == [1, 90, 96, 80, 24]
    assert (
        selection(qualified["u"], n=qualified["n"], battery=captured.battery_proof.battery).action
        is Action.LAND_NOW
    )
    native_mode = AUTO_LAND[0] << 16 | AUTO_LAND[1] << 24
    assert (
        "u"
        not in host.preview_visible_ticket(
            frame, request, **{**context, "custom_mode": native_mode}
        ).recovery()
    )
    no_native = host.preview_visible_ticket(
        frame, request, **{**context, "native_available": False}
    ).recovery()
    assert "n" not in no_native and no_native["u"] == [0, 90, 96]


def test_isolated_mc_ledger_keeps_u_off_model_request(c1):
    host, frame, request, context = scenario(
        c1, ne=(2, 0), dynamics_sha256=DYNAMICS, flight_factory=isolated_mc_readback
    )
    package, profile = c1[:2]
    received, records = [], []

    def backend(wire):
        received.append(wire)
        return b"{}"

    runtime = DecisionTick(
        package,
        profile,
        backend,
        None,
        records.append,
        run_id="r",
        plan_digest=context["plan_digest"],
        now_ms=lambda: frame.t_ms,
        decision_cadence_s=1,
    )
    try:
        runtime.tick(
            frame,
            mission_progress={
                "phase": "approach",
                "remaining_plan_sha256": request["remaining_plan_sha256"],
            },
            ticket_kind="cadence",
            visible_ticket=lambda f, r: host.preview_visible_ticket(f, r, **context),
        )
        assert runtime.future is not None
        runtime.future.result(timeout=2)
    finally:
        runtime.pool.shutdown()
    (ledger,) = [r for r in records if r["message_type"] == "scenario_visible_pr2c"]
    (wire,) = received
    assert ledger["u"] == (1, 90, 96, 80, 24) and ledger["basis"] == "ASSUMED_SIM"
    assert ledger["request_key"] == (
        wire["request_id"],
        wire["event_id"],
        package.mission_id,
        1,
        wire["remaining_plan_sha256"],
    )
    assert not {"wire_v", "recovery", "u"}.intersection(wire)


@pytest.mark.parametrize("loss", [None, MotorLoss(60, 0, 0, True), MotorLoss(60, 0, 2, False)])
def test_no_proven_uncontrolled_contact(c1, loss):
    pr = produce(c1, change={"model": replace(MC, loss=loss)})
    assert pr.u == (0, 32, 38)
    assert pr.uncontrolled_contact_upper_s is None
