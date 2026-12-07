from multidetect.autonomy.goal_acceptance import evaluate_goal_flight, return_origin


def summary(log, **extra):
    return {"status": "goal_complete", "phase": "complete", "log": log, **extra}


IDLE = {"move": "return", "reason": "idle budget exhausted", "forced": True}


def test_budget_return_is_not_model_capability():
    out = evaluate_goal_flight(summary([IDLE]), landing_offset_m=2.0, home_radius_m=16.0)
    assert out["verdict"] == "pass" and out["return_origin"] == "budget_backstop"


def test_model_chosen_return_is_labelled_model():
    row = {"move": "return", "reason": "weather persists", "forced": False}
    assert return_origin(summary([row])) == "model"


def test_home_unverified_is_not_a_full_pass():
    out = evaluate_goal_flight(summary([IDLE]))
    assert out["verdict"] == "pass_home_unverified"


def test_incomplete_or_far_landing_fails():
    assert evaluate_goal_flight(None)["verdict"] == "fail"
    bad = {"status": "goal_aborted", "phase": "aborted", "log": [IDLE]}
    assert evaluate_goal_flight(bad)["verdict"] == "fail"
    far = evaluate_goal_flight(summary([IDLE]), landing_offset_m=40.0, home_radius_m=16.0)
    assert far["verdict"] == "fail" and far["home_proximity"] == "outside_radius"


def test_preempted_decision_fails():
    s = summary([IDLE], decision_latency={"fallback_preempted_count": 1})
    assert evaluate_goal_flight(s, landing_offset_m=1, home_radius_m=16)["verdict"] == "fail"
