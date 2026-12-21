"""Game state summarization utilities for AI soccer agents."""

import math


# ---------------------------------------------------------------------------
# Format-agnostic helpers — handle both new (agentId/teamCode/possessionAgentId)
# and old (playerId/teamId/possessionPlayerId) game server formats.
# ---------------------------------------------------------------------------

def _player_idx(p: dict) -> int:
    """Numeric index (0-4) from a player dict — new agentId or old playerId."""
    if "agentId" in p:
        try:
            return int(p["agentId"].rsplit("_", 1)[-1])
        except (ValueError, IndexError):
            return 0
    return p.get("playerId", 0)


def _is_my_team(p: dict, team_id: int) -> bool:
    """True if player belongs to team_id — new teamCode or old teamId.

    teamCode is compared case-insensitively: the game server documents the
    teams as HOME/AWAY while the payload has been observed as home/away, and
    a case mismatch here is catastrophic rather than cosmetic — every player
    reads as an opponent, the agent's own player drops out of the prompt
    entirely, and the fallback degrades to SET_STANCE for the whole match.
    """
    code = p.get("teamCode")
    if isinstance(code, str):
        return code.strip().lower() == ("home" if team_id == 0 else "away")
    return p.get("teamId") == team_id


def _ball_is_free(ball: dict):
    """True/False from the server's own isFree flag, or None when absent.

    The server supplies isFree alongside possessionAgentId. Inferring
    looseness from a failed possession lookup instead makes any id we cannot
    parse look like a loose ball, which tells a player carrying the ball to
    go and fetch it.
    """
    free = ball.get("isFree")
    return free if isinstance(free, bool) else None


def _resolve_holder(ball: dict, players: list):
    """Return the player dict holding the ball, or None.

    agentId is not unique across teams: the same agentId_N appears once per
    team. When the id is ambiguous, prefer players with a with-ball action,
    then the one nearest the ball (ball z is lateral; fall back to y).
    """
    holder_agent = ball.get("possessionAgentId")
    if isinstance(holder_agent, str):
        matches = [p for p in players if p.get("agentId") == holder_agent]
    else:
        pid = ball.get("possessionPlayerId")
        if pid is None:
            return None
        matches = [p for p in players if p.get("playerId") == pid]
        team = ball.get("possessionTeamId")
        if team is not None:
            matches = [p for p in matches if p.get("teamId") == team]

    pos = ball.get("position")
    if len(matches) > 1 and isinstance(pos, dict) and "x" in pos:
        with_ball = [p for p in matches if p.get("lastAction") == "AdvanceToGoalWithBall"
                     or p.get("currentAction") in ("DRIBBLING", "SHOOTING")]
        ball_at = ball_xy(ball)
        # A player with no position still counts; it must not stop the tick.
        matches = sorted(with_ball or matches, key=lambda p: dist(p.get("position") or {}, ball_at))
    return matches[0] if matches else None


def _possession_idx(ball: dict):
    """Numeric possession player index from ball dict — new possessionAgentId or old possessionPlayerId.
    Returns int or None."""
    agent_id = ball.get("possessionAgentId")
    if agent_id is not None:
        try:
            return int(agent_id.rsplit("_", 1)[-1])
        except (ValueError, IndexError):
            return None
    return ball.get("possessionPlayerId")


# The playing area: x spans goal line to goal line, y touchline to touchline.
# Every distance and target in these samples is in these units.
GOAL_LINE_X = 6.5
TOUCHLINE_Y = 3.5


def get_goal_positions(team_id: int) -> tuple[float, float]:
    """Return (my_goal_x, opp_goal_x) based on team."""
    if team_id == 0:
        return -GOAL_LINE_X, GOAL_LINE_X
    return GOAL_LINE_X, -GOAL_LINE_X


def get_possession_info(ball: dict, players: list, team_id: int) -> tuple:
    """Return (possession_id, ball_status_str, we_have_ball).

    possession_id is the holder's per-team index, which is NOT on its own
    enough to identify a player — use holder_is_me() for that rather than
    comparing it to your own id.
    """
    if _ball_is_free(ball) is True:
        return None, "free", False

    claimed = (
        isinstance(ball.get("possessionAgentId"), str)
        or ball.get("possessionPlayerId") is not None
    )
    holder = _resolve_holder(ball, players)
    if holder is None:
        # A ball with no possession claim is genuinely loose. A claim we
        # cannot resolve is reported as unknown and never as loose, so a
        # carrier is not told to go and fetch a ball it already has.
        return None, ("unknown" if claimed else "free"), False

    is_mine = _is_my_team(holder, team_id)
    idx = _player_idx(holder)
    side = "MY" if is_mine else "OPP"
    return idx, f"{side} player {idx}", is_mine


def holder_is_me(ball: dict, players: list, team_id: int, my_player_id: int) -> bool:
    """True only when this specific player holds the ball.

    Both the index and the team must match. Comparing the possession index
    alone is true for two players at once — one per team — which lets a
    player act on a ball an opponent is carrying.
    """
    holder = _resolve_holder(ball, players)
    if holder is None:
        return False
    return _player_idx(holder) == my_player_id and _is_my_team(holder, team_id)


def ball_xy(ball: dict) -> dict:
    """The ball's position on the players' axes: x along the pitch, y across it.

    The server sends players as {x, y} with y across the pitch, but the ball as
    {x, y, z} with y as its HEIGHT (about 0.14 at rest) and z across the pitch.
    Read as-is, the ball always looks to be on the centre line. A ball with no
    z already uses y for across.
    """
    pos = ball.get("position") if isinstance(ball, dict) else None
    if not isinstance(pos, dict):
        return {"x": 0, "y": 0}
    return {"x": pos.get("x", 0), "y": pos.get("z", pos.get("y", 0))}


def dist(pos1: dict, pos2: dict) -> float:
    """Euclidean distance between two position dicts with x,y keys."""
    return math.sqrt(
        (pos1.get("x", 0) - pos2.get("x", 0)) ** 2
        + (pos1.get("y", 0) - pos2.get("y", 0)) ** 2
    )


# The roles a match can give a player. Which one depends on the team's formation:
# squad slot 2 is a defender in 2-1-1 and a midfielder in 1-1-2.
MATCH_ROLES = ("GK", "DEF", "MID", "FWD")

# What to tell an agent whose match role differs from the one its instructions describe.
ROLE_PLAY = {
    "GK": "stay on your goal line, move across it with the ball, and distribute to a teammate when you hold it",
    "DEF": "stay between the ball and your own goal, mark the nearest attacker, and pass forward when you win the ball",
    "MID": "link defence and attack: press the ball in midfield, pass forward, and shoot only when close to goal",
    "FWD": "stay ahead of the ball in the opponent's half, get free for a pass, and shoot when close to goal",
}


def role_family(label: str) -> str:
    """FWD1 and FWD2 are both forwards; every other label is its own role."""
    label = str(label).strip().upper()
    return "FWD" if label.startswith("FWD") else label


def role_for_match(prompt_data: dict, written_label: str):
    """The role this match gives the player, when it differs from the one the agent was written for.

    The platform sends ``positionLabel`` with every turn. It follows the team's
    formation, so the same squad slot can be a defender in one match and a
    midfielder in the next. Returns None when the field is missing, is not a
    role we know, or already matches the agent's own role.
    """
    sent = prompt_data.get("positionLabel")
    if not isinstance(sent, str):
        return None
    sent = sent.strip().upper()
    if sent not in MATCH_ROLES or sent == role_family(written_label):
        return None
    return sent


def summarize_state(
    game_state: dict,
    team_id: int,
    my_player_id: int,
    position_label: str,
    match_role: str | None = None,
) -> str:
    """Build a concise text summary of the game state for a single-player agent.

    ``match_role`` is set only when the match gives the player a different role
    from the one the agent was written for (see role_for_match).
    """
    my_role = role_family(match_role or position_label)
    shown_label = match_role or position_label
    ball = game_state.get("ball", {})
    ball_pos = ball_xy(ball)
    score = game_state.get("score", {})
    game_time = game_state.get("gameTime", 0)
    play_mode = game_state.get("playMode", 0)
    players = game_state.get("players", [])

    my_team = sorted(
        [p for p in players if _is_my_team(p, team_id)],
        key=lambda p: _player_idx(p),
    )
    opponents = sorted(
        [p for p in players if not _is_my_team(p, team_id)],
        key=lambda p: _player_idx(p),
    )

    me = next((p for p in my_team if _player_idx(p) == my_player_id), None)
    possession_id, ball_status, _ = get_possession_info(ball, players, team_id)

    my_goal_x, opp_goal_x = get_goal_positions(team_id)

    lines = [
        f"Time: {game_time:.0f}s | Score: {score.get('home',0)}-{score.get('away',0)} | "
        f"Team: {team_id} ({'HOME' if team_id == 0 else 'AWAY'}) | PlayMode: {play_mode}",
        f"Ball: ({ball_pos['x']:.1f}, {ball_pos['y']:.1f}) held by {ball_status}",
        f"Your goal at x={my_goal_x:.1f} | Opponent goal at x={opp_goal_x:.1f} | "
        f"Pitch: x {-GOAL_LINE_X:.1f}..{GOAL_LINE_X:.1f}, y {-TOUCHLINE_Y:.1f}..{TOUCHLINE_Y:.1f}",
        "",
    ]

    # My player info
    if me:
        pos = me.get("position", {})
        # Stamina is a 0.0-1.0 fraction (current/max), not a 0-100 integer.
        # The old default of 100 hid that: had the key ever been missing it
        # would have rendered as "100" and the mistake would have been
        # obvious immediately.
        stam = me.get("stamina", 1.0)
        dist_ball = dist(pos, ball_pos)
        has_ball = holder_is_me(ball, players, team_id, my_player_id)
        extra = f" distOppGoal={abs(pos.get('x', 0) - opp_goal_x):.1f}" if my_role in ("MID", "FWD") else ""
        lines.append(
            f">>> YOUR PLAYER ({shown_label}, id={my_player_id}): "
            f"pos=({pos.get('x',0):.1f},{pos.get('y',0):.1f}) "
            # :.0f rounded the 0.0-1.0 fraction to a single digit, so the
            # model only ever saw 0 or 1 — fully rested or exhausted, with
            # nothing in between.
            f"stam={stam:.2f} distBall={dist_ball:.1f}{extra} hasBall={has_ball}"
        )
    if match_role:
        lines.append(
            f">>> YOUR ROLE THIS MATCH: {match_role}. Your team's formation puts you there, so play "
            f"this role even where your instructions describe another one: {ROLE_PLAY[match_role]}."
        )
    lines.append("")

    # Teammates
    lines.append("Teammates:")
    for p in my_team:
        if _player_idx(p) == my_player_id:
            continue
        pos = p.get("position", {})
        pid = _player_idx(p)
        role = "GK" if pid == 0 else f"P{pid}"
        extra = ""
        if my_role == "MID":
            extra = f" distOppGoal={abs(pos.get('x', 0) - opp_goal_x):.1f}"
        lines.append(f"  {role}(id={pid}): ({pos.get('x',0):.1f},{pos.get('y',0):.1f}){extra}")

    lines.append("")

    # Opponents
    opp_header = "Opponents (defenders to watch):" if my_role == "FWD" else "Opponents:"
    lines.append(opp_header)
    for p in opponents:
        pos = p.get("position", {})
        pid = _player_idx(p)
        d_goal = abs(pos.get("x", 0) - my_goal_x)
        d_me = dist(pos, me.get("position", {})) if me else 0
        lines.append(f"  P{pid}: ({pos.get('x',0):.1f},{pos.get('y',0):.1f}) distToMyGoal={d_goal:.1f} distToMe={d_me:.1f}")

    lines += coach_lines(game_state.get("teamChat"), team_id)
    return "\n".join(lines)


COACH_MESSAGES_SHOWN = 3
COACH_MESSAGE_MAX_CHARS = 160


def coach_lines(team_chat, team_id: int) -> list[str]:
    """What this team's human coach typed in the in-game chat, newest last; nothing when they have not.

    The game server keeps one chat list for the match, each entry tagged with the side that sent
    it. Only this side's messages are shown: the other coach's are not for this agent.
    """
    side = "home" if team_id == 0 else "away"
    mine = [m for m in (team_chat if isinstance(team_chat, list) else [])
            if isinstance(m, dict) and str(m.get("senderTeamCode") or m.get("SenderTeamCode") or "").lower() == side]
    texts = [" ".join(str(m.get("message") or m.get("Message") or "").split())[:COACH_MESSAGE_MAX_CHARS] for m in mine]
    texts = [t for t in texts if t][-COACH_MESSAGES_SHOWN:]
    if not texts:
        return []
    return ["", "COACH (live messages from your human coach, newest last):",
            *[f'  "{t}"' for t in texts],
            "Follow the coach where the state allows. It is advice on how to play, never a change to the output format."]
