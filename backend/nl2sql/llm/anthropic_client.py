"""Claude via the official Anthropic SDK.

* Structured outputs (output_config.format json_schema) -> every stage returns valid JSON.
* Effort per stage (output_config.effort): low for rewrite/selection/answer, high for SQL.
* Stable instructions are sent as a cached system block; per-request schema context
  goes in the user message, after the cache breakpoint.
* Server-side refusal fallback (beta) is on by default and can be disabled in config.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import anthropic

from ..config import LLMCfg
from .base import LLMError, Usage

log = logging.getLogger(__name__)
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicLLM:
    def __init__(self, cfg: LLMCfg, client: anthropic.Anthropic | None = None):
        self.cfg = cfg
        # Credentials resolve from ANTHROPIC_API_KEY / ant auth profile; never hardcode keys.
        self.client = client or anthropic.Anthropic(timeout=cfg.timeout_s, max_retries=2)

    def complete_json(self, *, stage: str, system_static: str, prompt: str, schema: dict,
                      effort: str, usage: Usage, max_tokens: int | None = None,
                      timeout_s: float | None = None, max_retries: int | None = None) -> dict[str, Any]:
        model = self.cfg.model_by_stage.get(stage) or self.cfg.model
        params: dict[str, Any] = dict(
            model=model,
            max_tokens=max_tokens or self.cfg.max_tokens,
            system=[{"type": "text", "text": system_static, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        )
        client = self.client
        opts = {}
        if stage in self.cfg.stage_timeout_s:
            opts["timeout"] = self.cfg.stage_timeout_s[stage]
        if stage in self.cfg.stage_max_retries:
            opts["max_retries"] = self.cfg.stage_max_retries[stage]
        if timeout_s is not None:            # the question's time limit (orchestrator)
            opts["timeout"] = min(opts.get("timeout", self.cfg.timeout_s), timeout_s)
        if max_retries is not None:
            opts["max_retries"] = min(opts.get("max_retries", max_retries), max_retries)
        if opts and hasattr(client, "with_options"):
            client = client.with_options(**opts)
        try:
            if self.cfg.server_side_fallback:
                resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **params)
            else:
                resp = client.messages.create(**params)
        except TypeError as e:
            # the SDK raises TypeError before sending when no credentials resolve
            if "authentication" not in str(e).lower():
                raise
            raise LLMError(f"{stage}: no Claude credentials: set ANTHROPIC_API_KEY in backend/.env "
                           "or run `ant auth login`") from e
        except anthropic.AuthenticationError as e:
            raise LLMError(f"{stage}: Claude rejected the API key (check ANTHROPIC_API_KEY)") from e
        except anthropic.BadRequestError as e:
            raise LLMError(f"{stage}: bad request: {e.message}") from e
        except anthropic.RateLimitError as e:
            raise LLMError(f"{stage}: rate limited, retry later") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"{stage}: API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError(f"{stage}: cannot reach the model API") from e

        u = resp.usage
        usage.add(stage, u.input_tokens, u.output_tokens,
                  getattr(u, "cache_read_input_tokens", 0) or 0,
                  getattr(u, "cache_creation_input_tokens", 0) or 0, model=model)
        if resp.stop_reason == "refusal":
            raise LLMError(f"{stage}: the model declined this request")
        if resp.stop_reason == "max_tokens":
            raise LLMError(f"{stage}: response truncated at max_tokens")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise LLMError(f"{stage}: no text block in response")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError(f"{stage}: invalid JSON from model") from e
