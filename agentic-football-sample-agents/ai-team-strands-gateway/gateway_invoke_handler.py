"""Invoke handler for Gateway-enabled agents.

Similar to the shared lib's agent_base.create_invoke_handler, but wraps
the agent call inside the MCPClient context manager so Gateway tools
are available during invocation.
"""

import json
import time
from typing import Callable
from strands import Agent
from strands.hooks import BeforeInvocationEvent, BeforeModelCallEvent, BeforeToolCallEvent
from strands.tools.mcp.mcp_client import MCPClient

from agent_base import parse_prompt, plays_for, team_id_from
from parsing import parse_commands
from state import summarize_state
from fallback import FallbackConfig, build_last_resort


def create_gateway_invoke_handler(
    app,
    agent: Agent,
    mcp_client: MCPClient,
    my_player_id: int,
    position_label: str,
    fallback_fn: Callable[[dict, int, int], list[dict]],
    fallback_cfg: FallbackConfig,
    follow_match_role: bool = False,
):
    """Register the @app.entrypoint handler with Gateway MCP context.

    ``follow_match_role`` works as in lib/agent_base.create_invoke_handler: off
    by default; on, the agent plays the role the team's formation gives it.
    """
    log = app.logger
    last_resort = build_last_resort(fallback_cfg, my_player_id)
    max_turns = 3  # Strands has no `limits`; counted via hooks. Tools allowed on turn 1 only
    turns = [0]
    agent.hooks.add_callback(BeforeInvocationEvent, lambda e: turns.__setitem__(0, 0))
    agent.hooks.add_callback(BeforeModelCallEvent, lambda e: turns.__setitem__(0, turns[0] + 1))
    def guard_tool(event: BeforeToolCallEvent):
        if turns[0] > 1:
            event.cancel_tool = "Tool limit reached. Answer now with the JSON commands."
        if turns[0] >= max_turns:
            event.invocation_state["request_state"]["stop_event_loop"] = True
    agent.hooks.add_callback(BeforeToolCallEvent, guard_tool)

    @app.entrypoint
    async def invoke(payload, context):
        # Parsed once, outside the try, so the error handler can reuse it
        # rather than re-parsing and raising a second exception.
        prompt_data = parse_prompt(payload)
        team_id = team_id_from(prompt_data, log, position_label)
        fallback_now, last_resort_now = fallback_fn, last_resort
        try:
            game_state = prompt_data.get("gameState", {})

            # Honor myPlayers from payload if present, otherwise use configured player ID
            my_players = prompt_data.get("myPlayers", [my_player_id])
            effective_pid = my_players[0] if my_players else my_player_id

            match_role, fallback_now, last_resort_now = plays_for(
                prompt_data, position_label, fallback_fn, last_resort, effective_pid, follow_match_role
            )
            state_summary = summarize_state(
                game_state, team_id, effective_pid, position_label, match_role
            )
            playing = f" (playing {match_role} this match)" if match_role else ""
            log.info(f"{position_label} gateway agent{playing} invoked for team {team_id}, controlling player {effective_pid}")

            agent.messages.clear()  # each tick is independent; stops tool history piling up

            # Use MCP client context so Gateway tools are available
            start = time.monotonic()
            with mcp_client:
                response = agent(state_summary)
            response_text = str(response)
            log.info(f"{position_label} invocation done: stop_reason={response.stop_reason} "
                     f"elapsed={time.monotonic() - start:.2f}s tools={list(response.metrics.tool_metrics)}")

            commands = parse_commands(response_text, team_id, effective_pid)

            if commands:
                log.info(f"LLM+tools returned {len(commands)} commands: "
                         f"{[c.get('commandType') for c in commands]}")
                yield json.dumps(commands)
            else:
                log.warn(f"LLM parse failed, using fallback. Response: {response_text[:200]}")
                commands = fallback_now(game_state, team_id, effective_pid)
                yield json.dumps(commands)

        except Exception as e:
            log.error(f"{position_label} gateway agent error: {e}")
            try:
                # Reuse the payload parsed at entry — re-parsing an
                # already-decoded dict raised TypeError here, which the bare
                # except swallowed, skipping the rule-based fallback.
                my_players = prompt_data.get("myPlayers", [my_player_id])
                effective_pid = my_players[0] if my_players else my_player_id
                commands = fallback_now(
                    prompt_data.get("gameState", {}), team_id, effective_pid,
                )
                yield json.dumps(commands)
            except Exception as fallback_error:
                log.error(f"{position_label} gateway fallback also failed: {fallback_error}")
                cmd = dict(last_resort_now)
                cmd["teamId"] = team_id
                yield json.dumps([cmd])

    return invoke
