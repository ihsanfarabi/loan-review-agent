"""The Chat Completions providers (OpenCode Go and OpenRouter), and Go's Anthropic Messages judge client."""

import json
import os
from urllib.parse import urlparse
from uuid import uuid4

import anthropic
import httpx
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

GO_BASE = "https://opencode.ai/inference/go"
GO_EXTRACT_MODEL = "deepseek-v4.1-flash"
GO_JUDGE_MODEL = "qwen3.8-flash"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
USER_AGENT = "loan-review-agent/0.1"
SESSION = f"ses_{uuid4().hex}"  # Go rejects requests without a session id; one per process.

PRICES = {  # US dollars per million tokens: (input, output)
    "deepseek-v4.1-flash": (0.15, 0.60),
    "qwen3.8-flash": (0.15, 0.47),
}


def list_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """List price of a call; 0.0 for an unknown model. Ignores cache discounts and Go's weekday peak multiplier."""
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "x-opencode-session": SESSION, "User-Agent": USER_AGENT}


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
                raise ModelUnavailable(CREDENTIALS) from error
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
        data = self._post(
            {
                "model": model,
                "max_tokens": 16000,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                "response_format": {"type": "json_schema", "json_schema": json_schema},
                **self.extra,
            }
        )
        usage = data.get("usage") or {}
        input_tokens, output_tokens = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
        cost = usage.get("cost") or list_cost(model, input_tokens, output_tokens)
        try:
            choice = data["choices"][0]
            answer, finish = choice["message"]["content"], choice.get("finish_reason")
        except (KeyError, IndexError, TypeError):
            answer, finish = None, None
        return answer, {"cost_usd": cost, "input_tokens": input_tokens, "output_tokens": output_tokens}, finish


def _detail(response: httpx.Response) -> str:
    """The provider's own message for an HTTP error, as ": text" cut to 200 characters; empty when there is none."""
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return ""
    return f": {message[:200]}" if isinstance(message, str) and message else ""


def go(key: str, http: httpx.Client | None = None) -> ChatCompletions:
    return ChatCompletions(f"{GO_BASE}/openai/v1/chat/completions", headers(key), http=http)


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
    """ANTHROPIC_AUTH_TOKEN, only when ANTHROPIC_BASE_URL is OpenRouter: the URL is fixed here, so a token meant
    for another gateway must never be sent to it."""
    host = urlparse(os.environ.get("ANTHROPIC_BASE_URL", "")).hostname
    return os.environ.get("ANTHROPIC_AUTH_TOKEN") if host == "openrouter.ai" else None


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


def judge_client(key: str, http_client=None) -> anthropic.Anthropic:
    """Go's Anthropic endpoint. Bearer auth only: auth_token is set, so no x-api-key is ever sent, even when
    ANTHROPIC_API_KEY is in the environment (that is a real Anthropic key and must not go to a third party)."""
    # The SDK merges ANTHROPIC_CUSTOM_HEADERS (a user's own gateway headers) into every request;
    # hide it while the client is built so none of them reach opencode.ai.
    custom = os.environ.pop("ANTHROPIC_CUSTOM_HEADERS", None)
    try:
        return anthropic.Anthropic(
            base_url=f"{GO_BASE}/anthropic",
            api_key=None,
            auth_token=key,
            default_headers=headers(key),
            http_client=http_client,
        )
    finally:
        if custom is not None:
            os.environ["ANTHROPIC_CUSTOM_HEADERS"] = custom
