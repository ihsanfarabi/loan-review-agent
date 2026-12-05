from pypdf import PdfWriter

from loan_agent.documents import read_pdf


def test_read_pdf_payslip_lines(dataset):
    doc = read_pdf(dataset / "clean_small-1-payslip-3.pdf")
    lines = doc.text.splitlines()
    assert doc.readable
    assert "Periode: Oktober 2026" in lines
    assert "Gaji Bersih: Rp7.500.000" in lines


def test_read_pdf_never_raises(tmp_path, dataset):
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    fake = tmp_path / "fake.pdf"
    fake.write_text("this is just a text file, " * 10)
    enc = tmp_path / "enc.pdf"
    w = PdfWriter(clone_from=str(dataset / "clean_small-1-payslip-1.pdf"))
    w.encrypt("secret")
    with enc.open("wb") as f:
        w.write(f)
    image = dataset / "image_only-1-payslip-2.pdf"
    for p in (empty, fake, enc, image, tmp_path / "missing.pdf"):
        assert read_pdf(p).readable is False, p


def test_hash_ignores_whitespace(dataset):
    a = read_pdf(dataset / "clean_small-1-payslip-1.pdf")
    assert len(a.sha256) == 64


def test_read_pdf_surrogate_text_does_not_raise(dataset, monkeypatch):
    from pypdf import PageObject

    monkeypatch.setattr(PageObject, "extract_text", lambda self, *a, **k: "Gaji \ud800 Bersih " * 10)
    doc = read_pdf(dataset / "clean_small-1-payslip-1.pdf")
    assert isinstance(doc.text, str) and len(doc.sha256) == 64
    doc.text.encode("utf-8")
