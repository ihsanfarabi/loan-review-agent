import json

import pytest

from loan_agent import rules, synth
from loan_agent.memo import filter_memo, memo_facts, supported
from loan_agent.model import Memo


@pytest.fixture(scope="module")
def facts_b():
    case = next(c for c in synth.make_cases() if c.case_id == "hidden_installment-1")
    app, payslips, statement, unreadable = synth.truth_inputs(case)
    result = rules.run_checks(app, payslips, statement, unreadable, [])
    return memo_facts(app, result, payslips, statement)


def test_example_b_facts(facts_b):
    assert facts_b["dsr_percent"] == "39.97%"
    assert facts_b["existing_installments"] == 2_100_000
    assert facts_b["failed_checks"] == ["dsr"]
    assert [x["amount"] for x in facts_b["installment_lines"]] == [2_100_000] * 3


def test_example_b_sentences(facts_b):
    assert supported("Statement shows an undisclosed installment of Rp2,100,000.", facts_b)
    assert supported("DSR is 39.97%.", facts_b)
    assert not supported("DSR is 41%.", facts_b)
    assert not supported("Monthly income is Rp9.500.000.", facts_b)


def test_sentence_without_numbers_kept(facts_b):
    assert supported("The applicant should be reviewed by an analyst.", facts_b)


def test_date_not_in_facts_dropped(facts_b):
    assert not supported("The installment was paid on 2020-01-15.", facts_b)


def test_date_in_facts_kept(facts_b):
    day = facts_b["installment_lines"][0]["date"]
    assert supported(f"A debit was made on {day}.", facts_b)
    other = day[:-2] + ("01" if not day.endswith("01") else "02")
    assert not supported(f"A debit was made on {other}.", facts_b)


def test_policy_limit_kept(facts_b):
    assert supported("DSR of 39.97% exceeds the 35% limit.", facts_b)
    assert supported("The limit is 5% and Rp10.000.000 and 10x income.", facts_b)
    assert not supported("DSR exceeds the 40% limit.", facts_b)
    assert not supported("Income is below 3x the loan.", facts_b)


@pytest.mark.parametrize("text", ["Rp2,100,000", "Rp2.100.000", "Rp 2.100.000"])
def test_money_separators(facts_b, text):
    assert supported(f"Installment of {text} found.", facts_b)


def test_percent_compares_as_decimal(facts_b):
    assert supported("DSR is 39.970%.", facts_b)


def test_month_date_kept_when_payslip_month(facts_b):
    year, month = facts_b["months"][0].split("-")
    name = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
            "October", "November", "December"][int(month) - 1]
    assert supported(f"The payslip for {facts_b['months'][0]} is recent.", facts_b)
    assert supported(f"The payslip for {name} {year} is recent.", facts_b)
    assert not supported("The payslip for March 2019 is recent.", facts_b)
    assert not supported(f"A payment on {year}-{month}-31 was seen.", facts_b)


def test_indonesian_and_slash_dates(facts_b):
    day = facts_b["installment_lines"][0]["date"]
    y, m, d = day.split("-")
    assert supported(f"Debit on {d}/{m}/{y}.", facts_b)
    assert not supported("Debit on 31/12/2019.", facts_b)
    assert not supported("Debit pada Desember 2019.", facts_b)


def test_facts_are_json_serializable(facts_b):
    assert json.loads(json.dumps(facts_b)) == facts_b


def test_missing_statement():
    app = rules.Application(8_000_000, 12, "PT A", 0, synth.APPLIED_ON)
    result = rules.run_checks(app, [], None, [], [])
    facts = memo_facts(app, result, [], None)
    assert facts["installment_lines"] == [] and facts["months"] == [] and facts["employers"] == []
    json.dumps(facts)


def test_filter_memo_keeps_order(facts_b):
    memo = Memo(sentences=["DSR is 39.97%.", "DSR is 41%.", "No numbers here.", "Income is Rp9.500.000."])
    kept, dropped = filter_memo(memo, facts_b)
    assert kept == ["DSR is 39.97%.", "No numbers here."]
    assert dropped == ["DSR is 41%.", "Income is Rp9.500.000."]


def test_fake_model_memo_is_fully_supported(facts_b):
    from tests.fakes import FakeModel

    memo, _ = FakeModel({}).write_memo(facts_b)
    assert filter_memo(memo, facts_b) == (memo.sentences, [])
    assert "39.97%" in memo.sentences[1] and "dsr" in memo.sentences[2]


@pytest.mark.parametrize(
    "text",
    [
        "Income is Rp 7.123.456,50 monthly.",
        "Income is Rp7,5 juta monthly.",
        "Income is 7,5 jt monthly.",
        "Income is 7 million monthly.",
        "Debit on 5 Oct 2020.",
        "Debit on 05/10/20.",
        "Debit on 2020-10-05T00:00.",
        "DSR is 41 persen.",
        "DSR is 41 percent.",
        "The applicant has 17 days left.",
        "Rp24 was seen.",
        "Income is Rp2.100 juta.",
        "Income is 2,100,000 million.",
        "Income is -Rp2.100.000.",
        "Income is Rp-2.100.000.",
        "Income is \u221224 months.",
        "Income is 12 jutaan.",
        "Income is 12k.",
        "Income is 12 K monthly",
        "Income 12 M",
        "Income 12 bn",
        "Income 12 m",
        "Debt 3 triliun",
        "Loan 24 mil",
        "Income is Rp 2,1 mio.",
        "Installment of 2.100.000 found.",
        "Debit on 2026-10-3.",
    ],
)
def test_invented_forms_dropped(facts_b, text):
    assert not supported(text, facts_b)


def test_description_cannot_vouch_for_numbers(facts_b):
    facts = {**facts_b, "installment_lines": [{**facts_b["installment_lines"][0], "description": "ANGSURAN Rp50.000.000"}]}
    assert not supported("Installment of Rp50.000.000 found.", facts)
    facts = {**facts_b, "employers": ["PT 77 Abadi"], "failed_checks": ["x 88%"]}
    assert not supported("Employer 77 and 88%.", facts)


def test_decimal_tail_and_scale_kept_when_known(facts_b):
    facts = {**facts_b, "verified_income": 9_500_000}
    assert supported("Income is Rp9.500.000,00.", facts)
    assert supported("Income is Rp9,5 juta.", facts)
    assert supported("Installment of Rp2,1 juta.", facts_b)
    assert not supported("Income is Rp9.500.000,50.", facts)


def test_bare_integers(facts_b):
    assert supported(f"The tenor is {facts_b['tenor']} months.", facts_b)
    assert supported("At least 12 months of tenure.", facts_b)
    assert not supported("The tenor is 99 months.", facts_b)


def test_hyphenated_count_kept(facts_b):
    assert supported(f"A {facts_b['tenor']}-month tenor.", facts_b)
    assert supported("At least 12-month tenure.", facts_b)
    assert not supported("A 99-month tenor.", facts_b)


def test_abbreviated_payslip_month_kept(facts_b):
    year, month = facts_b["months"][0].split("-")
    abbr = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"][int(month) - 1]
    assert supported(f"Payslip of {abbr} {year}.", facts_b)
    assert supported(f"Payslip of {abbr} {int(year) - 1}.", facts_b) is False


def test_extraction_failed_name_is_not_a_stray_digit(facts_b):
    facts = {**facts_b, "extraction_failed": ["payslip:1:period"]}
    assert supported("Field payslip:1:period could not be verified.", facts)
    assert not supported("Field payslip:2:period could not be verified.", facts)


def test_count_noun_positives(facts_b):
    assert supported(f"The tenor is {facts_b['tenor']} months.", facts_b)
    assert supported("At least 12 months of tenure.", facts_b)
    assert supported("There are 3 payslips.", facts_b)
    assert supported("Income is over 10x the installment.", facts_b)


def test_scale_with_plain_decimal_kept(facts_b):
    assert supported("Installment of 2.1 million.", facts_b)
    assert supported("Installment of Rp2,1 juta.", facts_b)
