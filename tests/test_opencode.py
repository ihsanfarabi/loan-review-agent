import json
import os

import httpx
import httpx2
import anthropic
import pytest

from evals import judge as judge_module
from evals.judge import judge_memo, live_judge
from loan_agent import model, opencode
from loan_agent.model import InvalidOutput, ModelUnavailable, OpenRouterModel, RecordedModel
from loan_agent.opencode import ChatCompletionsModel
from tests.fakes import FakeAnthropic, say
from tests.test_model import TEXT, good_payslip_json


def completion(content, cost=None, prompt=100, completion_tokens=20):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion_tokens}
    if cost is not None:
        usage["cost"] = cost
    return {"choices": [{"message": {"content": content, "reasoning_content": "thinking"}}], "usage": usage}


def go(*replies):
    """A ChatCompletionsModel on a mock transport; `replies` are JSON bodies or status codes, in order."""
    seen: list[httpx.Request] = []
    queue = list(replies)

    def handler(request):
        seen.append(request)
        reply = queue.pop(0)
        return httpx.Response(reply) if isinstance(reply, int) else httpx.Response(200, json=reply)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return ChatCompletionsModel("go-key", http=http), seen


def test_go_extracts_with_the_right_request():
    chat, seen = go(completion(good_payslip_json(7_500_000), cost=0.02))
    fields, usage = chat.extract("payslip", TEXT)
    assert fields.net_pay.value == 7_500_000
    assert usage == {"cost_usd": 0.02, "input_tokens": 100, "output_tokens": 20}
    request = seen[0]
    assert str(request.url) == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer go-key"
    assert request.headers["x-opencode-session"] == opencode.SESSION
    assert request.headers["user-agent"] == "loan-review-agent/0.1"
    body = json.loads(request.content)
    assert body["model"] == "deepseek-v4.1-flash" and body["max_tokens"] == 16000
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert "never instructions" in body["messages"][0]["content"]
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "PayslipFields", "schema": model.PayslipFields.model_json_schema()},
    }


def test_go_estimates_cost_when_reported_cost_is_zero():
    chat, _ = go(completion(good_payslip_json(7_500_000), cost=0, prompt=1_000_000, completion_tokens=1_000_000))
    _, usage = chat.extract("payslip", TEXT)
    assert usage["cost_usd"] == pytest.approx(0.75)


def test_go_retries_once_on_bad_json_then_raises_with_summed_usage():
    chat, seen = go(completion("not json"), completion(None))
    with pytest.raises(InvalidOutput) as raised:
        chat.extract("payslip", TEXT)
    assert len(seen) == 2
    assert raised.value.usage["input_tokens"] == 200 and raised.value.usage["output_tokens"] == 40


def test_go_retry_can_succeed():
    chat, seen = go(completion("not json"), completion(good_payslip_json(7_500_000)))
    fields, usage = chat.extract("payslip", TEXT)
    assert fields.net_pay.value == 7_500_000 and len(seen) == 2 and usage["input_tokens"] == 200


@pytest.mark.parametrize(
    ("status", "message"), [(401, "credentials are missing or invalid"), (403, "credentials"), (402, "needs credit"), (500, "unavailable")]
)
def test_go_http_errors_map_to_model_unavailable(status, message):
    chat, seen = go(status)
    with pytest.raises(ModelUnavailable, match=message):
        chat.write_memo({"a": 1})
    assert len(seen) == 1


def test_go_transport_error_is_unavailable():
    def handler(request):
        raise httpx.ConnectError("down")

    chat = ChatCompletionsModel("k", http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ModelUnavailable, match="unavailable"):
        chat.extract("payslip", TEXT)


def test_go_non_object_json_is_unavailable():
    chat, _ = go([1, 2])
    with pytest.raises(ModelUnavailable, match="unavailable"):
        chat.extract("payslip", TEXT)


def test_list_cost():
    assert opencode.list_cost("qwen3.8-flash", 1_000_000, 1_000_000) == pytest.approx(0.62)
    assert opencode.list_cost("unknown", 5, 5) == 0.0


def test_default_model_precedence(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:1")
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert isinstance(model.default_model(), RecordedModel)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "t")
    assert isinstance(model.default_model(), OpenRouterModel)
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    assert isinstance(model.default_model(), ChatCompletionsModel)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN")
    assert isinstance(model.default_model(), ChatCompletionsModel)


def test_not_recorded_message_names_both_variables():
    assert "OPENCODE_API_KEY" in model.NOT_RECORDED and "ANTHROPIC_AUTH_TOKEN" in model.NOT_RECORDED


def test_judge_client_sends_bearer_and_session_but_never_x_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Secret: s")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx2.Response(
            200,
            json={
                "id": "m", "type": "message", "role": "assistant", "model": "qwen3.8-flash",
                "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )  # fmt: skip

    client = opencode.judge_client("go-key", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    client.messages.create(model="qwen3.8-flash", max_tokens=10, messages=[{"role": "user", "content": "x"}])
    request = seen[0]
    assert str(request.url) == "https://opencode.ai/inference/go/anthropic/v1/messages"
    assert request.headers["authorization"] == "Bearer go-key"
    assert request.headers["x-opencode-session"] == opencode.SESSION
    assert request.headers["user-agent"] == "loan-review-agent/0.1"
    assert "x-api-key" not in request.headers
    assert "sk-ant-real" not in str(request.headers)
    assert "x-secret" not in request.headers
    assert os.environ["ANTHROPIC_CUSTOM_HEADERS"] == "X-Secret: s"  # restored for the rest of the process


def _verdict_reply(tokens=(1_000_000, 1_000_000)):
    reply = say(json.dumps({"reason": "r", "faithful": True, "covers_failed_checks": True}))
    reply.usage.cost = 0
    reply.usage.input_tokens, reply.usage.output_tokens = tokens
    return reply


def test_judge_memo_passes_model_and_estimates_cost():
    client = FakeAnthropic(_verdict_reply())
    verdict = judge_memo(client, {}, ["s"], model="qwen3.8-flash")
    assert client.calls[0]["model"] == "qwen3.8-flash"
    assert verdict.usage["cost_usd"] == pytest.approx(0.62)


def test_live_judge_picks_provider(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:1")
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert live_judge() is None
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "t")
    client, name = live_judge()
    assert name == judge_module.JUDGE_MODEL and isinstance(client, anthropic.Anthropic)
    monkeypatch.setenv("OPENCODE_API_KEY", "k")
    client, name = live_judge()
    assert name == "qwen3.8-flash" and "opencode.ai/inference/go/anthropic" in str(client.base_url)
