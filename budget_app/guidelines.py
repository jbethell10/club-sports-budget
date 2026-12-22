"""The funder's own document (PDF or text), turned into text the Researcher can search and quote.

A policy pack holds the rules code can enforce. The document holds everything else, in the funder's words. It is stored in the club's
own database, never in the repository.
"""
import io
import re

import httpx

from .policy import Policy
from .retrieval import Chunk

MAX_BYTES, MAX_CHARS = 15_000_000, 600_000
TARGET = 700                     # characters per piece: a few sentences, so a rule keeps its conditions


def extract_text(filename: str, data: bytes) -> str:
    """Text from an uploaded .pdf, .txt or .md. Raises ValueError with a message meant for the officer."""
    if len(data) > MAX_BYTES:
        raise ValueError("that file is over 15 MB")
    if data[:5] == b"%PDF-":
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
        try:
            text = "\n\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)
        except (PyPdfError, ValueError, KeyError) as e:
            raise ValueError(f"couldn't read that PDF ({type(e).__name__}); try saving it again, or upload it as text")
        if len(text.split()) < 50:
            raise ValueError("that PDF has almost no text in it, so it is probably a scan; upload a text version")
    elif filename.lower().endswith((".txt", ".md")):
        text = data.decode("utf-8-sig", errors="replace")
    else:
        raise ValueError("upload a PDF, .txt or .md file")
    text = text.replace("\r\n", "\n").replace("\x00", "").strip()
    if not text:
        raise ValueError("that file is empty")
    if len(text) > MAX_CHARS:
        raise ValueError("that document is too long; upload only the part about funding rules")
    return text


def download(policy: Policy) -> tuple[str, str]:
    """The current public text from the address in the rules pack: (name, text). The address never comes from a request."""
    if not policy.guidelines_url:
        raise ValueError("these rules have no public document to download; upload the file instead")
    m = re.match(r"https://docs\.google\.com/document/d/([\w-]+)", policy.guidelines_url)
    url = f"https://docs.google.com/document/d/{m.group(1)}/export?format=txt" if m else policy.guidelines_url
    try:
        r = httpx.get(url, follow_redirects=True, timeout=30)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise ValueError(f"couldn't download the document ({type(e).__name__}); open it in your browser, save it as a PDF and upload it")
    if "text/html" in r.headers.get("content-type", ""):
        raise ValueError("the funder's page asked for a sign-in; open it in your browser, save it as a PDF and upload it")
    name = "guidelines.pdf" if r.content[:5] == b"%PDF-" else "guidelines.txt"
    return f"{policy.name}, downloaded copy", extract_text(name, r.content)


def split(text: str, source: str, accounts: dict[str, str]) -> list[Chunk]:
    """Pieces of a document that has no structure we can rely on. Paragraphs are joined up to TARGET characters and never cut in the
    middle of a sentence. The last heading naming an account becomes the title, which helps the search; but every piece stays
    findable from every account, because guessing wrong about where a section ends would hide a rule."""
    heading = re.compile(r"^\W*(?:\d{2}-\d{4}-\d{2}-)?(" + "|".join(accounts) + r")\b.{0,80}$") if accounts else None
    pieces, title, buf = [], "general", ""

    def flush():
        nonlocal buf
        if len(buf) > 20:
            pieces.append((title, buf))
        buf = ""

    for line in text.splitlines():
        line = " ".join(line.split())
        if not line:
            if len(buf) >= TARGET / 2:
                flush()
            continue
        m = heading.match(line) if heading else None
        if m:
            flush()
            title = f"{m.group(1)} {accounts[m.group(1)]}"
        for sentence in re.split(r"(?<=[.;:!?])\s+", line):
            if buf and len(buf) + len(sentence) > TARGET:
                flush()
            buf = f"{buf} {sentence}".strip()
    flush()
    return [Chunk(id=f"hb:{i}", kind="handbook", title=t, text=p, accounts=["*"], source=f"{source}, part {i}") for i, (t, p) in enumerate(pieces, 1)]
