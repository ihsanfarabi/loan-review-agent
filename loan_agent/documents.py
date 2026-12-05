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


_EMPTY = DocText("", False, hashlib.sha256(b"").hexdigest())


def _extract(path: Path) -> DocText:
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        return _EMPTY
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    # Malformed font maps can yield lone surrogates; make the text safe to encode and store.
    text = text.encode("utf-8", "replace").decode("utf-8")
    normalized = " ".join(text.split())
    return DocText(text, len(normalized) >= MIN_TEXT_CHARS, hashlib.sha256(normalized.encode()).hexdigest())


def read_pdf(path: Path) -> DocText:
    try:
        return _extract(path)
    except Exception:
        return _EMPTY
