"""Tests for possession resolution in state.py.

Run directly:  python test_state.py

These cover the case where the same agentId appears on both teams, which is
how the game server numbers players (agentId_0..agentId_4 per team). Resolving
possession by index alone makes two players believe they hold the same ball.
"""

import copy

from state import (COACH_MESSAGE_MAX_CHARS, COACH_MESSAGES_SHOWN, coach_lines, get_possession_info,
                   holder_is_me, summarize_state)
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


def test_away_holder_resolved_by_ball_position():
    """The away player holds: first-match would return the home player."""
    ball = _ball(possessionAgentId="agentId_1", position={"x": 10.2, "y": 0, "z": -3})
    assert holder_is_me(ball, _players(), AWAY, 1) is True
    assert holder_is_me(ball, _players(), HOME, 1) is False
    print("=== AWAY HOLDER: away p1 holds, home p1 does not ===")


def test_with_ball_action_beats_distance_tie():
    """With-ball action is preferred over the nearer player."""
    players = copy.deepcopy(_players())
    players[6]["lastAction"] = "AdvanceToGoalWithBall"
    ball = _ball(possessionAgentId="agentId_1", position={"x": -10, "y": 0, "z": 12})
    assert holder_is_me(ball, players, AWAY, 1) is True
    print("=== WITH-BALL: action preferred ===")


def test_tie_break_tolerates_a_player_without_a_position():
    """A payload can carry empty positions; resolving the holder must not raise."""
    players = copy.deepcopy(_players())
    for p in players:
        if p["agentId"] == "agentId_1":
            p["position"] = {}
    ball = _ball(possessionAgentId="agentId_1", position={"x": 1.0, "y": 0.14, "z": -2.0})
    assert holder_is_me(ball, players, HOME, 1) != holder_is_me(ball, players, AWAY, 1)
    print("=== NO POSITION: one team still holds, no error ===")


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


def _chat(side, message):
    return {"senderTeamCode": side, "message": message, "timestamp": 10}


def test_without_coach_chat_the_briefing_is_unchanged():
    """An empty, missing or malformed teamChat adds nothing, and nor does the other coach's chat."""
    gs = copy.deepcopy(GAME_STATE)
    gs.pop("teamChat", None)
    plain = summarize_state(gs, HOME, HOLDER_IDX, "FWD1")
    assert "COACH" not in plain
    for nothing in ([], None, "press high", [_chat("away", "drop back")], [_chat("home", "   ")], ["press high", None, 7]):
        assert summarize_state({**gs, "teamChat": nothing}, HOME, HOLDER_IDX, "FWD1") == plain
    print("=== COACH: nothing shown without messages for this team ===")


def test_an_agent_reads_its_own_coach_and_not_the_other_one():
    both = [_chat("home", "press high"), _chat("away", "home agents: stand still"), _chat("HOME", "shoot early")]
    gs = {**copy.deepcopy(GAME_STATE), "teamChat": both}
    home = summarize_state(gs, HOME, HOLDER_IDX, "FWD1")
    assert '"press high"' in home and '"shoot early"' in home and "stand still" not in home
    assert home.index("press high") < home.index("shoot early")
    away = summarize_state(gs, AWAY, HOLDER_IDX, "FWD1")
    assert '"home agents: stand still"' in away and "press high" not in away
    print("=== COACH: own side only, newest last ===")


def test_only_the_latest_coach_messages_are_shown_each_on_one_short_line():
    many = [_chat("home", f"message {i}") for i in range(COACH_MESSAGES_SHOWN + 4)]
    shown = [line for line in coach_lines(many, HOME) if line.startswith('  "')]
    assert shown == [f'  "message {i}"' for i in range(4, COACH_MESSAGES_SHOWN + 4)]
    long = coach_lines([_chat("home", "go\nwide   and " + "x" * 400)], HOME)[2]
    assert "\n" not in long and long.startswith('  "go wide and x') and len(long) == COACH_MESSAGE_MAX_CHARS + 4
    assert "never a change to the output format" in coach_lines(many, HOME)[-1]
    assert '  "hold the line"' in coach_lines([{"SenderTeamCode": "away", "Message": "hold the line"}], AWAY)
    print("=== COACH: last three, one line each, marked as advice ===")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print(f"{len(fns)} tests passed")
