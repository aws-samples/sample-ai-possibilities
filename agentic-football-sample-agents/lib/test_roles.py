"""Tests for the role a match gives a player (the turn's positionLabel).

Run:  python -m pytest lib/test_roles.py

A squad slot's role follows the team's formation: slot 2 is a defender in
2-1-1 and a midfielder in 1-1-2. The platform sends the role with every turn.
By default an agent ignores it and plays the role its system prompt describes.
With follow_match_role=True an agent written for another role is told, and its
rule-based fallback plays the match role too.
"""

import asyncio
import json
import sys
import types

# agent_base imports the Strands SDK at module level; these tests never call a model.
for _name in ("strands", "strands.models"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
sys.modules["strands"].Agent = object
sys.modules["strands.models"].BedrockModel = object

from agent_base import create_invoke_handler  # noqa: E402
from fallback import (  # noqa: E402
    DEF_CONFIG, FWD1_CONFIG, FWD2_CONFIG, GK_CONFIG, MID_CONFIG, build_fallback, config_for_role,
)
from state import ROLE_PLAY, role_for_match, summarize_state  # noqa: E402
from test_helpers import GAME_STATE  # noqa: E402

HOME, SLOT = 0, 2


class _App:
    class logger:
        lines: list = []

        @classmethod
        def info(cls, msg): cls.lines.append(msg)
        warn = error = info

    def entrypoint(self, fn):
        return fn


class Recorder:
    """A model that cannot be parsed, and remembers the briefing it was given."""
    def __init__(self):
        self.briefings = []

    def __call__(self, briefing):
        self.briefings.append(briefing)
        return "I am not sure what to do."


def turn(model, *, written="MID", config=MID_CONFIG, role=None, follow=True):
    """One turn through the real handler; returns the commands it answered with."""
    _App.logger.lines = []
    handler = create_invoke_handler(
        _App(), model, SLOT, written, build_fallback(config), fallback_cfg=config, follow_match_role=follow,
    )
    prompt = {"gameState": GAME_STATE, "teamId": HOME, "myPlayers": [SLOT]}
    if role is not None:
        prompt["positionLabel"] = role

    async def run():
        return [chunk async for chunk in handler({"prompt": json.dumps(prompt)}, None)]

    return json.loads(asyncio.run(run())[0])


def unparseable(_briefing):
    return "I am not sure what to do."


def failing(_briefing):
    raise RuntimeError("model call failed")


def expected(config):
    return build_fallback(config)(GAME_STATE, HOME, SLOT)


# --- off by default: the system prompt alone decides the role ---

def test_by_default_a_role_in_the_turn_changes_nothing():
    plain, sent = Recorder(), Recorder()
    handler = create_invoke_handler(_App(), plain, SLOT, "MID", build_fallback(MID_CONFIG), fallback_cfg=MID_CONFIG)
    prompt = {"gameState": GAME_STATE, "teamId": HOME, "myPlayers": [SLOT]}

    async def run(h, p):
        return [chunk async for chunk in h({"prompt": json.dumps(p)}, None)]

    without = asyncio.run(run(handler, prompt))
    handler = create_invoke_handler(_App(), sent, SLOT, "MID", build_fallback(MID_CONFIG), fallback_cfg=MID_CONFIG)
    with_role = asyncio.run(run(handler, {**prompt, "positionLabel": "DEF"}))

    assert with_role == without                      # same commands
    assert sent.briefings == plain.briefings         # same text to the model
    assert turn(failing, role="DEF", follow=False) == expected(MID_CONFIG)


def test_when_following_the_model_is_told_its_match_role():
    model = Recorder()
    turn(model, role="DEF")
    assert ">>> YOUR ROLE THIS MATCH: DEF." in model.briefings[0]


# --- which role applies ---

def test_no_role_in_the_turn_keeps_the_agent_as_written():
    assert role_for_match({}, "MID") is None
    assert role_for_match({"positionLabel": None}, "MID") is None


def test_the_same_role_is_not_a_change():
    assert role_for_match({"positionLabel": "MID"}, "MID") is None
    # FWD1 and FWD2 are both forwards: the match saying FWD changes nothing for them.
    assert role_for_match({"positionLabel": "FWD"}, "FWD1") is None
    assert role_for_match({"positionLabel": "fwd"}, "FWD2") is None


def test_a_different_role_is_returned():
    assert role_for_match({"positionLabel": "DEF"}, "MID") == "DEF"
    assert role_for_match({"positionLabel": " mid "}, "FWD1") == "MID"


def test_an_unknown_role_is_ignored():
    assert role_for_match({"positionLabel": "SWEEPER"}, "MID") is None
    assert role_for_match({"positionLabel": 3}, "MID") is None


# --- what the model is told ---

def test_the_briefing_is_unchanged_without_a_match_role():
    for label in ("GK", "DEF", "MID", "FWD1", "FWD2"):
        assert summarize_state(GAME_STATE, HOME, SLOT, label) == summarize_state(GAME_STATE, HOME, SLOT, label, None)
        assert "YOUR ROLE THIS MATCH" not in summarize_state(GAME_STATE, HOME, SLOT, label)


def test_the_briefing_states_the_match_role_and_how_to_play_it():
    briefing = summarize_state(GAME_STATE, HOME, SLOT, "MID", "DEF")
    assert f">>> YOUR PLAYER (DEF, id={SLOT})" in briefing
    assert ">>> YOUR ROLE THIS MATCH: DEF." in briefing
    assert ROLE_PLAY["DEF"] in briefing


def test_a_player_moved_up_front_gets_the_forward_extras():
    briefing = summarize_state(GAME_STATE, HOME, SLOT, "DEF", "FWD")
    assert "distOppGoal=" in briefing.split(">>> YOUR PLAYER")[1].split("\n")[0]
    assert "Opponents (defenders to watch):" in briefing


# --- the rule-based fallback ---

def test_without_a_match_role_the_agents_own_fallback_plays():
    assert turn(unparseable) == expected(MID_CONFIG)
    assert turn(unparseable, role="MID") == expected(MID_CONFIG)


def test_the_fallback_plays_the_match_role():
    assert expected(DEF_CONFIG) != expected(MID_CONFIG), "fixture cannot tell the two plays apart"
    assert turn(unparseable, role="DEF") == expected(DEF_CONFIG)


def test_the_fallback_plays_the_match_role_when_the_model_call_fails():
    assert turn(failing, role="DEF") == expected(DEF_CONFIG)
    assert turn(failing) == expected(MID_CONFIG)


def test_a_custom_fallback_is_kept_when_the_role_matches():
    # A team variant with its own tuned config must not be swapped for the standard one.
    custom = FWD1_CONFIG
    assert turn(unparseable, written="FWD1", config=custom, role="FWD") == expected(custom)


def test_the_log_says_which_role_is_being_played():
    turn(unparseable, role="DEF")
    assert any("MID agent (playing DEF this match) invoked" in line for line in _App.logger.lines)


def test_each_role_has_a_play_and_forwards_split_the_flanks():
    assert config_for_role("GK", 0) is GK_CONFIG
    assert config_for_role("DEF", 2) is DEF_CONFIG
    assert config_for_role("MID", 3) is MID_CONFIG
    assert config_for_role("FWD", 3) is FWD1_CONFIG
    assert config_for_role("FWD", 4) is FWD2_CONFIG
