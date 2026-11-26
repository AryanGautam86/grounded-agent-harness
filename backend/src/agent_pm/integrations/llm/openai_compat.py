"""OpenAI-compatible adapter (Groq, OpenRouter, vLLM, Ollama, llama.cpp server).

This is the port that lets the same agent tasks run on a small open model
instead of a frontier one. Structured output uses JSON mode plus the schema in
the system prompt, then validates locally with ``jsonschema``. Small models
break that contract often, and *how* they break it is the thing the harness
(``agent_pm.harness``) is built to measure and repair, so failures are raised
as :class:`StructuredOutputError` carrying the raw text rather than swallowed.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import jsonschema

from agent_pm.core.errors import IntegrationError, RateLimitedError
from agent_pm.core.logging import get_logger
from agent_pm.integrations.llm.base import LLMMessage, LLMResponse

logger = get_logger(__name__)


class StructuredOutputError(IntegrationError):
    """The model answered, but not with a valid object for the schema."""

    code = "structured_output_error"

    def __init__(self, message: str, *, raw: str, kind: str) -> None:
        super().__init__("llm", message, details={"raw": raw[:2000], "kind": kind})
        self.raw = raw
        self.kind = kind  # "json_syntax" | "schema"


JSON_INSTRUCTION = """\

## Output format
Reply with ONE JSON object and nothing else. It must validate against this JSON Schema:
{schema}
"""


class OpenAICompatClient:
    """Implements :class:`~agent_pm.integrations.llm.base.LLMClient`."""

    name = "openai-compat"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 120.0,
        max_rate_limit_waits: int = 8,
        max_wait_seconds: float | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        self._max_waits = max_rate_limit_waits
        self._max_wait_seconds = max_wait_seconds

    async def complete(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        model: str,
        max_tokens: int = 4096,
        temperature: float | None = None,
    ) -> LLMResponse:
        body = self._body(system, messages, model, max_tokens, temperature or 0.0)
        data = await self._post(body)
        return self._to_response(data, text=self._content(data))

    async def complete_json(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        model: str,
        schema: dict[str, Any],
        schema_name: str = "result",
        max_tokens: int = 4096,
    ) -> LLMResponse:
        system = system + JSON_INSTRUCTION.format(schema=json.dumps(schema))
        body = self._body(system, messages, model, max_tokens, 0.0)
        body["response_format"] = {"type": "json_object"}

        # A provider-side JSON rejection (Groq: 400 json_validate_failed) is
        # raised from _post as StructuredOutputError too.
        data = await self._post(body)
        raw = self._content(data)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StructuredOutputError(
                f"Output is not valid JSON: {exc.msg} at char {exc.pos}",
                raw=raw,
                kind="json_syntax",
            ) from exc

        if not isinstance(parsed, dict):
            raise StructuredOutputError(
                "Output is JSON but not an object", raw=raw, kind="schema"
            )

        errors = sorted(
            jsonschema.Draft202012Validator(schema).iter_errors(parsed),
            key=lambda e: list(e.path),
        )
        if errors:
            described = "; ".join(
                f"at '{'/'.join(map(str, e.path)) or '(root)'}': {e.message[:160]}"
                for e in errors[:5]
            )
            raise StructuredOutputError(
                f"Output does not match the schema: {described}", raw=raw, kind="schema"
            )

        return self._to_response(data, data_out=parsed)

    # ---- internals -------------------------------------------------------

    @staticmethod
    def _body(
        system: str,
        messages: list[LLMMessage],
        model: str,
        max_tokens: int,
        temperature: float,
    ) -> dict[str, Any]:
        return {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": "system", "content": system}]
            + [{"role": m.role, "content": m.content} for m in messages],
        }

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(self._max_waits + 1):
            response = await self._http.post("/chat/completions", json=body)
            if response.status_code == 429:
                if attempt == self._max_waits:
                    raise RateLimitedError("LLM provider rate limit reached")
                wait = self._retry_after(response, attempt)
                if self._max_wait_seconds is not None and wait > self._max_wait_seconds:
                    # e.g. a daily quota: waiting would only hang the caller.
                    raise RateLimitedError("LLM provider rate limit reached")
                logger.info("rate_limited", extra={"wait_seconds": wait})
                await asyncio.sleep(wait)
                continue
            if response.status_code == 400 and "json_validate_failed" in response.text:
                failed = ""
                try:
                    failed = response.json()["error"].get("failed_generation", "")
                except Exception:  # pragma: no cover - defensive
                    failed = response.text
                raise StructuredOutputError(
                    "Output is not valid JSON (rejected by provider JSON mode)",
                    raw=failed,
                    kind="json_syntax",
                )
            if response.status_code >= 400:
                raise IntegrationError(
                    "llm",
                    f"API returned {response.status_code}",
                    details={"body": response.text[:500]},
                )
            return response.json()
        raise RateLimitedError("LLM provider rate limit reached")  # pragma: no cover

    @staticmethod
    def _retry_after(response: httpx.Response, attempt: int) -> float:
        header = response.headers.get("retry-after")
        if header:
            try:
                return min(max(float(header), 1.0), 90.0)
            except ValueError:
                pass
        return min(2.0 * 2**attempt, 60.0)

    @staticmethod
    def _content(data: dict[str, Any]) -> str:
        try:
            return str(data["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            return ""

    @staticmethod
    def _to_response(
        data: dict[str, Any], *, text: str = "", data_out: dict[str, Any] | None = None
    ) -> LLMResponse:
        usage = data.get("usage") or {}
        choice = (data.get("choices") or [{}])[0]
        return LLMResponse(
            text=text,
            data=data_out or {},
            model=str(data.get("model", "")),
            input_tokens=int(usage.get("prompt_tokens", 0) or 0),
            output_tokens=int(usage.get("completion_tokens", 0) or 0),
            stop_reason=choice.get("finish_reason"),
        )

    async def aclose(self) -> None:
        await self._http.aclose()
