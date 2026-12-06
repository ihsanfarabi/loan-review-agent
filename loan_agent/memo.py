"""The memo for the analyst is model text. Keep a sentence only if its numbers come from the facts."""

import re
from decimal import ROUND_HALF_UP, Decimal

from loan_agent import rules
from loan_agent.model import Memo

_MONTH_NAMES = {
    "january": 1, "jan": 1, "januari": 1, "february": 2, "feb": 2, "februari": 2, "march": 3, "mar": 3,
    "maret": 3, "april": 4, "apr": 4, "may": 5, "mei": 5, "june": 6, "jun": 6, "juni": 6, "july": 7,
    "jul": 7, "juli": 7, "august": 8, "aug": 8, "agustus": 8, "agu": 8, "agt": 8, "september": 9,
    "sept": 9, "sep": 9, "october": 10, "oct": 10, "oktober": 10, "okt": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12, "desember": 12, "des": 12,
}  # fmt: skip
_SCALE = {
    "juta": 10**6, "jt": 10**6, "million": 10**6, "ribu": 10**3, "rb": 10**3, "thousand": 10**3,
    "miliar": 10**9, "billion": 10**9,
}  # fmt: skip
_BY_LENGTH = lambda names: "|".join(sorted(names, key=len, reverse=True))  # noqa: E731

_DATE = re.compile(
    r"(?<![\d-])(?P<iso_y>\d{4})-(?P<iso_m>\d{2})(?:-(?P<iso_d>\d{2})"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?)?(?!\d|-\d)"
    r"|(?<![\d/])(?P<dmy_d>\d{1,2})/(?P<dmy_m>\d{1,2})/(?P<dmy_y>\d{4})(?![\d/])"
    rf"|(?<!\d)(?:(?P<w_d>\d{{1,2}})\s+)?\b(?P<w_name>{_BY_LENGTH(_MONTH_NAMES)})\b\.?\s+(?P<w_y>\d{{4}})(?!\d)",
    re.IGNORECASE,
)
_PERCENT = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:%|persen\b|percent\b)", re.IGNORECASE)
_MULTIPLE = re.compile(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*(?:x|×|kali)\b", re.IGNORECASE)
_MONEY = re.compile(
    r"(?P<rp>\b(?:Rp|IDR)\.?\s*)?(?<![\d.,])(?P<int>\d{1,3}(?:[.,]\d{3})+|\d+)(?P<frac>[.,]\d+)?"
    rf"(?:\s*(?P<unit>{_BY_LENGTH(_SCALE)})\b)?",
    re.IGNORECASE,
)

# A bare integer is only a count of these (with a known value); "12k" or "12 jutaan" never is.
COUNT_NOUNS = ("month", "months", "bulan", "payslip", "payslips", "slip", "year", "years", "tahun")
_COUNT_NOUN = re.compile(rf"(?:\s*|-)(?:{_BY_LENGTH(COUNT_NOUNS)})\b", re.IGNORECASE)  # "24 months", "24-month"

type Day = tuple[int, int, int | None]


def _policy_ints() -> set[int]:
    return {rules.AUTO_APPROVE_LIMIT, rules.MIN_TENURE_MONTHS, rules.MAX_INCOME_MULTIPLE, 3}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _known(facts: dict):
    """Values the memo may state, taken only from structured fields (never from free text)."""
    lines = facts.get("installment_lines") or []
    money = {facts.get(k) for k in (
        "amount", "new_installment", "existing_installments", "declared_installments", "verified_income",
    )} | {x.get("amount") for x in lines}  # fmt: skip
    money = {v for v in money if _is_int(v)} | {rules.AUTO_APPROVE_LIMIT}
    ints = money | _policy_ints() | ({facts["tenor"]} if _is_int(facts.get("tenor")) else set())
    percents = {Decimal(rules.MAX_DSR_BP) / 100, Decimal(rules.MAX_INCOME_GAP_BP) / 100}
    if isinstance(facts.get("dsr_percent"), str) and (m := re.fullmatch(r"(\d+(?:\.\d+)?)%", facts["dsr_percent"])):
        percents.add(Decimal(m[1]))
    days: set[Day] = set()
    months: set[Day] = set()
    for value in facts.get("months") or []:
        y, m = value.split("-")
        months.add((int(y), int(m), None))
    for x in lines:
        y, m, d = (int(v) for v in x["date"].split("-"))
        days.add((y, m, d))
        months.add((y, m, None))
    return money, ints, percents, {Decimal(rules.MAX_INCOME_MULTIPLE)}, days, months


def _date_key(m: re.Match) -> Day:
    if m["iso_y"]:
        return int(m["iso_y"]), int(m["iso_m"]), int(m["iso_d"]) if m["iso_d"] else None
    if m["dmy_y"]:
        return int(m["dmy_y"]), int(m["dmy_m"]), int(m["dmy_d"])
    return int(m["w_y"]), _MONTH_NAMES[m["w_name"].lower()], int(m["w_d"]) if m["w_d"] else None


def _money_ok(m: re.Match, money: set[int], ints: set[int]) -> bool:
    if m.start() and m.string[m.start() - 1] in "-\u2212":
        return False  # A negative amount is never one we state.
    if m["unit"] and (not m["int"].isdigit() or (m["frac"] and len(m["frac"]) > 3)):
        return False  # With a scale word the number is digits plus one decimal separator, never grouped.
    whole = Decimal(re.sub(r"[.,]", "", m["int"]))
    frac = Decimal("0." + m["frac"][1:]) if m["frac"] else Decimal(0)
    unit = m["unit"]
    if unit:
        value = (whole + frac) * _SCALE[unit.lower()]
    elif frac:
        return False  # A decimal with no unit: not an amount we can check.
    else:
        value = whole
    if unit or m["rp"]:
        return value == value.to_integral_value() and int(value) in money
    return bool(_COUNT_NOUN.match(m.string, m.end())) and int(value) in ints


def supported(sentence: str, facts: dict) -> bool:
    """True only if every digit is part of a recognised token whose value is backed by the facts."""
    money, ints, percents, multiples, days, months = _known(facts)
    text = sentence
    for name in sorted(facts.get("extraction_failed") or [], key=len, reverse=True):
        text = text.replace(name, " ")

    def consume(pattern: re.Pattern, ok) -> bool:
        nonlocal text
        good = all(ok(m) for m in pattern.finditer(text))
        text = pattern.sub(" ", text)
        return good

    def date_ok(m: re.Match) -> bool:
        y, mo, d = _date_key(m)
        return (y, mo, d) in days if d is not None else (y, mo, None) in months

    def percent_ok(m: re.Match) -> bool:
        return Decimal(m[1].replace(",", ".")) in percents

    return (
        consume(_DATE, date_ok)
        and consume(_PERCENT, percent_ok)
        and consume(_MULTIPLE, lambda m: Decimal(m[1]) in multiples)
        and not re.search(r"\d[/:-]\d", text)  # a date or time in a form we do not parse
        and consume(_MONEY, lambda m: _money_ok(m, money, ints))
        and not re.search(r"\d", text)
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
