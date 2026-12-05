"""The memo for the analyst is model text. Keep a sentence only if its numbers come from the facts."""

import re
from decimal import ROUND_HALF_UP, Decimal

from loan_agent import rules
from loan_agent.model import Memo

_MONTH_NAMES = {
    **{n: i for i, n in enumerate(
        "january february march april may june july august september october november december".split(), 1)},
    **{n: i for i, n in enumerate(
        "januari februari maret april mei juni juli agustus september oktober november desember".split(), 1)},
}

_DATE = re.compile(
    r"(?<![\d-])(?:(?P<iso_y>\d{4})-(?P<iso_m>\d{2})(?:-(?P<iso_d>\d{2}))?(?![\d-])"
    r"|(?P<dmy_d>\d{1,2})/(?P<dmy_m>\d{1,2})/(?P<dmy_y>\d{4})"
    rf"|(?:(?P<w_d>\d{{1,2}})\s+)?\b(?P<w_name>{'|'.join(_MONTH_NAMES)})\s+(?P<w_y>\d{{4}}))\b",
    re.IGNORECASE,
)
_PERCENT = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)?\s*%")
_MULTIPLE = re.compile(r"(?<![\w.,])\d+(?:\.\d+)?\s*(?:x|×|kali)\b", re.IGNORECASE)
# Money: an Rp amount, a number grouped in thousands (. or , both), or five or more bare digits.
_MONEY = re.compile(r"(?P<rp>\bRp\.?\s*)?(?<![\d.,])(?P<n>\d{1,3}(?:[.,]\d{3})+|\d+)(?![\d]|[.,]\d)", re.IGNORECASE)

type Dates = tuple[int, int, int | None]


def _dates(text: str) -> tuple[set[Dates], str]:
    """The dates in `text` as (year, month, day or None), and the text with them blanked out."""
    found: set[Dates] = set()
    for m in _DATE.finditer(text):
        if m["iso_y"]:
            found.add((int(m["iso_y"]), int(m["iso_m"]), int(m["iso_d"]) if m["iso_d"] else None))
        elif m["dmy_y"]:
            found.add((int(m["dmy_y"]), int(m["dmy_m"]), int(m["dmy_d"])))
        else:
            found.add((int(m["w_y"]), _MONTH_NAMES[m["w_name"].lower()], int(m["w_d"]) if m["w_d"] else None))
    return found, _DATE.sub(" ", text)


def _numbers(text: str) -> tuple[set[int], set[Decimal], set[Decimal], set[Dates]]:
    """(money, percentages, multiples, dates) written in `text`."""
    dates, rest = _dates(text)
    percents = {Decimal(p.replace(",", ".").rstrip("% \t")) for p in _PERCENT.findall(rest)}
    rest = _PERCENT.sub(" ", rest)
    multiples = {Decimal(re.match(r"[\d.]+", m)[0]) for m in _MULTIPLE.findall(rest)}
    rest = _MULTIPLE.sub(" ", rest)
    money = set()
    for m in _MONEY.finditer(rest):
        digits = re.sub(r"[.,]", "", m["n"])
        if m["rp"] or re.search(r"[.,]", m["n"]) or len(digits) >= 5:
            money.add(int(digits))
    return money, percents, multiples, dates


def _known(facts: object) -> tuple[set[int], set[Decimal], set[Decimal], set[Dates]]:
    money: set[int] = set()
    percents: set[Decimal] = set()
    multiples: set[Decimal] = set()
    dates: set[Dates] = set()
    if isinstance(facts, bool) or facts is None:
        pass
    elif isinstance(facts, int):
        money.add(facts)
    elif isinstance(facts, str):
        money, percents, multiples, dates = _numbers(facts)
    else:
        children = facts.values() if isinstance(facts, dict) else facts
        for child in children:
            for known, more in zip((money, percents, multiples, dates), _known(child)):
                known |= more
    return money, percents, multiples, dates


_POLICY = (
    {rules.AUTO_APPROVE_LIMIT},
    {Decimal(rules.MAX_DSR_BP) / 100, Decimal(rules.MAX_INCOME_GAP_BP) / 100},
    {Decimal(rules.MAX_INCOME_MULTIPLE)},
)


def supported(sentence: str, facts: dict) -> bool:
    """True if every money amount, percentage, multiple and date in the sentence is backed by the facts."""
    money, percents, multiples, dates = _numbers(sentence)
    k_money, k_percents, k_multiples, k_dates = _known(facts)
    k_money |= _POLICY[0]
    k_percents |= _POLICY[1]
    k_multiples |= _POLICY[2]
    known_months = {(y, m) for y, m, _ in k_dates}
    known_days = {d for d in k_dates if d[2] is not None}
    return (
        money <= k_money
        and percents <= k_percents
        and multiples <= k_multiples
        and all((y, m) in known_months if d is None else (y, m, d) in known_days for y, m, d in dates)
    )


def filter_memo(memo: Memo, facts: dict) -> tuple[list[str], list[str]]:
    """Split the memo's sentences into (kept, dropped), keeping their order."""
    kept: list[str] = []
    dropped: list[str] = []
    for sentence in memo.sentences:
        (kept if supported(sentence, facts) else dropped).append(sentence)
    return kept, dropped


def _percent(result: rules.CheckResult) -> str | None:
    if result.verified_income is None:
        return None
    ratio = Decimal(result.existing_installments + result.new_installment) * 100 / result.verified_income
    return f"{ratio.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}%"


def memo_facts(
    app: rules.Application,
    result: rules.CheckResult,
    payslips: list[rules.Payslip],
    statement: rules.Statement | None,
) -> dict:
    """Everything the memo may state, as JSON-serializable values."""
    debits = statement.installment_debits if statement else ()
    return {
        "amount": app.amount,
        "tenor": app.tenor,
        "new_installment": result.new_installment,
        "existing_installments": result.existing_installments,
        "declared_installments": app.declared_installments,
        "verified_income": result.verified_income,
        "dsr_percent": _percent(result),
        "failed_checks": [c.rule for c in result.checks if not c.passed],
        "extraction_failed": list(result.extraction_failed),
        "employers": list(dict.fromkeys(p.employer for p in payslips if p.employer)),
        "months": sorted({p.period.strftime("%Y-%m") for p in payslips if p.period}),
        "installment_lines": [
            {"date": x.on.isoformat(), "amount": x.amount, "description": x.description} for x in debits
        ],
    }
