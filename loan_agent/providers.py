"""The OpenRouter Chat Completions provider."""

import json
import os

import httpx
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel

from loan_agent.model import (
    CREDENTIALS,
    EXTRACT_SYSTEM,
    MEMO_SYSTEM,
    NEEDS_CREDIT,
    SCHEMAS,
    UNAVAILABLE,
    Memo,
    ModelUnavailable,
    ask_twice,
)
from loan_agent.telemetry import record_usage, tracer

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
USER_AGENT = "loan-review-agent/0.1"


class ChatCompletions:
    """One Chat Completions endpoint. What differs between providers is the URL, headers, extra body and strictness."""

    def __init__(
        self, url: str, headers: dict, *, extra: dict | None = None, strict: bool = False, http: httpx.Client | None = None
    ):
        self.url = url
        self.headers = headers
        self.extra = extra or {}
        self.strict = strict
        self.http = http or httpx.Client(timeout=300)

    def _post(self, body: dict) -> dict:
        try:
            response = self.http.post(self.url, json=body, headers=self.headers)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in (401, 403):
                raise ModelUnavailable(f"{CREDENTIALS} (HTTP {status}{_detail(error.response)})") from error
            if status == 402:
                raise ModelUnavailable(NEEDS_CREDIT) from error
            raise ModelUnavailable(f"{UNAVAILABLE} (HTTP {status}{_detail(error.response)})") from error
        except (httpx.TransportError, ValueError) as error:
            raise ModelUnavailable(UNAVAILABLE) from error
        if not isinstance(data, dict):
            raise ModelUnavailable(UNAVAILABLE)
        return data

    def ask(self, model: str, system: str, content: str, name: str, schema: dict) -> tuple[str | None, dict, str | None]:
        """One request. Returns (answer text or None, usage, finish_reason)."""
        json_schema = {"name": name, "schema": schema} | ({"strict": True} if self.strict else {})
        attributes = {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": model,
            "server.address": httpx.URL(self.url).host,
        }
        with tracer.start_as_current_span(
            f"chat {model}",
            kind=SpanKind.CLIENT,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                data = self._post(
                    {
                        "model": model,
                        "max_tokens": 16000,
                        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                        "response_format": {"type": "json_schema", "json_schema": json_schema},
                        **self.extra,
                    }
                )
            except ModelUnavailable as error:
                span.set_status(Status(StatusCode.ERROR, error.message))
                raise
            usage = data.get("usage") or {}
            input_tokens, output_tokens = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
            cost = usage.get("cost") or 0.0
            try:
                choice = data["choices"][0]
                answer, finish = choice["message"]["content"], choice.get("finish_reason")
            except (KeyError, IndexError, TypeError):
                answer, finish = None, None
            usage = {"cost_usd": cost, "input_tokens": input_tokens, "output_tokens": output_tokens}
            record_usage(span, usage)
            if finish:
                span.set_attribute("gen_ai.response.finish_reasons", [finish])
        return answer, usage, finish


def _detail(response: httpx.Response) -> str:
    """The provider's own message for an HTTP error, as ": text" cut to 200 characters; empty when there is none."""
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return ""
    return f": {message[:200]}" if isinstance(message, str) and message else ""


def openrouter(key: str, http: httpx.Client | None = None) -> ChatCompletions:
    """OpenRouter, routed only to providers that support the json_schema (require_parameters)."""
    return ChatCompletions(
        OPENROUTER_URL,
        {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT},
        extra={"provider": {"require_parameters": True}},
        strict=True,
        http=http,
    )


def openrouter_key() -> str | None:
    """OPENROUTER_API_KEY. It is the only variable read, so a key meant for another provider is never sent here."""
    return os.environ.get("OPENROUTER_API_KEY") or None


class ChatCompletionsModel:
    def __init__(self, endpoint: ChatCompletions, model: str):
        self.endpoint = endpoint
        self.model = model
        self.name = model

    def _ask[M: BaseModel](self, system: str, content: str, schema: type[M]) -> tuple[M, dict]:
        def call() -> tuple[str | None, dict]:
            answer, usage, _ = self.endpoint.ask(self.model, system, content, schema.__name__, schema.model_json_schema())
            return answer, usage

        return ask_twice(call, schema)

    def extract(self, kind, text):
        return self._ask(EXTRACT_SYSTEM, f"Document kind: {kind}\n\n<document>\n{text}\n</document>", SCHEMAS[kind])

    def write_memo(self, facts):
        return self._ask(MEMO_SYSTEM, json.dumps(facts, indent=1, sort_keys=True), Memo)
