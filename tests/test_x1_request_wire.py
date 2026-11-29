"""Legacy serialization and the layout-independent wire envelope."""

import json
import os
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy.serialization import AutonomyContractError
from multidetect.autonomy.x1_request_wire import negotiate_x1_wire_version, render_x1_request
from multidetect.sim_teacher import x1_scenario_decision
from scripts.build_x1_flight_loop_sft import rows_for_window
from test_x1_perception_tools import request


requires_tokenizers = pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("tokenizers") is None,
    reason="wire v2 token-budget checks need the tokenizers package (live venv-vlm has it)",
)


def test_render_legacy_and_add_perception_in_original_order():
    base = request()
    perception = {"tools": ["battery_status"], "call_index": 0, "results": []}
    task = "检查电池。"
    ordinary = render_x1_request(task=task, base_request=base)
    assert ordinary.user_content == json.dumps({"task": task, "request": base})
    turn = render_x1_request(task=task, base_request=base, perception=perception)
    assert list(turn.request) == [*base, "perception"]
    assert turn.user_content == json.dumps({"task": task, "request": {**base, "perception": perception}})
    assert "perception" not in base
    assert not {"wire_v", "recovery", "ticket_kind"}.intersection(turn.request)
    with pytest.raises(AutonomyContractError, match="perception was supplied twice"):
        render_x1_request(task=task, base_request=turn.request, perception=perception)
    window = SimpleNamespace(turns=[(turn.request, {})], replay=SimpleNamespace(task=task, run_id="sortie"))
    (row, _), = rows_for_window("train", "fixture", window)
    # Training rows keep their historical canonical encoding, which differs from the live one.
    assert row["messages"][1]["content"] == render_x1_request(
        task=task, base_request=turn.request, style="canonical").user_content
    assert row["messages"][1]["content"] != turn.user_content


@pytest.mark.parametrize("version", [0, 1, 3, "2", 2.0, True, None])
def test_unsupported_wire_version_rejects_on_both_paths(version):
    base = {**request(), "wire_v": version}
    for wire in (None, object()):
        with pytest.raises(AutonomyContractError, match="unsupported X1 wire_v"):
            render_x1_request(task="go", base_request=base, wire=wire)


@requires_tokenizers
def test_wire_version_envelope_and_missing_proofs():
    base = request()
    assert negotiate_x1_wire_version(base) == 1
    with pytest.raises(AutonomyContractError, match="recovery requires wire_v"):
        negotiate_x1_wire_version({**base, "recovery": {}})
    with pytest.raises(AutonomyContractError, match="requires recovery"):
        negotiate_x1_wire_version({**base, "wire_v": 2})
    v2 = {**base, "wire_v": 2, "recovery": {}}
    assert negotiate_x1_wire_version(v2) == 2
    assert render_x1_request(task="go", base_request=v2).request == v2
    with pytest.raises(AutonomyContractError, match="one set"):
        render_x1_request(task="go", base_request=base, wire=object())


def test_live_capture_body_json_is_byte_identical(monkeypatch):
    capture = os.environ.get("X1_WIRE_GOLDEN_JSONL")
    if not capture:
        pytest.skip("set X1_WIRE_GOLDEN_JSONL to a captured decisions.jsonl")
    sent = []

    def urlopen(req, *, timeout):
        sent.append(req.data)
        return nullcontext(BytesIO(b'{"choices":[{"message":{"content":"reply"}}]}'))

    monkeypatch.setattr(x1_scenario_decision, "urlopen", urlopen)
    count = 0
    for line in Path(capture).read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["kind"] != "turn_sent":
            continue
        golden = row["body_json"].encode("utf-8")
        content = json.loads(golden)["messages"][1]["content"]
        user = json.loads(content)
        rendered = render_x1_request(task=user["task"], base_request=user["request"])
        assert rendered.user_content.encode("utf-8") == content.encode("utf-8")
        assert x1_scenario_decision.llama_decisions(9999, user["task"])(user["request"]) == "reply"
        assert sent.pop() == golden
        count += 1
    assert count > 0


def test_canonical_style_matches_the_historical_training_row_encoding():
    from multidetect.autonomy.serialization import canonical_json

    request = {"z": 1, "a": {"y": [1, 2], "b": None}}
    rendered = render_x1_request(task="t", base_request=request, style="canonical")
    assert rendered.user_content == canonical_json({"task": "t", "request": request})
    live = render_x1_request(task="t", base_request=request)
    assert live.user_content == json.dumps({"task": "t", "request": request})
    assert live.user_content != rendered.user_content
