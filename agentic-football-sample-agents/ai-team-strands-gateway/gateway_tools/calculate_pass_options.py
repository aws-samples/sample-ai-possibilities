"""Gateway Tool: calculate_pass_options

Given a player's position, teammates, and opponents, calculates pass
success probability for each teammate based on distance and interception risk.

Deployed as a Lambda behind AgentCore Gateway.
"""

import json
import math

# The game server uses two coordinate frames and sends no pitch size, so the
# frame is inferred from the positions passed in (same rule as lib/state.py):
# any |x| above 10 means the scrimmage frame (goal line x=55), otherwise the
# real-match frame (goal line x=7).
REAL_GOAL_X = 7.0
SCRIMMAGE_GOAL_X = 55.0
FRAME_DETECT_X = 10.0
def _goal_line_x(points) -> float:
    for p in points:
        if abs(p.get("x", 0)) > FRAME_DETECT_X:
            return SCRIMMAGE_GOAL_X
    return REAL_GOAL_X


def _distance(p1: dict, p2: dict) -> float:
    return math.sqrt((p1["x"] - p2["x"]) ** 2 + (p1["y"] - p2["y"]) ** 2)


def _interception_risk(passer: dict, receiver: dict, opponents: list[dict], scale: float = 1.0) -> float:
    """Estimate interception probability (0-1) based on opponents near the pass lane."""
    pass_dist = _distance(passer, receiver)
    if pass_dist < 1 * scale:
        return 0.0

    dx = receiver["x"] - passer["x"]
    dy = receiver["y"] - passer["y"]
    risk = 0.0

    for opp in opponents:
        # Project opponent onto pass vector
        ox = opp["x"] - passer["x"]
        oy = opp["y"] - passer["y"]
        t = max(0, min(1, (ox * dx + oy * dy) / (pass_dist ** 2)))
        closest_x = passer["x"] + t * dx
        closest_y = passer["y"] + t * dy
        dist_to_lane = math.sqrt((opp["x"] - closest_x) ** 2 + (opp["y"] - closest_y) ** 2)

        if dist_to_lane < 8 * scale:
            risk = max(risk, 1.0 - (dist_to_lane / (8.0 * scale)))

    return min(risk, 0.95)


def lambda_handler(event, context):
    """Lambda handler — input: passer position, teammates, opponents."""
    body = json.loads(event.get("body", "{}")) if isinstance(event.get("body"), str) else event

    passer_pos = body["passer_position"]
    teammates = body["teammates"]
    opponents = body["opponents"]

    scale = _goal_line_x([passer_pos] + [t["position"] for t in teammates] + [o["position"] for o in opponents]) / SCRIMMAGE_GOAL_X
    options = []
    for tm in teammates:
        dist = round(_distance(passer_pos, tm["position"]), 1)
        risk = _interception_risk(passer_pos, tm["position"], [o["position"] for o in opponents], scale)
        success = round(max(0.05, 1.0 - risk - (dist / (120.0 * scale))), 2)

        options.append({
            "player_id": tm["player_id"],
            "distance": dist,
            "interception_risk": round(risk, 2),
            "success_probability": success,
            "recommended_type": "GROUND" if dist < 20 * scale else ("THROUGH" if success > 0.5 else "AERIAL"),
        })

    options.sort(key=lambda x: x["success_probability"], reverse=True)

    return {
        "statusCode": 200,
        "body": json.dumps({"pass_options": options}),
    }
