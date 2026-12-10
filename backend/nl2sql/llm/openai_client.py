"""OpenAI implementation of LLMClient (Responses API, strict JSON-schema output).

Credentials come from OPENAI_API_KEY (backend/.env or the environment); OPENAI_BASE_URL,
OPENAI_ORG_ID and OPENAI_PROJECT_ID are honoured by the SDK as usual. Keys are never hardcoded.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

import openai

from ..config import LLMCfg
from .base import LLMError, Usage


class OpenAILLM:
    def __init__(self, cfg: LLMCfg, client: openai.OpenAI | None = None):
        self.cfg = cfg
        self._client = client          # created lazily so the API can start without a key

    @property
    def client(self) -> openai.OpenAI:
        if self._client is None:
            if not os.environ.get("OPENAI_API_KEY", "x").strip():     # present but blank in .env
                raise LLMError("no OpenAI API key: set OPENAI_API_KEY in backend/.env")
            try:
                self._client = openai.OpenAI(timeout=self.cfg.timeout_s, max_retries=2)
            except openai.OpenAIError as e:       # raised when no API key resolves
                raise LLMError("no OpenAI API key: set OPENAI_API_KEY in backend/.env") from e
        return self._client

    def complete_json(self, *, stage: str, system_static: str, prompt: str, schema: dict,
                      effort: str, usage: Usage, max_tokens: int | None = None,
                      timeout_s: float | None = None, max_retries: int | None = None) -> dict[str, Any]:
        model = self.cfg.model_by_stage.get(stage) or self.cfg.model
        params: dict[str, Any] = dict(
            model=model,
            instructions=system_static,          # stable prefix -> automatic prompt caching
            input=prompt,
            text={"format": {"type": "json_schema", "name": re.sub(r"[^A-Za-z0-9_-]", "_", f"{stage}_result"),
                             "schema": schema, "strict": True}},
            max_output_tokens=max_tokens or self.cfg.max_tokens,
            prompt_cache_key=f"nl2sql-{stage}",
            store=False,                         # prompts contain schema and query results: don't retain
        )
        if self.cfg.reasoning_effort:
            params["reasoning"] = {"effort": effort}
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
            resp = client.responses.create(**params)
        except openai.AuthenticationError as e:
            raise LLMError(f"{stage}: OpenAI rejected the API key (check OPENAI_API_KEY)") from e
        except openai.PermissionDeniedError as e:
            raise LLMError(f"{stage}: this OpenAI key has no access to model {model}") from e
        except openai.NotFoundError as e:
            raise LLMError(f"{stage}: model {model!r} not found for this account "
                           "(set llm.model in config/settings.yaml)") from e
        except openai.BadRequestError as e:
            raise LLMError(f"{stage}: bad request: {e.message}") from e
        except openai.RateLimitError as e:
            raise LLMError(f"{stage}: rate limited or out of quota, retry later") from e
        except openai.APIStatusError as e:
            raise LLMError(f"{stage}: API error {e.status_code}: {e.message}") from e
        except openai.APIConnectionError as e:
            raise LLMError(f"{stage}: cannot reach the model API") from e

        u = resp.usage
        if u is not None:
            # OpenAI's input_tokens includes cached and cache-write tokens: split them out
            details = getattr(u, "input_tokens_details", None)
            cached = getattr(details, "cached_tokens", 0) or 0
            written = getattr(details, "cache_write_tokens", 0) or 0
            reasoning = getattr(getattr(u, "output_tokens_details", None), "reasoning_tokens", 0) or 0
            usage.add(stage, max(u.input_tokens - cached - written, 0), u.output_tokens, cached, written, reasoning,
                      model=model)

        if resp.status == "incomplete":
            reason = getattr(resp.incomplete_details, "reason", None)
            if reason == "content_filter":
                raise LLMError(f"{stage}: the model declined this request")
            raise LLMError(f"{stage}: response truncated ({reason or 'incomplete'})")
        if resp.status == "failed":
            raise LLMError(f"{stage}: model error: {getattr(resp.error, 'message', 'unknown')}")
        for item in resp.output or []:
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) == "refusal":
                    raise LLMError(f"{stage}: the model declined this request")

        text = resp.output_text
        if not text:
            raise LLMError(f"{stage}: empty response")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError(f"{stage}: invalid JSON from model") from e
