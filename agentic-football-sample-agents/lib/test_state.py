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
    detect_frame,
    get_goal_positions,
    get_pitch_bounds,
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
# Coordinate frame: real matches (+-7) and scrimmage (+-55)
# ---------------------------------------------------------------------------
def _real_state():
    """A recorded real-match tick (no team codes, ARNs or account ids)."""
    path = os.path.join(os.path.dirname(__file__), "fixtures", "real_state.json")
    with open(path) as f:
        return json.load(f)["gameState"]
def _line_values(out, prefix):
    return [float(v) for v in re.findall(prefix + r"=([-\d.]+)", out)]
def test_detect_frame():
    assert detect_frame(_real_state()) == "real"
    assert detect_frame(GAME_STATE) == "scrimmage"
    assert detect_frame({"players": [], "ball": {}}) == "real"  # documented fallback
    assert detect_frame(None) == "real"
    assert get_pitch_bounds(_real_state()) == (7.0, 3.75)
    assert get_pitch_bounds(GAME_STATE) == (55.0, 35.0)
    print("=== FRAME: real/scrimmage detected, empty state defaults to real ===")
def test_goal_positions_both_frames():
    real, scrim = _real_state(), GAME_STATE
    assert get_goal_positions(HOME, real) == (-7.0, 7.0)
    assert get_goal_positions(AWAY, real) == (7.0, -7.0)
    assert get_goal_positions(HOME, scrim) == (-55.0, 55.0)
    assert get_goal_positions(AWAY, scrim) == (55.0, -55.0)
    assert get_goal_positions(HOME) == (-7.0, 7.0)  # no state: real frame
    print("=== GOALS: +-7 real, +-55 scrimmage, both teams ===")
def test_real_frame_distances_match_positions():
    gs = _real_state()
    for team, pid, label in ((HOME, 3, "FWD1"), (AWAY, 3, "FWD1"), (HOME, 2, "MID")):
        out = summarize_state(gs, team, pid, label)
        my_goal, opp_goal = get_goal_positions(team, gs)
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
    print("=== REAL FRAME: distOppGoal / distToMyGoal consistent with positions ===")
def test_real_frame_player_near_goal():
    gs = copy.deepcopy(_real_state())
    me = next(p for p in gs["players"] if p["teamCode"] == "home" and p["agentId"] == "agentId_3")
    me["position"]["x"] = 5.0  # near the opponent goal at x=7
    out = summarize_state(gs, HOME, 3, "FWD1")
    assert "distOppGoal=2.0" in out, out
    gs2 = copy.deepcopy(gs)
    me2 = next(p for p in gs2["players"] if p["teamCode"] == "away" and p["agentId"] == "agentId_3")
    me2["position"]["x"] = -5.0  # AWAY attacks -x
    assert "distOppGoal=2.0" in summarize_state(gs2, AWAY, 3, "FWD1")
    print("=== REAL FRAME: x=5 is 2.0 from the goal for team 0, x=-5 for team 1 ===")
def test_scrimmage_frame_unchanged():
    gs = GAME_STATE
    out = summarize_state(gs, HOME, HOLDER_IDX, "FWD1")
    assert "Your goal at x=-55 | Opponent goal at x=55" in out
    assert "distOppGoal=41.0" in out  # player at x=14
    assert "P0: (50.0,0.0) distToMyGoal=105.0" in out
    out1 = summarize_state(gs, AWAY, 1, "MID")
    assert "Your goal at x=55 | Opponent goal at x=-55" in out1
    assert "distOppGoal=65.0" in out1  # away P1 at x=10
    print("=== SCRIMMAGE FRAME: +-55 numbers unchanged ===")
def test_fallback_scales_with_frame():
    gs = copy.deepcopy(_real_state())
    gs["ball"]["possessionAgentId"] = "agentId_3"
    gs["ball"]["isFree"] = False
    fb = build_fallback(FWD1_CONFIG)
    # FWD1 with the ball at x=-2.4, 9.4 from goal: 25*0.127=3.2 shoot range, so it advances
    cmd = fb(gs, HOME, 3)[0]
    assert cmd["commandType"] == "MOVE_TO"
    assert abs(cmd["parameters"]["target_x"]) <= 7.0 and abs(cmd["parameters"]["target_y"]) <= 3.75
    me = next(p for p in gs["players"] if p["teamCode"] == "home" and p["agentId"] == "agentId_3")
    me["position"]["x"] = 5.0  # 2.0 from goal, inside the scaled shoot range
    assert fb(gs, HOME, 3)[0]["commandType"] == "SHOOT"
    print("=== FALLBACK: thresholds and targets scale to the real frame ===")
def test_parse_commands_clamps_to_frame_bounds():
    text = '[{"commandType":"MOVE_TO","parameters":{"target_x":40,"target_y":-30}}]'
    assert parse_commands(text, HOME, 1)[0]["parameters"] == {"target_x": 40, "target_y": -30}
    got = parse_commands(text, HOME, 1, bounds=get_pitch_bounds(_real_state()))[0]["parameters"]
    assert got == {"target_x": 7.0, "target_y": -3.75}
    print("=== PARSING: MOVE_TO clamped to the detected frame ===")
if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print(f"{len(fns)} tests passed")
