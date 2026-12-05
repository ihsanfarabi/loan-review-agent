"""Read text from uploaded PDFs. Never raises."""

import hashlib
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from loan_agent.rules import MIN_TEXT_CHARS


@dataclass(frozen=True)
class DocText:
    text: str
    readable: bool
    sha256: str


def _doc(text: str, readable: bool) -> DocText:
    normalized = " ".join(text.split())
    return DocText(text, readable, hashlib.sha256(normalized.encode()).hexdigest())


def read_pdf(path: Path) -> DocText:
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            return _doc("", False)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        return _doc("", False)
    return _doc(text, len(" ".join(text.split())) >= MIN_TEXT_CHARS)
