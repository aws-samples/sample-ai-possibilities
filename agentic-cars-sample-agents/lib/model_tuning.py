"""Request settings a model needs to answer at game speed.

Kimi K3.1 and Grok 4.7 think at high effort before every answer by default, which costs 3 to 6
seconds a turn for one short JSON command. At low effort they take about 1.5 to 3 seconds and
still return a valid command. Amazon Ergo thinks at a fixed level that no setting changes, and
the Nova models need nothing. Field names are the ones the Bedrock model cards document.
"""

import copy

_SETTINGS = (
    ("moonshotai.kimi", {"reasoning_effort": "low"}),
    ("xai.grok", {"reasoning": {"effort": "low"}}),
)


def request_fields(model_id: str) -> dict:
    """Keyword arguments for `BedrockModel`: the extra request fields this model needs, if any."""
    for family, fields in _SETTINGS:
        if family in (model_id or ""):
            return {"additional_request_fields": copy.deepcopy(fields)}
    return {}
