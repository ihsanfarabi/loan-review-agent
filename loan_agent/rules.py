"""Pure credit rules for the loan review workflow. No I/O, no model."""

import calendar
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

ANNUAL_RATE = Decimal("0.18")
MAX_DSR_BP = 3500
MAX_INCOME_GAP_BP = 500
MIN_TENURE_MONTHS = 12
MAX_INCOME_MULTIPLE = 10
AUTO_APPROVE_LIMIT = 10_000_000
MIN_TEXT_CHARS = 50
MIN_AMOUNT = 5_000_000
MAX_AMOUNT = 50_000_000
MIN_TENOR = 6
MAX_TENOR = 36
INSTALLMENT_WORDS = ("ANGSURAN", "CICILAN", "KREDIT")

RULES = (
    "documents_complete",
    "documents_recent",
    "employer_match",
    "income_match",
    "tenure",
    "dsr",
    "income_multiple",
)


@dataclass(frozen=True)
class Application:
    amount: int
    tenor: int
    employer_declared: str
    declared_installments: int
    applied_on: date


@dataclass(frozen=True)
class Payslip:
    period: date | None
    employer: str | None
    hire_date: date | None
    net_pay: int | None


@dataclass(frozen=True)
class Line:
    on: date
    amount: int
    description: str


@dataclass(frozen=True)
class Statement:
    period_start: date | None
    period_end: date | None
    salary_credits: tuple[Line, ...]
    installment_debits: tuple[Line, ...]


@dataclass(frozen=True)
class Check:
    rule: str
    passed: bool
    value: str


@dataclass(frozen=True)
class CheckResult:
    checks: tuple[Check, ...]
    route: Literal["auto_approve", "analyst", "await_documents"]
    missing: tuple[str, ...]
    extraction_failed: tuple[str, ...]
    verified_income: int | None
    existing_installments: int
    new_installment: int
    dsr_bp: int | None


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def installment(amount: int, tenor: int, annual_rate: Decimal = ANNUAL_RATE) -> int:
    """Annuity installment, rounded up to the rupiah."""
    with localcontext() as ctx:
        ctx.prec = 60
        r = annual_rate / 12
        pmt = Decimal(amount) * r / (1 - (1 + r) ** -tenor)
        return int(pmt.to_integral_value(rounding="ROUND_CEILING"))


def _clean(text: str) -> str:
    text = re.sub(r"[^\w\s]", "", text.upper())
    return " ".join(text.split())


def normalize_employer(name: str) -> str:
    tokens = _clean(name).split()
    while tokens and tokens[0] in ("PT", "TBK"):
        tokens.pop(0)
    while tokens and tokens[-1] in ("PT", "TBK"):
        tokens.pop()
    return " ".join(tokens)


def _contains_tokens(tokens: list[str], want: list[str]) -> bool:
    n = len(want)
    return n > 0 and any(tokens[i : i + n] == want for i in range(len(tokens) - n + 1))


def _month_index(d: date) -> int:
    return d.year * 12 + d.month - 1


def _month_label(idx: int) -> str:
    return f"{idx // 12}-{idx % 12 + 1:02d}"


def _add_months(d: date, months: int) -> date:
    idx = _month_index(d) + months
    y, m = divmod(idx, 12)
    m += 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def run_checks(
    app: Application,
    payslips: list[Payslip],
    statement: Statement | None,
    unreadable: list[str],
    failed_fields: list[str],
) -> CheckResult:
    missing: list[str] = []
    failed: list[str] = list(dict.fromkeys(failed_fields))

    # Documents the applicant can fix, independent of any failed field.
    missing += [f"unreadable file, upload again: {n}" for n in unreadable]
    if statement is None:
        missing.append("bank statement")
    if len(payslips) < 3:
        missing.append(f"payslips for 3 consecutive months (got {len(payslips)})")

    for i, p in enumerate(payslips, 1):
        name = f"payslip:{i}:period"
        if p.period is None and name not in failed:
            failed.append(name)
    stmt_period_ok = statement is not None and statement.period_start and statement.period_end
    if (
        statement is not None
        and not stmt_period_ok
        and not any(f.startswith("statement:1:period") for f in failed)
    ):
        failed.append("statement:1:period")

    # Non-positive amounts are invalid extracted values: exclude and flag, never trust.
    nets: list[int | None] = []
    for i, p in enumerate(payslips, 1):
        if p.net_pay is not None and p.net_pay <= 0:
            failed.append(f"payslip:{i}:net_pay")
            nets.append(None)
        else:
            nets.append(p.net_pay)
    credits: tuple[Line, ...] = ()
    debits: tuple[Line, ...] = ()
    if statement is not None:
        for i, c in enumerate(statement.salary_credits):
            if c.amount <= 0:
                failed.append(f"statement:1:salary_credits[{i}]")
        for i, d in enumerate(statement.installment_debits):
            if d.amount <= 0:
                failed.append(f"statement:1:installment_debits[{i}]")
        credits = tuple(c for c in statement.salary_credits if c.amount > 0)
        debits = tuple(d for d in statement.installment_debits if d.amount > 0)
    failed = list(dict.fromkeys(failed))

    periods_ok = bool(payslips) and all(p.period is not None for p in payslips)
    idxs = sorted(_month_index(p.period) for p in payslips if p.period) if periods_ok else []

    # Period-dependent completeness, only when the periods themselves are trustworthy.
    complete_ok = False
    if periods_ok and len(payslips) >= 3:
        consecutive = len(idxs) == 3 and idxs[2] - idxs[0] == 2 and len(set(idxs)) == 3
        if len(payslips) == 3 and not consecutive:
            found = ", ".join(_month_label(i) for i in idxs)
            missing.append(f"payslips for 3 consecutive months (found: {found})")
        elif len(payslips) == 3 and statement is not None and stmt_period_ok:
            first = date(idxs[0] // 12, idxs[0] % 12 + 1, 1)
            ly, lm = divmod(idxs[2], 12)
            last = date(ly, lm + 1, calendar.monthrange(ly, lm + 1)[1])
            if statement.period_start > first or statement.period_end < last:
                missing.append(
                    f"bank statement covering {_month_label(idxs[0])} to {_month_label(idxs[2])}"
                )
            else:
                complete_ok = not missing
    if not (periods_ok and stmt_period_ok):
        complete_ok = False

    recent_ok = False
    recent_value = "n/a"
    if periods_ok:
        latest = idxs[-1]
        now = _month_index(app.applied_on)
        recent_ok = latest in (now - 1, now - 2)
        recent_value = f"latest {_month_label(latest)}"
        if not recent_ok:
            missing.append(f"payslip from {_month_label(now - 2)} or {_month_label(now - 1)}")

    checks: dict[str, Check] = {
        "documents_complete": Check(
            "documents_complete", complete_ok, "complete" if complete_ok else "incomplete or n/a"
        ),
        "documents_recent": Check("documents_recent", recent_ok, recent_value),
    }

    # Employer
    declared = normalize_employer(app.employer_declared)
    slip_emps = [normalize_employer(p.employer) for p in payslips if p.employer is not None]
    if declared and payslips and len(slip_emps) == len(payslips) and credits:
        want = declared.split()
        emp_ok = all(e == declared for e in slip_emps) and all(
            _contains_tokens(_clean(c.description).split(), want) for c in credits
        )
        checks["employer_match"] = Check("employer_match", emp_ok, declared)
    else:
        checks["employer_match"] = Check("employer_match", False, "n/a")

    # Income
    verified: int | None = None
    income_ok = False
    income_value = "n/a"
    if periods_ok and len(payslips) == 3 and all(n is not None for n in nets):
        months = set(idxs)
        credit_sum = sum(c.amount for c in credits if _month_index(c.on) in months)
        slip_sum = sum(nets)
        if credit_sum > 0 and slip_sum > 0:
            gap = _ceil_div(abs(slip_sum - credit_sum) * 10_000, slip_sum)
            income_ok = gap <= MAX_INCOME_GAP_BP
            income_value = f"gap {gap} bp"
            verified = min(slip_sum, credit_sum) // 3
    checks["income_match"] = Check("income_match", income_ok, income_value)

    # Tenure
    hires = [p.hire_date for p in payslips if p.hire_date is not None]
    if hires:
        hire = max(hires)
        checks["tenure"] = Check(
            "tenure", _add_months(hire, MIN_TENURE_MONTHS) <= app.applied_on, f"hired {hire.isoformat()}"
        )
    else:
        checks["tenure"] = Check("tenure", False, "n/a")

    # Installments, DSR, ceiling
    detected = 0
    if statement is not None and statement.period_end is not None:
        end = statement.period_end
        detected = sum(
            d.amount
            for d in debits
            if (d.on.year, d.on.month) == (end.year, end.month)
            and any(w in d.description.upper() for w in INSTALLMENT_WORDS)
        )
    existing = max(app.declared_installments, detected)
    new = installment(app.amount, app.tenor)
    dsr_bp = None
    if verified:
        if statement is not None and statement.period_end is None:
            # The installment month is unknown, so detected installments would look like 0.
            checks["dsr"] = Check("dsr", False, "n/a: statement period unknown")
        else:
            dsr_bp = _ceil_div((existing + new) * 10_000, verified)
            checks["dsr"] = Check("dsr", dsr_bp <= MAX_DSR_BP, f"{dsr_bp} bp")
        mult_ok = app.amount <= MAX_INCOME_MULTIPLE * verified
        checks["income_multiple"] = Check("income_multiple", mult_ok, f"{app.amount} vs {verified}")
    else:
        checks["dsr"] = Check("dsr", False, "n/a")
        checks["income_multiple"] = Check("income_multiple", False, "n/a")

    ordered = tuple(checks[r] for r in RULES)
    if missing:
        route = "await_documents"
    elif not failed and all(c.passed for c in ordered) and app.amount <= AUTO_APPROVE_LIMIT:
        route = "auto_approve"
    else:
        route = "analyst"
    return CheckResult(
        ordered, route, tuple(dict.fromkeys(missing)), tuple(failed), verified, existing, new, dsr_bp
    )


def check_rows(result: CheckResult) -> list[dict]:
    return [{"rule": c.rule, "passed": c.passed, "value": c.value} for c in result.checks]
