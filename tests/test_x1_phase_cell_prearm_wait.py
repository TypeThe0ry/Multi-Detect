"""The extended startup wait is pre-command only and preserves every anchor gate."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from scripts import x1_phase_cell_scenario as scenario_module


def _instance(truth, electrical, *, truth_exited_us=None):
    emitted = []
    instance = object.__new__(scenario_module.PhaseCellScenario)
    instance.runtime = ("docker", "container", "world")
    instance.target_peer = (1, 1)
    instance.scope = {"parameters": {}, "scope_sha256": "scope"}
    instance.faults = []
    instance.full_pack = False
    instance.record = lambda *args, **kwargs: None
    instance._warm_wire_v2 = lambda: None
    instance.transport = SimpleNamespace(prepare=lambda *args: None, command=lambda *args: None,
                                         _get_param=None)
    provider = SimpleNamespace(
        identity=SimpleNamespace(px4_revision="revision", boot="boot"), guards={},
        parameters=SimpleNamespace(), lock=nullcontext(), _truth_samples=truth,
        _electrical=electrical, _truth_exited_us=truth_exited_us,
        _truth_thread_state=lambda: {
            "started_us": 1, "exited_us": truth_exited_us, "alive": False,
            "exception": {"type": "OSError", "message": "stream closed"},
            "trace_error": None, "container_id": "container",
        },
        prepare=lambda **kwargs: None)
    instance.provider = provider
    instance.mark = lambda kind, **fields: emitted.append((kind, fields))
    instance.abort = lambda reason, **fields: (_ for _ in ()).throw(
        scenario_module.PhaseAbort(reason)
    )
    return instance, emitted


def _clock(monkeypatch, elapsed, sleep):
    monkeypatch.setattr(scenario_module, "time", SimpleNamespace(
        monotonic=lambda: elapsed[0], monotonic_ns=lambda: 0, sleep=sleep))
    monkeypatch.setattr(scenario_module, "wind_baseline", lambda _: (None, (0, 0, 0)))


def test_prearm_anchor_wait_accepts_late_truth_and_esc_without_relaxing_predicates(monkeypatch):
    assert scenario_module.PREARM_ANCHOR_TIMEOUT_S == 90.0
    assert scenario_module.CONFIRM_TIMEOUT_S == 10.0  # Native handoff confirmation is untouched.
    elapsed = [0.0]
    truth = []
    electrical = SimpleNamespace(_prearm=False, _invalid=False, _boot="boot")

    def sleep(_):
        elapsed[0] += 5.0
        if elapsed[0] >= 30.0:
            electrical._prearm = True
            truth[:] = [SimpleNamespace(row=dict(vx=0.0, vy=0.0, vz=0.0, timestamp=123))]

    _clock(monkeypatch, elapsed, sleep)
    instance, emitted = _instance(truth, electrical)
    instance.prepare()

    assert elapsed[0] == 30.0
    assert len(emitted) == 1 and emitted[0][0] == "phase_cell_prearm"
    assert emitted[0][1]["truth_hrt_us"] == 123
    assert electrical._prearm and not electrical._invalid


def test_prearm_anchor_wait_times_out_at_new_bound_with_original_abort(monkeypatch):
    elapsed = [0.0]
    truth = []
    electrical = SimpleNamespace(_prearm=False, _invalid=False, _boot="boot")

    def sleep(_):
        elapsed[0] += 5.0

    _clock(monkeypatch, elapsed, sleep)
    instance, _ = _instance(truth, electrical)

    with pytest.raises(scenario_module.PhaseAbort, match="stationary_prearm_truth_or_esc_anchor_missing"):
        instance.prepare()

    assert elapsed[0] == 90.0


def test_prearm_anchor_wait_aborts_early_when_truth_poller_is_terminal(monkeypatch):
    elapsed = [0.0]
    truth = []
    electrical = SimpleNamespace(_prearm=False, _invalid=False, _boot="boot")

    def sleep(_):
        elapsed[0] += 5.0

    _clock(monkeypatch, elapsed, sleep)
    instance, _ = _instance(truth, electrical, truth_exited_us=123456)

    with pytest.raises(scenario_module.PhaseAbort, match="stationary_prearm_truth_or_esc_anchor_missing"):
        instance.prepare()

    assert elapsed[0] == 0.0


def test_prearm_anchor_wait_rejects_terminal_poller_even_with_cached_stationary_truth(monkeypatch):
    elapsed = [0.0]
    truth = [SimpleNamespace(row=dict(vx=0.0, vy=0.0, vz=0.0, timestamp=123))]
    electrical = SimpleNamespace(_prearm=True, _invalid=False, _boot="boot")

    def sleep(_):
        elapsed[0] += 5.0

    _clock(monkeypatch, elapsed, sleep)
    instance, emitted = _instance(truth, electrical, truth_exited_us=123456)

    with pytest.raises(scenario_module.PhaseAbort, match="stationary_prearm_truth_or_esc_anchor_missing"):
        instance.prepare()

    assert elapsed[0] == 0.0
    assert emitted == []
