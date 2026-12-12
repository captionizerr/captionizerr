from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ..pricing import Usage


class ProviderError(RuntimeError):
    """A request failed in a way the pipeline should report (not retry blindly)."""


class CreditError(ProviderError):
    """The AI account has no credit left: not this job's fault, so the job waits instead of failing."""


_NO_CREDIT = ("credit balance is too low", "insufficient_quota", "insufficient credits", "exceeded your current quota")


def api_error(status: int, message: str) -> ProviderError:
    """The right error for a failed request: CreditError when the account ran out of money."""
    text = f"{status}: {message}"
    broke = status == 402 or any(x in message.lower() for x in _NO_CREDIT)
    return CreditError(text) if broke else ProviderError(text)


class RefusalError(ProviderError):
    """The model (and any fallback) declined the request."""


@dataclass
class ProviderResult:
    text: str
    usage: Usage
    model: str                 # model that actually served the answer
    stop_reason: str | None
    request_id: str | None = None
    notes: list[str] = field(default_factory=list)
    thinking_tokens: int = 0   # part of usage.output_tokens, when the provider reports it

    @property
    def truncated(self) -> bool:
        """The answer stopped at the output limit, so its last line may be half a line."""
        return self.stop_reason in ("max_tokens", "length", "model_context_window_exceeded")


class Provider(Protocol):
    name: str
    model: str

    def complete(self, system: str, context: str, work: str) -> ProviderResult:
        """`system` and `context` are stable and may be cached; `work` is the per-request part."""
        ...
