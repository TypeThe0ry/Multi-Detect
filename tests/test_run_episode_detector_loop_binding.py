"""run_episode must bind detector_loop unconditionally: the FW track-sample path reads it even without detector_config."""

from __future__ import annotations

import ast
from pathlib import Path


def test_run_episode_binds_detector_loop_at_function_level() -> None:
    tree = ast.parse(Path("scripts/collect_sim_teacher_episodes.py").read_text())
    run_episode = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_episode")
    top_level = [
        stmt for stmt in run_episode.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "detector_loop" for t in stmt.targets)
    ]
    assert top_level, "detector_loop is only bound inside a nested block; later reads can hit NameError"
