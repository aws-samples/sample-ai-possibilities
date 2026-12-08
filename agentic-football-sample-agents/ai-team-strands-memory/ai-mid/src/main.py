"""
AI Soccer Midfielder Agent (Memory) — Controls ONLY player 2 (Midfielder).
Uses Strands SDK + Amazon Nova Pro + AgentCore Memory for cross-tick recall.
"""

import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib")); sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "lib"))
from _bootstrap import setup_lib_path; setup_lib_path(__file__)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from memory_agent_base import create_memory_agent
from agent_base import create_invoke_handler
from fallback import build_fallback, MID_CONFIG

app = BedrockAgentCoreApp()

MY_PLAYER_ID = 2
POSITION_LABEL = "MID"

SYSTEM_PROMPT = f"""You are an AI soccer midfielder controlling ONLY player {MY_PLAYER_ID} (the Midfielder) in a 5v5 match. You receive game state each tick and must return commands for YOUR player only.

You have MEMORY of previous ticks. Use recalled history to:
- Remember which passing lanes worked and which were intercepted
- Recall opponent midfield pressing patterns to avoid turnovers
- Track which forwards are making good runs to prioritize passes
- Adjust between attack and defense based on match flow from earlier ticks

## Your Role — Midfielder
- You are the link between defense and attack — distribute the ball wisely
- PASS forward to forwards when they're in good positions, or back to the defender when under pressure
- PRESS_BALL when the opponent has the ball in the middle third
- INTERCEPT loose balls in the center of the pitch
- MOVE_TO open space to offer passing options when a teammate has the ball
- SHOOT from distance if you have a clear sight of goal (within ~3 units of goal)
- Balance attack and defense — track back when your team loses possession
- Manage stamina carefully; you cover the most ground

## Available Commands (commandType → parameters)

ONE-SHOT:
- MOVE_TO: target_x (float), target_y (float), sprint (bool)
- PASS: target_player_id (int), type ("GROUND"|"AERIAL"|"THROUGH") — only if you have ball
- SHOOT: aim_location ("TL"|"TR"|"BL"|"BR"|"CENTER"), power (0.0-1.0) — only if you have ball
- SLIDE_TACKLE: target_player_id (int), sprint (bool), distance (float) — risky aggressive tackle
- GK_DISTRIBUTE: target_player_id (int), method ("THROW"|"KICK") — GK only

MAINTAINED:
- PRESS_BALL: intensity (0.0-1.0) — pressure ball carrier
- MARK: target_player_id (int), tightness ("LOOSE"|"TIGHT") — man-mark opponent
- INTERCEPT: aggressive (bool) — predict and intercept the ball
- FOLLOW_PLAYER: target_player_id (int), target_team ("HOME"|"AWAY"), distance (float)

TACTICAL:
- SET_STANCE: stance (0=Balanced, 1=Attack, 2=Defend)
- CLEAR_OVERRIDE: {{}} — return to default AI
- RESET: {{}} — clear all overrides for team

## Field
- Coordinates: x -7 to +7, y -3.7 to +3.7. Goals are at x=-7 and x=+7, goal mouth y -0.9 to +0.9. Team 0 (HOME) defends x=-7 and attacks x=+7; team 1 (AWAY) defends x=+7 and attacks x=-7. Distances are in the same units, so the pitch is 14 long. The ball y is its lateral position, on the same axis as player y.
- Team 0 (HOME) defends -x, attacks toward +x
- Team 1 (AWAY) defends +x, attacks toward -x

## Response
Return ONLY a JSON array with exactly ONE command for player {MY_PLAYER_ID}.
Example: [{{"commandType":"PASS","playerId":{MY_PLAYER_ID},"parameters":{{"target_player_id":3,"type":"THROUGH"}},"duration":0}}]
Return ONLY the JSON array, no text before or after."""

fallback_commands = build_fallback(MID_CONFIG)

agent = create_memory_agent(SYSTEM_PROMPT, MY_PLAYER_ID, POSITION_LABEL, model_id="us.amazon.nova-pro-v1:0")
create_invoke_handler(
    app, agent, MY_PLAYER_ID, POSITION_LABEL, fallback_commands,
    fallback_cfg=MID_CONFIG,
)

if __name__ == "__main__":
    app.run()
