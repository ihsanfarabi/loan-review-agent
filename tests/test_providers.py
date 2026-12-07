import json

import httpx
import pytest

from evals import judge as judge_module
from evals.judge import judge_memo, live_judge
from loan_agent import model
from loan_agent.model import InvalidOutput, ModelUnavailable, RecordedModel
from loan_agent.providers import ChatCompletions, ChatCompletionsModel, openrouter, openrouter_key
from tests.fakes import FakeChat, say
from tests.test_model import TEXT, good_payslip_json


def completion(content, cost=None, prompt=100, completion_tokens=20):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion_tokens}
    if cost is not None:
        usage["cost"] = cost
    return {"choices": [{"finish_reason": "stop", "message": {"content": content, "reasoning_content": "thinking"}}], "usage": usage}


def mock(*replies):
    """An httpx client on a mock transport; `replies` are JSON bodies or status codes, in order."""
    seen: list[httpx.Request] = []
    queue = list(replies)

    def handler(request):
        seen.append(request)
        reply = queue.pop(0)
        return httpx.Response(reply) if isinstance(reply, int) else httpx.Response(200, json=reply)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def router(*replies):
    """A ChatCompletionsModel for OpenRouter on a mock transport."""
    http, seen = mock(*replies)
    return ChatCompletionsModel(openrouter("or-key", http=http), model.EXTRACT_MODEL), seen


def test_openrouter_retries_once_on_bad_json_then_raises_with_summed_usage():
    chat, seen = router(completion("not json"), completion(None))
    with pytest.raises(InvalidOutput) as raised:
        chat.extract("payslip", TEXT)
    assert len(seen) == 2
    assert raised.value.usage["input_tokens"] == 200 and raised.value.usage["output_tokens"] == 40


def test_openrouter_transport_error_is_unavailable():
    def handler(request):
        raise httpx.ConnectError("down")

    endpoint = openrouter("k", http=httpx.Client(transport=httpx.MockTransport(handler)))
    chat = ChatCompletionsModel(endpoint, model.EXTRACT_MODEL)
    with pytest.raises(ModelUnavailable, match="unavailable"):
        chat.extract("payslip", TEXT)


def test_openrouter_non_object_json_is_unavailable():
    chat, _ = router([1, 2])
    with pytest.raises(ModelUnavailable, match="unavailable"):
        chat.extract("payslip", TEXT)


def test_openrouter_request():
    chat, seen = router(completion(good_payslip_json(7_500_000), cost=0.02))
    chat.extract("payslip", TEXT)
    request = seen[0]
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer or-key"
    body = json.loads(request.content)
    assert body["model"] == "deepseek/deepseek-v4.1-flash-1017"
    assert body["response_format"]["json_schema"] == {
        "name": "PayslipFields", "strict": True, "schema": model.PayslipFields.model_json_schema()
    }  # fmt: skip
    assert body["provider"] == {"require_parameters": True}


def test_openrouter_extracts_and_reports_usage():
    chat, _ = router(completion(good_payslip_json(7_500_000), cost=0.01))
    fields, usage = chat.extract("payslip", TEXT)
    assert fields.net_pay.value == 7_500_000
    assert usage == {"cost_usd": 0.01, "input_tokens": 100, "output_tokens": 20}


def test_openrouter_retries_once_then_raises():
    chat, seen = router(completion(good_payslip_json(-1)), completion(good_payslip_json(0)))
    with pytest.raises(InvalidOutput):
        chat.extract("payslip", TEXT)
    assert len(seen) == 2


def test_openrouter_retry_can_succeed_and_sums_usage():
    chat, _ = router(completion("not json"), completion(good_payslip_json(7_500_000)))
    fields, usage = chat.extract("payslip", TEXT)
    assert fields.net_pay.value == 7_500_000 and usage["input_tokens"] == 200


def test_openrouter_memo():
    chat, _ = router(completion(json.dumps({"sentences": ["Approve."]}), cost=0.01))
    memo, usage = chat.write_memo({"amount": 1})
    assert memo.sentences == ["Approve."] and usage["cost_usd"] == 0.01


def test_openrouter_null_cost_falls_back_to_list_price():
    reply = completion(good_payslip_json(7_500_000))
    reply["usage"]["cost"] = None
    chat, _ = router(reply)
    _, usage = chat.extract("payslip", TEXT)
    assert usage["cost_usd"] == 0.0  # no list price for this model


@pytest.mark.parametrize(
    ("status", "message"), [(401, "credentials are missing or invalid"), (402, "needs credit"), (500, "unavailable")]
)
def test_openrouter_http_errors_map_to_model_unavailable(status, message):
    chat, seen = router(status)
    with pytest.raises(ModelUnavailable, match=message):
        chat.extract("payslip", TEXT)
    assert len(seen) == 1  # never retried


def test_http_error_message_is_added_to_unavailable():
    detail = {"error": {"message": "No endpoints found that can handle the requested parameters."}}
    http, _ = mock_status(404, detail)
    chat = ChatCompletionsModel(openrouter("k", http=http), model.EXTRACT_MODEL)
    with pytest.raises(ModelUnavailable) as raised:
        chat.extract("payslip", TEXT)
    assert "HTTP 404" in str(raised.value) and "No endpoints found" in str(raised.value)


def test_rejected_credentials_show_the_provider_reason():
    http, _ = mock_status(401, {"error": {"message": "User not found."}})
    with pytest.raises(ModelUnavailable) as raised:
        ChatCompletionsModel(openrouter("k", http=http), "m").write_memo({})
    assert "credentials are missing or invalid" in str(raised.value)
    assert "HTTP 401: User not found." in str(raised.value)


def test_http_error_message_is_cut_to_200_characters():
    http, _ = mock_status(400, {"error": {"message": "x" * 500}})
    with pytest.raises(ModelUnavailable) as raised:
        ChatCompletionsModel(openrouter("k", http=http), "m").write_memo({})
    assert "x" * 200 in str(raised.value) and "x" * 201 not in str(raised.value)


def mock_status(status, body):
    return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body))), None


def test_openrouter_key_reads_only_its_own_variable(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "other")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "other")
    assert openrouter_key() is None  # a key meant for another provider is never used
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    assert openrouter_key() is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "tok")
    assert openrouter_key() == "tok"


def test_default_model_choice(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert isinstance(model.default_model(), RecordedModel)
    monkeypatch.setenv("OPENROUTER_API_KEY", "t")
    chosen = model.default_model()
    assert isinstance(chosen, ChatCompletionsModel) and chosen.name == "deepseek/deepseek-v4.1-flash-1017"


def test_not_recorded_message_names_the_variable():
    assert "OPENROUTER_API_KEY" in model.NOT_RECORDED


def _object_schemas(schema):
    nodes = [schema, *schema.get("$defs", {}).values()]
    return [n for n in nodes if n.get("type") == "object"]


@pytest.mark.parametrize("cls", [model.PayslipFields, model.StatementFields, model.Memo])
def test_schemas_are_strict_ready(cls):
    objects = _object_schemas(cls.model_json_schema())
    assert objects
    for node in objects:
        assert node["additionalProperties"] is False
        assert sorted(node["required"]) == sorted(node["properties"])


def test_judge_memo_passes_model():
    client = FakeChat(say(json.dumps({"reason": "r", "faithful": True, "covers_failed_checks": True})))
    judge_memo(client, {}, ["s"], model="qwen3.8-flash")
    assert client.calls[0]["model"] == "qwen3.8-flash"


def test_live_judge_picks_provider(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert live_judge() is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "t")
    client, name = live_judge()
    assert name == judge_module.JUDGE_MODEL and isinstance(client, ChatCompletions)


def _router_judge(*replies):
    http, seen = mock(*replies)
    return openrouter("k", http=http), seen


def _verdict_completion(**over):
    return completion(json.dumps({"reason": "r", "faithful": True, "covers_failed_checks": False}), cost=0.003) | over


def test_judge_memo_over_openrouter():
    client, seen = _router_judge(_verdict_completion())
    verdict = judge_memo(client, {"a": 1}, ["s"])
    assert (verdict.faithful, verdict.covers_failed_checks, verdict.reason) == (True, False, "r")
    assert verdict.usage["cost_usd"] == pytest.approx(0.003)
    body = json.loads(seen[0].content)
    assert body["model"] == judge_module.JUDGE_MODEL
    assert body["response_format"]["json_schema"] == {"name": "Verdict", "strict": True, "schema": judge_module.SCHEMA}
    assert body["provider"] == {"require_parameters": True}


def test_judge_memo_over_openrouter_stopped_early():
    reply = _verdict_completion()
    reply["choices"][0]["finish_reason"] = "length"
    client, _ = _router_judge(reply)
    with pytest.raises(judge_module.JudgeError, match="stopped early"):
        judge_memo(client, {}, ["s"])
