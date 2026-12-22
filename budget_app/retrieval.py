"""Rule search: find the sentences in the funder's rules that matter for one budget line. This is the "R" in RAG.

What gets indexed (each piece of text is a `Chunk` with an id an agent can cite):
  rule:<id>      one rule from the policy pack
  hb:<section>   one section of the funder's handbook, if the pack has one (policies/handbooks/<pack>.md)
  past:<id>      one line from this club's own past applications, with what the funder decided

How a search works:
  1. Filter   drop everything that belongs to another club or to an account the line isn't in. Code does this,
              before any ranking, so a good text match can never leak another club's history.
  2. Rank     twice. *Meaning*: embed the query and compare it with every chunk (ChromaDB). *Words*: BM25, which
              rewards rare words that appear in both. Meaning finds "minibus" for "vehicle"; words find exact terms.
  3. Fuse     reciprocal rank fusion: a chunk scores 1/(60+rank) in each list, summed. It needs no tuning and
              ignores the fact that the two raw scores are on different scales.

The embedding model (all-MiniLM-L6-v2) runs on this machine. No club data is sent anywhere to build or search the index.
"""
import math
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

from chromadb.config import Settings
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from pydantic import BaseModel

from .policy import POLICY_DIR, Policy

HANDBOOK_DIR = POLICY_DIR / "handbooks"
RRF_K = 60
Embedder = Callable[[list[str]], list[list[float]]]


class Chunk(BaseModel):
    id: str
    kind: str                       # rule | handbook | past
    title: str
    text: str                       # what an agent sees and what a quote is checked against
    accounts: list[str]             # funder accounts it applies to; ["*"] = all
    club_id: Optional[int] = None   # set only for past application lines: private to that club
    source: str = ""

    def applies_to(self, account: str) -> bool:
        return "*" in self.accounts or account in self.accounts


# ---- turning sources into chunks --------------------------------------------------------------------

_SECTION = re.compile(r"^## +(\S+) +(.+)$", re.M)


def parse_handbook(text: str, source: str = "handbook") -> list[Chunk]:
    """One chunk per '## <number> <title>' section. An 'Accounts:' line says where it applies (default: everywhere).
    Sections are short, so splitting at headings keeps each rule whole; fixed-size windows would cut rules in half."""
    out, heads = [], list(_SECTION.finditer(text))
    for i, h in enumerate(heads):
        body = text[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip()
        accounts = ["*"]
        m = re.match(r"Accounts:\s*(.+)", body)
        if m:
            accounts = [a.strip() for a in m.group(1).split(",") if a.strip()]
            body = body[m.end():].strip()
        if body:
            out.append(Chunk(id=f"hb:{h.group(1)}", kind="handbook", title=h.group(2).strip(), text=" ".join(body.split()),
                             accounts=accounts, source=f"{source}, section {h.group(1)}"))
    ids = [c.id for c in out]
    if len(set(ids)) != len(ids):
        raise ValueError("handbook section numbers must be unique: they are what an agent cites")
    return out


def rule_chunks(policy: Policy) -> list[Chunk]:
    return [Chunk(id=f"rule:{r.id}", kind="rule", title=r.id.replace("_", " "), text=r.message, accounts=r.accounts, source=r.source)
            for r in policy.rules]


def past_chunks(conn, club_id: int) -> list[Chunk]:
    out = []
    for r in conn.execute("SELECT * FROM grant_lines WHERE account_id=? AND approved_cents IS NOT NULL ORDER BY id", (club_id,)):
        out.append(Chunk(id=f"past:{r['id']}", kind="past", title=r["event"] or "past line", accounts=[r["account_code"]], club_id=club_id,
                         text=f"{r['description']}: asked ${r['requested_cents'] / 100:,.2f}, approved ${r['approved_cents'] / 100:,.2f}.",
                         source=f"{r['cycle']} application"))
    return out


# ---- the two rankers --------------------------------------------------------------------------------

_STOP = set("a an and any are as at be by for from in is it its may must not of on one only or per such than that the their this to up "
            "when which who will with".split())


def _tokens(s: str) -> list[str]:
    """Lowercase words with a plural 's' removed, so 'referees' matches 'referee'."""
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
            for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in _STOP]


class BM25:
    """The standard keyword ranking formula, written out because it is short and worth understanding."""

    def __init__(self, docs: dict[str, str], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = {i: Counter(_tokens(t)) for i, t in docs.items()}
        self.length = {i: sum(c.values()) for i, c in self.tf.items()}
        self.avg = (sum(self.length.values()) / len(docs)) if docs else 1.0
        self.df = Counter(w for c in self.tf.values() for w in c)

    def rank(self, query: str, allowed: set[str]) -> list[str]:
        n, scores = len(self.tf), {}
        for i in allowed:
            s = 0.0
            for w in set(_tokens(query)):
                f = self.tf[i][w]
                if f:
                    idf = math.log(1 + (n - self.df[w] + 0.5) / (self.df[w] + 0.5))
                    s += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.length[i] / self.avg))
            if s > 0:
                scores[i] = s
        return sorted(scores, key=lambda i: (-scores[i], i))


def minilm() -> Embedder:
    """Chroma's built-in local model. Downloads about 80 MB the first time."""
    from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
    fn = DefaultEmbeddingFunction()
    return lambda texts: [[float(x) for x in v] for v in fn(texts)]


def fuse(*rankings: list[str]) -> list[str]:
    """Reciprocal rank fusion."""
    score: dict[str, float] = {}
    for ranking in rankings:
        for pos, i in enumerate(ranking, start=1):
            score[i] = score.get(i, 0.0) + 1 / (RRF_K + pos)
    return sorted(score, key=lambda i: (-score[i], i))


class LocalEmbeddings(Embeddings):
    """LangChain's interface for "turn text into numbers", around any local function that does it."""

    def __init__(self, fn: Embedder):
        self.fn = fn

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self.fn(texts)

    def embed_query(self, text: str) -> list[float]:
        return self.fn([text])[0]


class RuleIndex:
    def __init__(self, chunks: list[Chunk], embed: Embedder):
        if not chunks:
            raise ValueError("nothing to index")
        self.chunks = {c.id: c for c in chunks}
        if len(self.chunks) != len(chunks):
            raise ValueError("duplicate chunk ids")
        self.words = BM25({c.id: self._indexed_text(c) for c in chunks})
        # LangChain's Chroma vector store, in memory. The random name keeps two indexes in one process apart.
        self.store = Chroma(collection_name=f"rules-{uuid.uuid4().hex}", embedding_function=LocalEmbeddings(embed),
                            client_settings=Settings(anonymized_telemetry=False), collection_metadata={"hnsw:space": "cosine"})
        self.store.add_documents([Document(page_content=self._indexed_text(c), metadata={"chunk_id": c.id}) for c in chunks],
                                 ids=list(self.chunks))

    @staticmethod
    def _indexed_text(c: Chunk) -> str:
        return f"{c.title}. {c.text}"

    def get(self, chunk_id: str) -> Optional[Chunk]:
        return self.chunks.get(chunk_id)

    def _allowed(self, account: str, kinds: tuple[str, ...], club_id: Optional[int]) -> set[str]:
        return {c.id for c in self.chunks.values() if c.kind in kinds and c.applies_to(account)
                and (c.club_id is None or c.club_id == club_id)}

    def search(self, query: str, account: str, k: int = 5, kinds: tuple[str, ...] = ("rule", "handbook"),
               club_id: Optional[int] = None, mode: str = "hybrid") -> list[Chunk]:
        allowed = self._allowed(account, kinds, club_id)
        if not allowed:
            return []
        rankings = []
        if mode in ("hybrid", "meaning"):
            found = self.store.similarity_search(query, k=len(allowed), filter={"chunk_id": {"$in": sorted(allowed)}})
            rankings.append([d.metadata["chunk_id"] for d in found])
        if mode in ("hybrid", "words"):
            rankings.append(self.words.rank(query, allowed))
        return [self.chunks[i] for i in fuse(*rankings)[:k]]


def build_index(conn, club_id: int, policy: Policy, embed: Optional[Embedder] = None, handbook: Optional[Path] = None,
                document: Optional[list[Chunk]] = None) -> RuleIndex:
    """Everything one club may search. A handbook is optional: without one, the policy pack's rules are the corpus.
    `document` is the club's own uploaded copy of the guidelines, already split (guidelines.py); it replaces the pack's handbook."""
    path = handbook or HANDBOOK_DIR / f"{policy.id.replace('-', '_')}.md"
    if handbook and not path.exists():
        raise FileNotFoundError(path)
    prose = document if document else parse_handbook(path.read_text(), policy.name) if path.exists() else []
    return RuleIndex(rule_chunks(policy) + prose + past_chunks(conn, club_id), embed or minilm())
