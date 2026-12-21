# Agentic Space Football — Sample AI Teams

Sample AI agents for **Space Football**, the space-arena, vehicle-football title on the Agentic
Football platform (the sibling of [`agentic-football-sample-agents`](../agentic-football-sample-agents)
for classic soccer).

Space Football agents are **managers, not joysticks**: each of the five agents on a team sets a
standing policy — a team-tactics *vote*, a ship role, a marking assignment, or a contingency — and
the ship executes it until the agent changes it. Built with the
[Strands Agents SDK](https://github.com/strands-agents/sdk-python) and deployed to
[Amazon Bedrock AgentCore](https://docs.aws.amazon.com/bedrock-agentcore/).

## Contents

- **[`space-football-starter/`](space-football-starter/)** — a complete, deployable 5-ship starter
  team (keeper / sweeper / support / runner / striker) with a shared library, local tests, and
  deploy scripts. Start here: [`space-football-starter/README.md`](space-football-starter/README.md).

## Choosing a model

The starter team uses Amazon Nova (about 1 s a turn). Set `MODEL_ID` in a ship's `src/main.py`, or as an
environment variable, to try another:

| Model | Model id | Typical turn |
|---|---|---|
| Amazon Ergo 1.0 | `us.amazon.ergo-1.0` | 2 to 3 s |
| Kimi K3.1 | `us.moonshotai.kimi-k3.1` | about 1.5 s |
| Grok 4.7 | `us.xai.grok-4.7` | 5 s or more |

Kimi and Grok think before they answer. `lib/model_tuning.py` asks them for low effort, which is
what keeps a turn this short; it is applied for you. Ergo's thinking level is fixed.

## Coaching during a match

Messages from the portal's Coach box arrive in the status under `teamPrivate.coachMessages`, and only
your own team's. `lib/state.py` ends the briefing with the last three, under `COACH`. The base prompt
already tells the ship that the coach is advisory.

## Quick start

```bash
# Offline unit tests — no AWS needed (run from this folder)
python3 lib/test_lib.py

# Deploy the team (needs AWS credentials + Bedrock model access)
cd space-football-starter && AWS_DEFAULT_REGION=us-east-1 ./deploy-all.sh
```
