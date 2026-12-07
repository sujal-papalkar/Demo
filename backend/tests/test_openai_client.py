"""OpenAI provider: request shape and response handling, with a fake SDK client (no network)."""
from types import SimpleNamespace as NS

import pytest

from nl2sql.config import LLMCfg, Settings
from nl2sql.llm.base import LLMError, Usage
from nl2sql.llm.openai_client import OpenAILLM
from nl2sql.pipeline.prompts import GENERATE_SCHEMA


def fake_client(resp):
    calls = []

    def create(**kw):
        calls.append(kw)
        return resp
    return NS(responses=NS(create=create)), calls


def response(text='{"answer": "ok"}', status="completed", output=(), reason=None):
    usage = NS(input_tokens=1200, output_tokens=40,
               input_tokens_details=NS(cached_tokens=1024, cache_write_tokens=0),
               output_tokens_details=NS(reasoning_tokens=12))
    return NS(status=status, output_text=text, output=list(output), usage=usage,
              incomplete_details=NS(reason=reason) if reason else None, error=None)


def call(llm, schema=None, effort="high"):
    u = Usage()
    out = llm.complete_json(stage="generate", system_static="SYSTEM", prompt="QUESTION: x",
                            schema=schema or GENERATE_SCHEMA, effort=effort, usage=u)
    return out, u


def test_request_shape_and_usage():
    client, calls = fake_client(response('{"status":"ok","sql":"SELECT 1","explanation":"","assumptions":[],'
                                         '"clarifying_question":"","options":[]}'))
    out, u = call(OpenAILLM(LLMCfg(model="gpt-6-luna"), client=client))
    assert out["sql"] == "SELECT 1"
    kw = calls[0]
    assert kw["model"] == "gpt-6-luna" and kw["instructions"] == "SYSTEM" and kw["input"] == "QUESTION: x"
    fmt = kw["text"]["format"]
    assert fmt["type"] == "json_schema" and fmt["strict"] is True and fmt["schema"] is GENERATE_SCHEMA
    assert kw["reasoning"] == {"effort": "high"} and kw["store"] is False
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.reasoning_tokens) == (176, 40, 1024, 12)
    assert u.total_input == 1200


def test_reasoning_effort_can_be_turned_off():
    client, calls = fake_client(response())
    call(OpenAILLM(LLMCfg(model="gpt-4.1", reasoning_effort=False), client=client))
    assert "reasoning" not in calls[0]


@pytest.mark.parametrize("resp,match", [
    (response(text="", output=[NS(type="message", content=[NS(type="refusal", refusal="no")])]), "declined"),
    (response(status="incomplete", reason="max_output_tokens"), "truncated"),
    (response(status="incomplete", reason="content_filter"), "declined"),
    (response(text="not json"), "invalid JSON"),
    (response(text=""), "empty"),
])
def test_bad_responses_raise_llm_error(resp, match):
    client, _ = fake_client(resp)
    with pytest.raises(LLMError, match=match):
        call(OpenAILLM(LLMCfg(), client=client))


def test_blank_api_key_is_reported_clearly(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with pytest.raises(LLMError, match="OPENAI_API_KEY"):
        call(OpenAILLM(LLMCfg()))


def test_factory_picks_provider():
    from nl2sql.factory import build_llm
    from nl2sql.llm.anthropic_client import AnthropicLLM
    s = Settings()
    assert isinstance(build_llm(s), OpenAILLM)                 # default
    s.llm.provider = "anthropic"
    assert isinstance(build_llm(s), AnthropicLLM)
    s.llm.provider = "other"
    with pytest.raises(ValueError):
        build_llm(s)
