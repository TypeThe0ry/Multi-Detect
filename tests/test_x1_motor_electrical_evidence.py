from __future__ import annotations

import copy
import json
from pathlib import Path

import jsonschema
import pytest

from scripts import analyze_x1_fw_power_electrical as replay
from scripts import analyze_x1_motor_param_sweep as sweep


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence/x1-motor-electrical-params.evidence.json"
SCHEMA = ROOT / "configs/schemas/x1-motor-electrical-evidence.schema.json"


def evidence() -> dict:
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))


def test_fc_evidence_schema_values_and_provenance() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    doc = evidence()
    validator.validate(doc)
    params, missing = replay.params_from_mapping(doc)
    assert missing == ("rm_ohm", "i0_a", "esc_eff", "pack_internal_resistance_ohm")
    assert params.pack_max_discharge_c is None
    assert params.pack.total_capacity_mah == 6600
    assert params.pack.nominal_energy_wh == pytest.approx(97.68)
    assert params.pack.empty_cell_v == 3.6
    assert params.esc_max_current_a == 80
    for key in (*missing, "pack_max_discharge_c"):
        assert doc["provenance"][key]["basis"] == "UNKNOWN"
    for field, bad_value in (("motor_count", True), ("esc_eff", 1.1)):
        invalid = copy.deepcopy(doc)
        invalid["motor_electrical"][field] = bad_value
        assert not validator.is_valid(invalid)
    invalid = copy.deepcopy(doc)
    invalid["derived_design_points"]["pack_r_estimator_seed_ohm"]["basis"] = "DIRECT"
    assert not validator.is_valid(invalid)


def test_incomplete_file_rejects_before_reading_and_writes_no_result(tmp_path, capsys) -> None:
    output = tmp_path / "must-not-exist.json"
    assert replay.main(["--params-json", str(EVIDENCE), "--source", "absent.ulg",
                        "--json-out", str(output)]) == 2
    out = capsys.readouterr().out
    assert all(key in out for key in ("rm_ohm", "i0_a", "esc_eff", "pack_internal_resistance_ohm"))
    assert "P50" not in out
    assert not output.exists()


def test_cached_sweep_uses_soc_and_publishes_only_assumption_envelopes(
    monkeypatch, tmp_path, capsys,
) -> None:
    source = tmp_path / "fixture.ulg"
    source.touch()
    trace = replay.FlightTrace("fixture", [1.0, 2.0], ["fw_cruise", "mc_hover"],
                               [(800.0,) * 4, (900.0,) * 4], "fixture (rad_s)")
    loaded = []

    def load(path, **_):
        loaded.append(path)
        return trace

    monkeypatch.setattr(sweep, "load_flight_trace", load)
    output = tmp_path / "sweep.json"
    assert sweep.main(["--params-json", str(EVIDENCE), "--source", str(source),
                       "--mode", "oat", "--initial-soc", "0.7", "--json-out", str(output)]) == 0
    assert loaded == [source]
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["basis"] == "ASSUMED_PARAMS_SWEEP"
    env = result["modes"]["oat"]["envelope"]
    assert env["n_combos"] == 13
    params, _ = replay.params_from_mapping(sweep._merged_reference(evidence()))
    speed = {"moment_constant_m": 0.018}
    a = sweep._evaluate([trace], params, speed, initial_soc=0.7)
    b = sweep._evaluate([trace], params, speed, initial_soc=1.0)
    assert a["soc_range"][1] == 0.7
    assert a["peak_bus_current_a"] > b["peak_bus_current_a"]
    assert "Reference-point detail" not in capsys.readouterr().out
