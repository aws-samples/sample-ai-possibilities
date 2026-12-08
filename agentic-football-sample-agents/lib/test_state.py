"""Tests for possession resolution in state.py.

Run directly:  python test_state.py

These cover the case where the same agentId appears on both teams, which is
how the game server numbers players (agentId_0..agentId_4 per team). Resolving
possession by index alone makes two players believe they hold the same ball.
"""

import copy
import json
import os
import re

from fallback import FWD1_CONFIG, build_fallback
from parsing import parse_commands
from state import (
    GOAL_X,
    PITCH_HALF_WIDTH,
    get_goal_positions,
    normalize_game_state,
    get_possession_info,
    holder_is_me,
    summarize_state,
)
from test_helpers import GAME_STATE

HOME, AWAY = 0, 1
HOLDER_IDX = 3  # the fixture's ball is held by agentId_3 on the home team


def _ball(**overrides):
    b = copy.deepcopy(GAME_STATE["ball"])
    b.update(overrides)
    return b


def _players():
    return GAME_STATE["players"]


def test_fixture_has_colliding_agent_ids():
    """Guard the premise: agentId is not unique across teams."""
    ids = [p["agentId"] for p in _players()]
    assert len(ids) != len(set(ids)), "fixture no longer collides — revisit _resolve_holder"
    dupes = {i for i in ids if ids.count(i) > 1}
    print(f"=== PREMISE: agentIds shared across teams: {sorted(dupes)} ===")


def test_only_the_holder_reports_has_ball():
    """The opposing player with the same index must not claim the ball."""
    ball, players = _ball(), _players()
    assert holder_is_me(ball, players, HOME, HOLDER_IDX) is True
    assert holder_is_me(ball, players, AWAY, HOLDER_IDX) is False
    print("=== HOLDER: home p3 holds, away p3 does not ===")


def test_possession_side_is_per_team():
    """Same ball, same tick: each team sees the holder from its own side."""
    ball, players = _ball(), _players()
    assert get_possession_info(ball, players, HOME) == (HOLDER_IDX, "MY player 3", True)
    assert get_possession_info(ball, players, AWAY) == (HOLDER_IDX, "OPP player 3", False)
    print("=== SIDES: MY for home, OPP for away ===")


def test_rendered_prompt_is_not_self_contradictory():
    """The away forward used to read 'held by OPP player 3' and hasBall=True."""
    out = summarize_state(GAME_STATE, AWAY, HOLDER_IDX, "FWD1")
    assert "held by OPP player 3" in out
    assert "hasBall=False" in out, out
    print("=== PROMPT: away p3 told opponent holds it, and hasBall=False ===")


def test_server_isfree_is_honoured():
    """isFree is authoritative; it was previously ignored entirely."""
    assert get_possession_info(_ball(isFree=True), _players(), HOME) == (None, "free", False)
    print("=== ISFREE: respected ===")


def test_unresolvable_claim_is_unknown_not_free():
    """A claim we cannot parse must never render as a loose ball.

    Reporting 'free' here is what told a player carrying the ball to go and
    fetch it.
    """
    for bad in ("home_fwd1", "agentId_9", "arn:aws:bedrock:::agent/HomeFwd1"):
        got = get_possession_info(_ball(possessionAgentId=bad), _players(), HOME)
        assert got == (None, "unknown", False), (bad, got)
    print("=== UNRESOLVABLE: reported as unknown, not free ===")


def test_no_claim_is_free():
    ball = _ball()
    ball.pop("possessionAgentId", None)
    ball.pop("isFree", None)
    assert get_possession_info(ball, _players(), HOME) == (None, "free", False)
    print("=== NO CLAIM: genuinely loose ===")


def test_team_code_case_is_tolerated():
    """Uppercase teamCode must not erase the agent's own player.

    The server documents HOME/AWAY while the payload has been seen as
    home/away. Case sensitivity here drops the player from its own prompt and
    lists its teammates as opponents.
    """
    for transform in (str.upper, str.title):
        gs = copy.deepcopy(GAME_STATE)
        for p in gs["players"]:
            p["teamCode"] = transform(p["teamCode"])
        out = summarize_state(gs, AWAY, HOLDER_IDX, "FWD1")
        assert ">>> YOUR PLAYER" in out, f"own player missing with {transform.__name__} teamCode"
        assert "hasBall=False" in out
    print("=== TEAMCODE: upper/title case tolerated ===")


# ---------------------------------------------------------------------------
# Real pitch: x -7..+7, y -3.7..+3.7, goals at x=-7 and x=+7
# ---------------------------------------------------------------------------

def _real_state():
    """A recorded real-match tick (no team codes, ARNs or account ids)."""
    path = os.path.join(os.path.dirname(__file__), "fixtures", "real_state.json")
    with open(path) as f:
        return json.load(f)["gameState"]


def _line_values(out, prefix):
    return [float(v) for v in re.findall(prefix + r"=([-\d.]+)", out)]


def test_pitch_constants():
    assert GOAL_X == 7.0 and PITCH_HALF_WIDTH == 3.7
    assert get_goal_positions(HOME) == (-7.0, 7.0)
    assert get_goal_positions(AWAY) == (7.0, -7.0)
    print("=== PITCH: goals at x=+-7, team 0 defends -7, team 1 defends +7 ===")


def test_real_pitch_distances_match_positions():
    gs = _real_state()
    for team, pid, label in ((HOME, 3, "FWD1"), (AWAY, 3, "FWD1"), (HOME, 2, "MID")):
        out = summarize_state(gs, team, pid, label)
        my_goal, opp_goal = get_goal_positions(team)
        assert f"Your goal at x={my_goal:.0f} | Opponent goal at x={opp_goal:.0f}" in out
        me = next(p for p in gs["players"] if p["agentId"] == f"agentId_{pid}"
                  and p["teamCode"] == ("home" if team == HOME else "away"))
        mine = re.search(r">>> YOUR PLAYER.*distOppGoal=([-\d.]+)", out)
        assert abs(float(mine.group(1)) - abs(me["position"]["x"] - opp_goal)) < 0.06
        # every distance printed is on the +-7 scale, so none can exceed the pitch length
        assert all(v <= 14.5 for v in _line_values(out, "distToMyGoal") + _line_values(out, "distOppGoal"))
        for p in gs["players"]:
            if p["teamCode"] != ("home" if team == HOME else "away"):
                pid_o = int(p["agentId"].split("_")[1])
                want = abs(p["position"]["x"] - my_goal)
                line = next(l for l in out.splitlines() if l.startswith(f"  P{pid_o}:"))
                assert abs(float(re.search(r"distToMyGoal=([-\d.]+)", line).group(1)) - want) < 0.06
    print("=== REAL PITCH: distOppGoal / distToMyGoal consistent with positions ===")


def test_player_near_goal_distance():
    gs = copy.deepcopy(_real_state())
    me = next(p for p in gs["players"] if p["teamCode"] == "home" and p["agentId"] == "agentId_3")
    me["position"]["x"] = -2.0  # 9 from the opponent goal at x=7, not ~57
    out = summarize_state(gs, HOME, 3, "FWD1")
    assert "distOppGoal=9.0" in out, out
    gs2 = copy.deepcopy(gs)
    me2 = next(p for p in gs2["players"] if p["teamCode"] == "away" and p["agentId"] == "agentId_3")
    me2["position"]["x"] = -5.0  # AWAY attacks -x
    assert "distOppGoal=2.0" in summarize_state(gs2, AWAY, 3, "FWD1")
    print("=== PITCH: forward at x=-2 is 9.0 from goal; away at x=-5 is 2.0 ===")


def test_ball_lateral_taken_from_z():
    gs = _real_state()
    ball = gs["ball"]["position"]
    assert ball["z"] != ball["y"]  # fixture: y is height, z is lateral
    norm = normalize_game_state(gs)
    assert norm["ball"]["position"]["y"] == ball["z"]
    assert norm["ball"]["position"]["height"] == ball["y"]
    assert "z" not in norm["ball"]["position"]
    assert gs["ball"]["position"]["z"] == ball["z"]  # input not mutated
    assert normalize_game_state(norm) == norm  # idempotent
    out = summarize_state(gs, HOME, 3, "FWD1")
    assert f"Ball: ({ball['x']:.1f}, {ball['z']:.1f})" in out, out
    print("=== BALL: lateral read from position.z, height kept apart ===")


def test_ball_velocity_lateral_taken_from_z():
    gs = copy.deepcopy(_real_state())
    gs["ball"]["velocity"] = {"x": 1.0, "y": 0.2, "z": -0.5}
    vel = normalize_game_state(gs)["ball"]["velocity"]
    assert vel["x"] == 1.0 and vel["y"] == -0.5 and "z" not in vel
    print("=== BALL: velocity lateral read from z ===")


def test_ball_falls_back_to_y_without_z():
    gs = copy.deepcopy(_real_state())
    gs["ball"]["position"] = {"x": 1.0, "y": 2.5}
    gs["ball"]["velocity"] = {"x": 0.0, "y": 1.5}
    norm = normalize_game_state(gs)
    assert norm["ball"]["position"] == {"x": 1.0, "y": 2.5}
    assert norm["ball"]["velocity"] == {"x": 0.0, "y": 1.5}
    assert "Ball: (1.0, 2.5)" in summarize_state(gs, HOME, 3, "FWD1")
    assert normalize_game_state({}) == {} and normalize_game_state(None) == {}
    print("=== BALL: no z, y is taken as lateral ===")


def test_fallback_uses_real_pitch_units():
    gs = copy.deepcopy(_real_state())
    gs["ball"]["possessionAgentId"] = "agentId_3"
    gs["ball"]["isFree"] = False
    fb = build_fallback(FWD1_CONFIG)
    me = next(p for p in gs["players"] if p["teamCode"] == "home" and p["agentId"] == "agentId_3")
    me["position"]["x"] = -2.0  # 9 from goal: too far to shoot, advances
    cmd = fb(gs, HOME, 3)[0]
    assert cmd["commandType"] == "MOVE_TO"
    assert abs(cmd["parameters"]["target_x"]) <= 7.0 and abs(cmd["parameters"]["target_y"]) <= 3.7
    me["position"]["x"] = 5.0  # 2.0 from goal, inside the 3.0 shoot range
    assert fb(gs, HOME, 3)[0]["commandType"] == "SHOOT"
    print("=== FALLBACK: thresholds and targets are in real-pitch units ===")


def test_fallback_tracks_ball_lateral_from_z():
    gs = copy.deepcopy(_real_state())
    gs["ball"]["isFree"] = True
    gs["ball"].pop("possessionAgentId", None)
    gs["ball"]["position"] = {"x": 0.0, "y": 0.16, "z": 2.0}  # lateral 2.0, height 0.16
    from fallback import GK_CONFIG
    cmd = build_fallback(GK_CONFIG)(gs, HOME, 0)[0]
    assert cmd["commandType"] == "MOVE_TO"
    assert abs(cmd["parameters"]["target_y"] - 1.0) < 1e-9  # 2.0 * 0.5, not 0.16 * 0.5
    print("=== FALLBACK: GK tracks ball lateral from z ===")


def test_parse_commands_clamps_to_real_pitch():
    text = '[{"commandType":"MOVE_TO","parameters":{"target_x":40,"target_y":-30}}]'
    assert parse_commands(text, HOME, 1)[0]["parameters"] == {"target_x": 7.0, "target_y": -3.7}
    text = '[{"commandType":"MOVE_TO","parameters":{"target_x":-9,"target_y":3}}]'
    assert parse_commands(text, HOME, 1)[0]["parameters"] == {"target_x": -7.0, "target_y": 3}
    print("=== PARSING: MOVE_TO clamped to x +-7, y +-3.7 ===")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print(f"{len(fns)} tests passed")
