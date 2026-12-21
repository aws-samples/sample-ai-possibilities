"""Per-model request settings: only the models that need one get one."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from model_tuning import request_fields


def test_kimi_and_grok_are_asked_for_low_effort():
    assert request_fields("us.moonshotai.kimi-k3.1") == {"additional_request_fields": {"reasoning_effort": "low"}}
    assert request_fields("global.xai.grok-4.7") == {"additional_request_fields": {"reasoning": {"effort": "low"}}}


def test_other_models_get_nothing():
    for model in ("us.amazon.nova-micro-v1:0", "us.amazon.nova-pro-v1:0", "us.amazon.ergo-1.0", "", None):
        assert request_fields(model) == {}


def test_the_settings_handed_out_are_a_copy():
    request_fields("us.xai.grok-4.7")["additional_request_fields"]["reasoning"]["effort"] = "xhigh"
    assert request_fields("us.xai.grok-4.7")["additional_request_fields"]["reasoning"]["effort"] == "low"
