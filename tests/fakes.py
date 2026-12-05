"""Stand-ins for the model: a scripted Anthropic client and a model that answers from the truth."""

import anthropic
import httpx2
from anthropic.types import Message, TextBlock, Usage

from loan_agent import synth
from loan_agent.model import (
    LineFields,
    Memo,
    PayslipFields,
    Quoted,
    StatementFields,
    value_forms,
)

USAGE = {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}


class FakeAnthropic:
    """Replays prepared responses (or raises prepared exceptions) from `messages.create`."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **request):
        self.calls.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def say(text):
    return Message.model_construct(
        id="msg", type="message", role="assistant", model="fake", stop_reason="end_turn",
        content=[TextBlock.model_construct(type="text", text=text)],
        usage=Usage.model_construct(input_tokens=100, output_tokens=20, cost=0.01),
    )  # fmt: skip


def status_error(kind, status):
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://example.com"))
    return kind("Error", response=response, body=None)


def _cut(text: str, *needles: str, last: bool = False) -> str:
    """The whole line of `text` that contains every needle, or an empty quote."""
    lines = [line for line in text.splitlines() if all(n in line for n in needles)]
    return (lines[-1] if last else lines[0]) if lines else ""


def _quoted(text: str, value, forms=None, last: bool = False) -> Quoted:
    forms = value_forms(value) if forms is None else forms
    found = next((_cut(text, f, last=last) for f in sorted(forms) if _cut(text, f, last=last)), "")
    return Quoted(value=value, quote=found)


class FakeModel:
    """Extracts what a perfect model would, with real quotes cut from the document text.

    `docs` maps "payslip:1", "payslip:2", ... and "statement:1" to the extracted text of that document.
    `wrong` maps a doc key to {field: value}; the value is replaced but the real quote is kept.
    For a statement line use the key "salary_credits[0]" with a dict of LineFields changes.
    """

    name = "fake"

    def __init__(self, by_text: dict[str, PayslipFields | StatementFields]):
        self.by_text = by_text
        self.calls = 0

    @classmethod
    def from_truth(cls, truth: synth.Truth, docs: dict[str, str], wrong: dict | None = None) -> "FakeModel":
        wrong = wrong or {}
        _, _, statement, _ = synth.truth_inputs(truth)
        by_text: dict[str, PayslipFields | StatementFields] = {}
        for key, text in docs.items():
            kind, n = key.split(":")
            if kind == "payslip":
                fields = cls._payslip(truth, int(n) - 1, text)
            else:
                fields = cls._statement(truth, statement, text)
            by_text[text] = cls._apply_wrong(fields, wrong.get(key, {}))
        return cls(by_text)

    @staticmethod
    def _payslip(truth: synth.Truth, i: int, text: str) -> PayslipFields:
        month = truth.months[i]
        return PayslipFields(
            employer=_quoted(text, truth.employer),
            period=_quoted(text, month.strftime("%Y-%m")),
            hire_date=_quoted(text, truth.hire_date.isoformat()),
            gross_pay=_quoted(text, truth.gross_pays[i]),
            net_pay=_quoted(text, truth.net_pays[i], last=True),
        )

    @staticmethod
    def _statement(truth: synth.Truth, statement, text: str) -> StatementFields:
        def line(item) -> LineFields:
            quote = _cut(text, synth.dmy(item.on), synth.rp(item.amount), item.description)
            return LineFields(date=item.on.isoformat(), amount=item.amount, description=item.description, quote=quote)

        start, end = statement.period_start, statement.period_end
        header = _cut(text, "Periode:")
        return StatementFields(
            bank=Quoted(value=text.splitlines()[0], quote=text.splitlines()[0]),
            account_holder=_quoted(text, truth.name),
            period_start=Quoted(value=start.isoformat(), quote=header),
            period_end=Quoted(value=end.isoformat(), quote=header),
            salary_credits=[line(c) for c in statement.salary_credits],
            installment_debits=[line(d) for d in statement.installment_debits],
        )

    @staticmethod
    def _apply_wrong(fields, wrong: dict):
        for name, value in wrong.items():
            if "[" in name:
                field, index = name[:-1].split("[")
                lines = list(getattr(fields, field))
                lines[int(index)] = lines[int(index)].model_copy(update=value)
                fields = fields.model_copy(update={field: lines})
            else:
                quoted = getattr(fields, name)
                fields = fields.model_copy(update={name: quoted.model_copy(update={"value": value})})
        return fields

    def extract(self, kind, text):
        self.calls += 1
        return self.by_text[text], dict(USAGE)

    def write_memo(self, facts):
        self.calls += 1
        sentences = [f"The requested amount is Rp{facts['amount']:,}.".replace(",", ".")]
        if facts.get("dsr_percent"):
            sentences.append(f"The debt service ratio is {facts['dsr_percent']}.")
        failed = facts.get("failed_checks") or []
        sentences.append(f"Failed checks: {', '.join(failed)}." if failed else "All checks passed.")
        return Memo(sentences=sentences), dict(USAGE)


__all__ = ["FakeAnthropic", "FakeModel", "say", "status_error", "anthropic"]
