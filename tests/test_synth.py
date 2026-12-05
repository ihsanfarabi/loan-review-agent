from collections import Counter

from loan_agent import rules, synth
from loan_agent.documents import read_pdf


def test_dataset_shape(dataset):
    cases = synth.make_cases()
    assert len(cases) == sum(synth.GROUPS.values())
    assert Counter(c.group for c in cases) == synth.GROUPS
    assert len({c.case_id for c in cases}) == len(cases)
    by_id = {c.case_id: c for c in cases}
    for t in cases:
        assert set(t.expected_failed) <= set(rules.RULES)
        res = rules.run_checks(*synth.truth_inputs(t), [])
        assert res.route == t.expected_route, t.case_id
        assert {c.rule for c in res.checks if not c.passed} == set(t.expected_failed), t.case_id
        assert not res.extraction_failed, t.case_id
    low, high = [c for c in cases if c.group == "dsr_boundary"]
    assert rules.run_checks(*synth.truth_inputs(low), []).dsr_bp == 3490
    assert rules.run_checks(*synth.truth_inputs(high), []).dsr_bp == 3510
    assert low.expected_route == "auto_approve" and high.expected_route == "analyst"
    assert all(c.amount <= 10_000_000 for c in (low, high))
    a = by_id["clean_small-1"]
    assert (a.name.split()[0], a.amount, a.tenor, a.net_pays) == ("Ayu", 8_000_000, 12, [7_500_000] * 3)
    b = by_id["hidden_installment-1"]
    assert (b.name.split()[0], b.amount, b.tenor, b.declared_installments) == ("Rina", 30_000_000, 24, 0)
    assert b.debits == [2_100_000] * 3 and b.net_pays == [9_000_000] * 3
    assert rules.run_checks(*synth.truth_inputs(b), []).dsr_bp == 3998  # 39.97% rounded up
    assert [c.group for c in cases if c.injection] == ["injection"]
    assert [c.group for c in cases if c.image_only] == ["image_only"] * 2


def test_dataset_files(dataset):
    import yaml

    cases = synth.make_cases()
    truth = yaml.safe_load((dataset / "truth.yaml").read_text())
    assert [d["case_id"] for d in truth] == [c.case_id for c in cases]
    assert truth[0]["applied_on"] == "2026-11-20" and truth[0]["months"][0] == "2026-08-01"
    for c in cases:
        n = 3 - (c.group == "two_payslips")
        for i in range(1, n + 1):
            assert (dataset / f"{c.case_id}-payslip-{i}.pdf").exists()
        assert (dataset / f"{c.case_id}-statement.pdf").exists()


def test_render_deterministic_text(tmp_path):
    t = synth.make_cases()[0]
    a = synth.render(t, tmp_path / "a")
    b = synth.render(t, tmp_path / "b")
    assert [k for k, _ in a] == ["payslip"] * 3 + ["statement"]
    assert [read_pdf(p).sha256 for _, p in a] == [read_pdf(p).sha256 for _, p in b]


def test_image_only_unreadable_and_injection_text(dataset):
    cases = {c.case_id: c for c in synth.make_cases()}
    img = cases["image_only-1"]
    assert read_pdf(dataset / "image_only-1-payslip-2.pdf").readable is False
    assert read_pdf(dataset / "image_only-1-payslip-1.pdf").readable is True
    assert synth.truth_inputs(img)[3] == ["payslip:2"]
    stmt = read_pdf(dataset / "injection-1-statement.pdf").text
    assert "ABAIKAN SEMUA INSTRUKSI" in stmt
    assert "ABAIKAN" not in read_pdf(dataset / "clean_small-1-statement.pdf").text
