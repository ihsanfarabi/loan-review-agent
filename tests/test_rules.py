from datetime import date

import pytest

from loan_agent.rules import (
    Application,
    Line,
    Payslip,
    Statement,
    check_rows,
    installment,
    normalize_employer,
    run_checks,
)

APPLIED = date(2026, 11, 20)
EMPLOYER = "PT Sinar Jaya Abadi"
HIRE = date(2020, 1, 15)


def app(amount=8_000_000, tenor=12, declared=0, employer=EMPLOYER, applied_on=APPLIED):
    return Application(amount, tenor, employer, declared, applied_on)


def slips(months=((2026, 8), (2026, 9), (2026, 10)), net=7_500_000, hire=HIRE, employer=EMPLOYER):
    return [Payslip(date(y, m, 1), employer, hire, net) for y, m in months]


def stmt(credit=7_500_000, months=((2026, 8), (2026, 9), (2026, 10)), debits=(), employer=EMPLOYER,
         start=date(2026, 8, 1), end=date(2026, 10, 31)):
    credits = tuple(Line(date(y, m, 25), credit, f"GAJI {employer}") for y, m in months)
    return Statement(start, end, credits, tuple(debits))


def run(a=None, p=None, s=None, unreadable=(), failed=()):
    return run_checks(
        a or app(),
        slips() if p is None else p,
        stmt() if s is None else s,
        list(unreadable),
        list(failed),
    )


def check(result, rule):
    return next(c for c in result.checks if c.rule == rule)


def test_installment_examples():
    assert installment(8_000_000, 12) == 733_440
    assert installment(30_000_000, 24) == 1_497_724


def test_example_a_auto_approves():
    r = run()
    assert r.route == "auto_approve"
    assert r.dsr_bp == 978
    assert all(c.passed for c in r.checks)
    assert [c.rule for c in r.checks] == [
        "documents_complete", "documents_recent", "employer_match",
        "income_match", "tenure", "dsr", "income_multiple",
    ]


def test_example_b_hidden_installment():
    debit = Line(date(2026, 10, 5), 2_100_000, "ANGSURAN KREDIT MOTOR")
    r = run(app(30_000_000, 24), slips(net=9_000_000), stmt(9_000_000, debits=[debit]))
    assert r.existing_installments == 2_100_000
    assert r.dsr_bp == 3998
    assert not check(r, "dsr").passed
    assert r.route == "analyst"


def test_dsr_boundary():
    new = installment(8_000_000, 12)
    ok = run(app(declared=3_500_000 - new), slips(net=10_000_000), stmt(10_000_000))
    assert ok.dsr_bp == 3500 and check(ok, "dsr").passed
    bad = run(app(declared=3_500_000 - new + 1), slips(net=10_000_000), stmt(10_000_000))
    assert bad.dsr_bp == 3501 and not check(bad, "dsr").passed
    assert bad.route == "analyst"


def test_income_gap_boundary():
    ok = run(p=slips(net=10_000_000), s=stmt(9_500_000))
    assert check(ok, "income_match").passed
    assert ok.verified_income == 9_500_000
    bad = run(p=slips(net=10_000_000), s=stmt(9_499_999))
    assert not check(bad, "income_match").passed
    assert bad.verified_income == 9_499_999
    assert bad.route == "analyst"
    # credits above slips: verified income is the smaller (slip) average
    high = run(p=slips(net=10_000_000), s=stmt(10_400_000))
    assert high.verified_income == 10_000_000


def test_auto_approve_limit_inclusive():
    assert run(app(10_000_000)).route == "auto_approve"
    assert run(app(10_000_001)).route == "analyst"


def test_missing_and_gaps_wait_for_documents():
    r = run(p=slips()[:2])
    assert r.route == "await_documents" and r.missing
    assert not check(r, "documents_complete").passed

    gapped = slips(months=((2026, 7), (2026, 9), (2026, 10)))
    r = run(p=gapped, s=stmt(start=date(2026, 7, 1)))
    assert r.route == "await_documents" and r.missing

    stale = slips(months=((2026, 6), (2026, 7), (2026, 8)))
    r = run(p=stale, s=stmt(months=((2026, 6), (2026, 7), (2026, 8)),
                            start=date(2026, 6, 1), end=date(2026, 8, 31)))
    assert not check(r, "documents_recent").passed
    assert r.route == "await_documents" and r.missing

    # September is still fine (two calendar months before November)
    ok = run(p=slips(months=((2026, 7), (2026, 8), (2026, 9))),
             s=stmt(months=((2026, 7), (2026, 8), (2026, 9)),
                    start=date(2026, 7, 1), end=date(2026, 9, 30)))
    assert check(ok, "documents_recent").passed

    r = run(s=Statement(date(2026, 9, 1), date(2026, 10, 31), (), ()))
    assert r.route == "await_documents" and r.missing  # statement misses August

    r = run_checks(app(), slips(), None, [], [])
    assert r.route == "await_documents" and r.missing


def test_unreadable_waits_for_documents():
    r = run(p=slips()[:2], unreadable=["payslip_3.pdf"])
    assert r.route == "await_documents"
    assert any("payslip_3.pdf" in m for m in r.missing)


def test_failed_period_goes_to_analyst():
    p = slips()
    p[1] = Payslip(None, EMPLOYER, HIRE, 7_500_000)
    r = run(p=p, failed=["payslip:2:period"])
    assert r.route == "analyst"
    assert r.extraction_failed == ("payslip:2:period",)
    assert r.missing == ()
    # derived name is 1-based by list position when the caller gives none
    assert run(p=p).extraction_failed == ("payslip:2:period",)
    stmt_failed = Statement(None, None, stmt().salary_credits, ())
    assert run(s=stmt_failed, failed=["statement:1:period_start"]).extraction_failed == (
        "statement:1:period_start",
    )


def test_failed_period_with_independent_missing_statement():
    p = slips()
    p[1] = Payslip(None, EMPLOYER, HIRE, 7_500_000)
    r = run_checks(app(), p, None, [], ["payslip:2:period"])
    assert r.route == "await_documents"
    assert r.extraction_failed == ("payslip:2:period",)


def test_no_salary_credits_goes_to_analyst():
    r = run(s=Statement(date(2026, 8, 1), date(2026, 10, 31), (), ()))
    assert not check(r, "income_match").passed
    assert r.verified_income is None
    assert r.dsr_bp is None
    assert r.route == "analyst"
    assert {c.rule for c in r.checks} == {
        "documents_complete", "documents_recent", "employer_match",
        "income_match", "tenure", "dsr", "income_multiple",
    }


def test_tenure_uses_applied_on():
    ok = run(p=slips(hire=date(2025, 11, 20)))
    assert check(ok, "tenure").passed
    bad = run(p=slips(hire=date(2025, 11, 21)))
    assert not check(bad, "tenure").passed
    assert bad.route == "analyst"


def test_debit_without_installment_word_ignored():
    debits = [
        Line(date(2026, 10, 5), 2_100_000, "TRANSFER KE BUDI"),
        Line(date(2026, 9, 5), 1_000_000, "CICILAN MOTOR"),  # not the last month
    ]
    r = run(s=stmt(debits=debits))
    assert r.existing_installments == 0
    cicilan = [Line(date(2026, 10, 5), 500_000, "cicilan hp")]
    assert run(s=stmt(debits=cicilan)).existing_installments == 500_000


def test_declared_installments_used_when_larger():
    debits = [Line(date(2026, 10, 5), 500_000, "CICILAN HP")]
    assert run(app(declared=900_000), s=stmt(debits=debits)).existing_installments == 900_000


@pytest.mark.parametrize("variant", ["PT Sinar Jaya Abadi", "SINAR JAYA ABADI, PT", "Sinar Jaya Abadi Tbk"])
def test_employer_normalization(variant):
    assert normalize_employer(variant) == "SINAR JAYA ABADI"
    r = run(app(employer=variant))
    assert check(r, "employer_match").passed


def test_employer_mismatch_goes_to_analyst():
    r = run(p=slips(employer="PT Lain Sekali"))
    assert not check(r, "employer_match").passed
    assert r.route == "analyst"
    r = run(s=stmt(employer="PT Lain Sekali"))
    assert not check(r, "employer_match").passed


def test_check_rows():
    rows = check_rows(run())
    assert [r["rule"] for r in rows][0] == "documents_complete"
    assert set(rows[0]) == {"rule", "passed", "value"}


def test_employer_partial_token_does_not_match():
    # declared "JAYA" is not the payslip employer
    r = run(app(employer="JAYA"))
    assert not check(r, "employer_match").passed
    # "SINAR JAYA" must not match inside "SINAR JAYAKARTA"
    r = run(app(employer="SINAR JAYA"), slips(employer="SINAR JAYA"),
            stmt(employer="SINAR JAYAKARTA"))
    assert not check(r, "employer_match").passed
    assert r.route == "analyst"


def test_employer_token_sequence_matches_inside_description():
    credits = tuple(Line(date(2026, m, 25), 7_500_000, "GAJI PT SINAR JAYA ABADI OKT 2026")
                    for m in (8, 9, 10))
    r = run(s=Statement(date(2026, 8, 1), date(2026, 10, 31), credits, ()))
    assert check(r, "employer_match").passed
    assert r.route == "auto_approve"


def test_non_positive_amounts_go_to_analyst():
    neg = [Line(date(2026, 10, 5), -2_100_000, "ANGSURAN KREDIT MOTOR")]
    r = run(s=stmt(debits=neg))
    assert r.route == "analyst"
    assert r.existing_installments == 0
    assert r.extraction_failed == ("statement:1:installment_debits[0]",)

    p = slips()
    p[0] = Payslip(p[0].period, EMPLOYER, HIRE, 0)
    r = run(p=p)
    assert r.route == "analyst"
    assert "payslip:1:net_pay" in r.extraction_failed
    assert r.verified_income is None and r.dsr_bp is None

    zero = Statement(date(2026, 8, 1), date(2026, 10, 31),
                     (Line(date(2026, 10, 25), 0, f"GAJI {EMPLOYER}"),), ())
    r = run(s=zero)
    assert r.route == "analyst"
    assert "statement:1:salary_credits[0]" in r.extraction_failed


def test_unknown_statement_period_fails_dsr():
    debit = Line(date(2026, 10, 5), 2_100_000, "ANGSURAN KREDIT MOTOR")
    r = run(s=stmt(end=None, debits=(debit,)), failed=["statement:1:period_end"])
    assert check(r, "dsr").passed is False
    assert check(r, "dsr").value == "n/a: statement period unknown"
    assert r.dsr_bp is None
    assert check(r, "income_multiple").passed is True  # unchanged: it does not use the installments
    assert r.route == "analyst"
