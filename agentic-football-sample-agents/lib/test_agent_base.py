"""Local test: create_invoke_handler answers each tick statelessly — no AWS, no network, no model call.
Run:  python3 lib/test_agent_base.py
The handler reuses one Agent on every tick. Unless it clears agent.messages, tick N's
prompt and reply are sent to the model again on tick N+1 (growing latency and tokens).
"""
import asyncio
import logging
import os
import sys
sys.path.insert(0, os.path.dirname(__file__))
from unittest.mock import patch
import agent_base
from fallback import DEF_CONFIG
from strands.models import Model
SEEN = []
class StubModel(Model):
    def __init__(self, *args, **kwargs):
        pass
    def update_config(self, **model_config):
        pass
    def get_config(self):
        return {}
    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError
        yield
    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        SEEN.append(list(messages))
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {}}}
        yield {"contentBlockDelta": {"delta": {"text": "[]"}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}
class StubApp:
    logger = logging.getLogger("stub")

    def entrypoint(self, fn):
        return fn


def run_ticks(n, **kwargs):
    SEEN.clear()
    with patch.object(agent_base, "BedrockModel", StubModel):
        agent = agent_base.create_agent("system prompt")
    invoke = agent_base.create_invoke_handler(
        StubApp(), agent, 1, "DEF", lambda *a: [], DEF_CONFIG, **kwargs
    )

    async def go():
        for _ in range(n):
            async for _ in invoke({"prompt": {"teamId": 0, "gameState": {}}}, None):
                pass

    asyncio.run(go())
    return [len(msgs) for msgs in SEEN]


def test_second_tick_does_not_see_first_tick():
    assert run_ticks(3) == [1, 1, 1], "FAIL: earlier ticks leaked into the context"


def test_clear_history_false_keeps_history():
    assert run_ticks(3, clear_history=False) == [1, 3, 5]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
    print(f"{len(fns)} tests passed")
