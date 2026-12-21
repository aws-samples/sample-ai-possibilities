"""The ball's position must be read on the players' axes.

The server sends players as {x, y} with y across the pitch, and the ball as
{x, y, z} with y as height and z across the pitch.
"""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from fallback import GK_CONFIG, MID_CONFIG, TRACK_BALL_Y_LIMIT, build_fallback
from state import ball_xy, summarize_state
from test_helpers import GAME_STATE

HOME, AWAY = 0, 1


def _state(ball_position, free=True, holder=None):
    state = copy.deepcopy(GAME_STATE)
    state["ball"].update(position=ball_position, isFree=free, possessionAgentId=holder)
    return state


def test_across_pitch_comes_from_z_and_height_is_ignored():
    assert ball_xy({"position": {"x": 2.0, "y": 0.14, "z": -3.1}}) == {"x": 2.0, "y": -3.1}
    assert ball_xy({"position": {"x": 2.0, "y": 2.7, "z": 0.0}}) == {"x": 2.0, "y": 0.0}  # a lofted ball on the centre line


def test_ball_without_z_already_uses_y_for_across():
    assert ball_xy({"position": {"x": 2.0, "y": -3.1}}) == {"x": 2.0, "y": -3.1}


def test_missing_or_empty_position_is_the_centre_spot():
    for ball in ({}, {"position": {}}, {"position": None}, None):
        assert ball_xy(ball) == {"x": 0, "y": 0}


def test_model_is_told_where_the_ball_is_across_the_pitch():
    summary = summarize_state(_state({"x": 2.0, "y": 0.14, "z": -3.1}), HOME, 2, "MID")
    assert "Ball: (2.0, -3.1)" in summary
    assert "Ball: (2.0, 0.1)" not in summary


def test_distance_to_the_ball_uses_its_real_position():
    state = _state({"x": 0.0, "y": 0.14, "z": 3.0})
    me = next(p for p in state["players"] if p["teamCode"] == "home" and p["agentId"] == "agentId_2")
    me["position"] = {"x": 0.0, "y": 3.0}  # standing on the ball
    assert "distBall=0.0" in summarize_state(state, HOME, 2, "MID")
    me["position"] = {"x": 0.0, "y": 0.0}  # three units away, on the centre line
    assert "distBall=3.0" in summarize_state(state, HOME, 2, "MID")


def test_goalkeeper_fallback_follows_the_ball_across_the_goal():
    keeper = build_fallback(GK_CONFIG)
    left = keeper(_state({"x": 0.0, "y": 0.14, "z": -3.0}), HOME, 0)[0]
    right = keeper(_state({"x": 0.0, "y": 0.14, "z": 3.0}), HOME, 0)[0]
    assert left["commandType"] == right["commandType"] == "MOVE_TO"
    assert left["parameters"]["target_y"] == -min(1.5, TRACK_BALL_Y_LIMIT)
    assert right["parameters"]["target_y"] == min(1.5, TRACK_BALL_Y_LIMIT)


def test_fallback_presses_only_when_really_near_the_ball():
    midfielder = build_fallback(MID_CONFIG)
    # An opponent has the ball wide on the touchline; our midfielder is level with it but central.
    state = _state({"x": 0.0, "y": 0.14, "z": 3.4}, free=False, holder="agentId_4")
    carrier = next(p for p in state["players"] if p["teamCode"] == "away" and p["agentId"] == "agentId_4")
    carrier.update(position={"x": 0.0, "y": 3.4}, lastAction="AdvanceToGoalWithBall")
    me = next(p for p in state["players"] if p["teamCode"] == "home" and p["agentId"] == "agentId_2")

    me["position"] = {"x": 0.0, "y": 0.0}  # 3.4 away: out of pressing range
    assert midfielder(state, HOME, 2)[0]["commandType"] != "PRESS_BALL"
    me["position"] = {"x": 0.0, "y": 2.4}  # 1.0 away
    assert midfielder(state, HOME, 2)[0]["commandType"] == "PRESS_BALL"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print(f"{len(fns)} tests passed")
