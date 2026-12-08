"""Stub model that always requests a tool: the handler must stop at the turn cap and still return a command."""
import asyncio
import json
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
sys.path.insert(0, os.path.dirname(__file__))
from test_helpers import mock_agentcore, GAME_STATE, TEAM_ID
mock_agentcore()
from strands import Agent, tool
from strands.models import Model
from fallback import build_fallback, DEF_CONFIG
from gateway_invoke_handler import create_gateway_invoke_handler
class LoopModel(Model):
    calls = 0
    def update_config(self, **kw): pass
    def get_config(self): return {}
    async def structured_output(self, *a, **kw): yield {}
    async def stream(self, messages, tool_specs=None, system_prompt=None, **kw):
        LoopModel.calls += 1
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": f"t{self.calls}", "name": "probe"}}}}
        yield {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}
class _Ctx:
    def __enter__(self): return self
    def __exit__(self, *a): pass
def test_tool_loop_is_capped():
    runs = []
    @tool
    def probe() -> str:
        """Probe."""
        runs.append(1)
        return "same"
    from test_helpers import _FakeApp
    app = _FakeApp()
    handler = create_gateway_invoke_handler(
        app, Agent(model=LoopModel(), tools=[probe], callback_handler=None), _Ctx(), 1, "DEF",
        build_fallback(DEF_CONFIG), DEF_CONFIG,
    )
    async def run():
        return [json.loads(x) async for x in handler({"prompt": json.dumps({"gameState": GAME_STATE, "teamId": TEAM_ID})}, None)]
    out = asyncio.run(run())
    assert len(runs) == 1 and LoopModel.calls <= 3, (len(runs), LoopModel.calls)
    assert out and out[0] and out[0][0]["commandType"]
if __name__ == "__main__":
    test_tool_loop_is_capped()
    print("Gateway invoke handler loop test passed.")
