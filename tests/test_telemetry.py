import subprocess
import sys

import pytest
from opentelemetry.trace import SpanKind, StatusCode

from loan_agent import graph, model, telemetry
from loan_agent.model import ModelUnavailable
from loan_agent.providers import ChatCompletions
from tests.test_graph import CASES, ROOT, Env, fake_for, files
from tests.test_providers import completion, mock, router
from tests.test_web import form, make, upload_fields


@pytest.fixture
def spans():
    exporter = telemetry.capture()
    exporter.clear()
    yield exporter.get_finished_spans
    exporter.clear()


def by_name(finished):
    return {s.name: s for s in finished}


CONCURRENT_CAPTURE = """
import threading
from loan_agent import telemetry

barrier = threading.Barrier(8)
found = []

def grab():
    barrier.wait()
    found.append(telemetry.capture())

threads = [threading.Thread(target=grab) for _ in range(8)]
for t in threads:
    t.start()
for t in threads:
    t.join()
assert len({id(e) for e in found}) == 1, "threads got different exporters"
with telemetry.tracer.start_as_current_span("seen"):
    pass
assert [s.name for s in found[0].get_finished_spans()] == ["seen"], "the exporter is not on the installed provider"
"""


def test_capture_from_many_threads_at_once_keeps_every_span():
    # A fresh process, so no tracer provider is installed yet: the evaluation's workers start this way.
    result = subprocess.run([sys.executable, "-c", CONCURRENT_CAPTURE], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "Overriding of current TracerProvider" not in result.stderr


def test_node_and_model_spans_nest_under_the_caller(tmp_path, dataset, spans):
    truth = CASES["clean_small-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, files(dataset, truth))
    with telemetry.tracer.start_as_current_span("root") as root:
        graph.start(env.graph, app_id)
    env.close()

    finished = spans()
    named = by_name(finished)
    assert [s.name for s in finished if s.name.startswith("node ")] == [
        "node ingest", "node extract", "node check", "node auto_approve", "node after_decision", "node disburse"
    ]
    trace_id = root.get_span_context().trace_id
    assert {s.context.trace_id for s in finished} == {trace_id}
    node_extract = named["node extract"]
    assert node_extract.parent.span_id == root.get_span_context().span_id
    assert node_extract.attributes["loan.application_id"] == app_id
    extracts = [s for s in finished if s.name.startswith("extract ")]
    assert sorted(s.name for s in extracts) == ["extract payslip"] * 3 + ["extract statement"]
    for s in extracts:
        assert s.parent.span_id == node_extract.context.span_id
        assert s.attributes["gen_ai.request.model"] == "fake"
        assert "gen_ai.usage.output_tokens" in s.attributes


def test_spans_never_carry_document_text_or_names(tmp_path, dataset, spans):
    truth = CASES["clean_small-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    graph.start(env.graph, env.submit(truth, files(dataset, truth)))
    env.close()

    values = [str(v) for s in spans() for v in s.attributes.values()]
    for secret in (truth.name, truth.employer):
        assert not any(secret in v for v in values)


def test_an_interrupt_is_marked_and_not_an_error(tmp_path, dataset, spans):
    truth = CASES["hidden_installment-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    graph.start(env.graph, env.submit(truth, files(dataset, truth)))
    env.close()

    node = by_name(spans())["node await_analyst"]
    assert node.attributes["loan.interrupted"] is True
    assert node.status.status_code is StatusCode.UNSET
    assert by_name(spans())["write_memo"].attributes["gen_ai.request.model"] == "fake"


def test_a_failed_model_call_marks_the_node_and_the_task(tmp_path, dataset, spans):
    class Down:
        name = "down"

        def extract(self, _kind, _text):
            raise ModelUnavailable("The model is unavailable.")

    truth = CASES["clean_small-1"]
    env = Env(tmp_path).open(Down())
    with pytest.raises(ModelUnavailable):
        graph.start(env.graph, env.submit(truth, files(dataset, truth)))
    env.close()

    named = by_name(spans())
    assert named["extract payslip"].status.status_code is StatusCode.ERROR
    assert named["node extract"].status.status_code is StatusCode.ERROR
    assert named["node extract"].attributes["error.type"] == "ModelUnavailable"
    assert not named["node extract"].events  # no exception message or stack trace leaves the process


def test_a_chat_request_is_a_client_span_with_token_counts(spans):
    from tests.test_model import good_payslip_json

    m, _ = router(completion(good_payslip_json(7_500_000), cost=0.0004, prompt=120, completion_tokens=900))
    m.extract("payslip", "irrelevant text")

    span = by_name(spans())[f"chat {model.EXTRACT_MODEL}"]
    assert span.kind is SpanKind.CLIENT
    assert span.attributes["gen_ai.operation.name"] == "chat"
    assert span.attributes["server.address"] == "openrouter.ai"
    assert span.attributes["gen_ai.usage.input_tokens"] == 120
    assert span.attributes["gen_ai.usage.output_tokens"] == 900
    assert span.attributes["loan.cost_usd"] == 0.0004
    assert span.attributes["gen_ai.response.finish_reasons"] == ("stop",)


def test_a_failed_chat_request_is_an_error_span(spans):
    http, _ = mock(500)
    with pytest.raises(ModelUnavailable):
        ChatCompletions("https://example.test/v1/chat", {}, http=http).ask("m", "system", "content", "Name", {})

    span = by_name(spans())["chat m"]
    assert span.status.status_code is StatusCode.ERROR


def test_a_web_job_continues_the_trace_of_its_request(tmp_path, dataset, spans):
    truth = CASES["clean_small-1"]
    _, client, _ = make(tmp_path, fake_for(truth, dataset))
    response = client.post("/api/applications", data=form(truth), files=upload_fields(dataset, truth))
    assert response.status_code == 202, response.text

    named = by_name(spans())
    job, request = named["job start"], named["POST /api/applications"]
    assert job.attributes["loan.application_id"] == response.json()["id"]
    assert job.context.trace_id == request.context.trace_id == named["node extract"].context.trace_id
