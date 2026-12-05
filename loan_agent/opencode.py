"""OpenCode Go: a subscription that serves the extractor over Chat Completions and the judge over Anthropic Messages."""

import json
import os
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


class ChatCompletionsModel:
    def __init__(self, key: str, model: str = GO_EXTRACT_MODEL, http: httpx.Client | None = None):
        self.key = key
        self.model = model
        self.name = model
        self.http = http or httpx.Client(timeout=300)

    def _post(self, body: dict) -> dict:
        try:
            response = self.http.post(f"{GO_BASE}/openai/v1/chat/completions", json=body, headers=headers(self.key))
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            message = CREDENTIALS if status in (401, 403) else NEEDS_CREDIT if status == 402 else UNAVAILABLE
            raise ModelUnavailable(message) from error
        except (httpx.TransportError, ValueError) as error:
            raise ModelUnavailable(UNAVAILABLE) from error

    def _ask[M: BaseModel](self, system: str, content: str, schema: type[M]) -> tuple[M, dict]:
        def call() -> tuple[str | None, dict]:
            data = self._post(
                {
                    "model": self.model,
                    "max_tokens": 16000,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema()},
                    },
                }
            )
            if not isinstance(data, dict):
                raise ModelUnavailable(UNAVAILABLE)
            usage = data.get("usage") or {}
            input_tokens, output_tokens = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
            cost = usage.get("cost") or list_cost(self.model, input_tokens, output_tokens)
            try:
                answer = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                answer = None
            return answer, {"cost_usd": cost, "input_tokens": input_tokens, "output_tokens": output_tokens}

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
