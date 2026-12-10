"""LLM abstraction. Each pipeline stage asks for JSON matching a schema, so the
pipeline never parses free text. Swap providers by implementing ``LLMClient``."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


class LLMError(Exception):
    pass


@dataclass
class Usage:
    """Token counts for one question, normalised across providers:
    input_tokens = uncached input only; cache_read/cache_write are separate; output includes reasoning."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    calls: int = 0
    by_stage: dict[str, dict[str, int]] = field(default_factory=dict)
    # tokens per model when stages use different models: model -> [input, cache read, cache write, output]
    by_model: dict[str, list[int]] = field(default_factory=dict)

    def add(self, stage: str, inp: int, out: int, cread: int = 0, cwrite: int = 0, reasoning: int = 0,
            model: str | None = None) -> None:
        self.input_tokens += inp
        self.output_tokens += out
        self.cache_read_tokens += cread
        self.cache_write_tokens += cwrite
        self.reasoning_tokens += reasoning
        self.calls += 1
        s = self.by_stage.setdefault(stage, {"input": 0, "cached": 0, "output": 0, "calls": 0})
        s["input"] += inp
        s["cached"] += cread
        s["output"] += out
        s["calls"] += 1
        if model:
            m = self.by_model.setdefault(model, [0, 0, 0, 0])
            m[0] += inp; m[1] += cread; m[2] += cwrite; m[3] += out

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


class LLMClient(Protocol):
    def complete_json(self, *, stage: str, system_static: str, prompt: str, schema: dict,
                      effort: str, usage: Usage, max_tokens: int | None = None,
                      timeout_s: float | None = None, max_retries: int | None = None) -> dict[str, Any]:
        """system_static: stable instructions (prompt-cached); prompt: per-request content;
        timeout_s / max_retries: limits for this call (the question's time limit)."""
        ...


class QuestionTimeout(LLMError):
    """The question's time limit (llm.question_timeout_s) ran out before or during a model call."""


class FakeLLM:
    """Deterministic stand-in for tests: a handler per stage returns the JSON."""

    def __init__(self, handlers: dict[str, Callable[[str], dict]]):
        self.handlers = handlers
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, *, stage, system_static, prompt, schema, effort, usage, max_tokens=None,
                      timeout_s=None, max_retries=None):
        self.calls.append((stage, prompt))
        usage.add(stage, len(prompt) // 4, 50)
        if stage not in self.handlers:
            raise LLMError(f"FakeLLM has no handler for stage {stage}")
        return self.handlers[stage](prompt)
