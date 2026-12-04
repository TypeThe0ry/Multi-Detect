"""The visible oracle refuses a retask whose remaining plan time cannot cover path plus reserve (executor parity)."""

import copy
import json
from pathlib import Path

import pytest

from multidetect.autonomy.x1_visible_evidence import select_v2

REQUEST = json.loads((Path(__file__).parent / "fixtures/x1_retask_time_tight_request.json").read_text())
RETASK = ("retask", 1)


def selected(plan_remaining):
    request = copy.deepcopy(REQUEST)
    request["recovery"]["p"] = plan_remaining
    result = select_v2(request)
    return result, {key[0].value: [r.code.value for r in d.reasons] for key, d in result.diagnoses.items()}


def test_recorded_request_needs_304_plus_90_seconds():
    assert REQUEST["recovery"]["r"][4] == 304 and REQUEST["recovery"]["q"][1] == 90


@pytest.mark.parametrize("plan_remaining", [[389, 390], [393, 394], [200, 201]])
def test_short_plan_time_blocks_retask(plan_remaining):
    result, reasons = selected(plan_remaining)
    assert result.key is None and reasons["retask"] == ["mf_time_reserve_shortfall"]


@pytest.mark.parametrize("plan_remaining", [[394, 395], [420, 421]])
def test_enough_plan_time_keeps_retask(plan_remaining):
    result, reasons = selected(plan_remaining)
    assert result.key[0].value == "retask" and result.key[1] == 1 and reasons["retask"] == []
