from multidetect.autonomy.goal_prompt import render_goal_observation
from multidetect.autonomy.goal_session import Blocker, GoalObservation


def test_exact_text_with_unknown_margins():
    obs = GoalObservation(plan_finished=True, blocker=Blocker.WEATHER, detail="wind 9 m/s")
    text = render_goal_observation(
        obs, waits_used=1, degrades_used=0, battery_pct=62.4,
        estimate_source="goal_conservative_estimate",
    )
    assert text == "\n".join([
        "goal:", "plan_finished=true", "goal_satisfied=false", "blocker=weather",
        "blocker_detail=wind 9 m/s", "energy_margin_wh=null", "time_margin_s=null",
        "battery_pct=62", "margin_source=goal_conservative_estimate", "waits_used=1/5",
        "degrades_used=0/3", "idle_rounds=0/3", "max_wait_s=120",
        "degrade_scopes=shrink_radius,shorter_dwell,skip_leg",
        "actions=continue,wait,degrade,return",
    ])


def test_numbers_fixed_format():
    obs = GoalObservation(energy_margin_wh=12.345, time_margin_s=89.6)
    text = render_goal_observation(obs, waits_used=0, degrades_used=0)
    assert "energy_margin_wh=12.3" in text and "time_margin_s=90" in text
    assert "battery_pct=null" in text and "margin_source=none" in text
