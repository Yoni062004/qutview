"""Retrieval for "Ask QUTVIEW": find the report passages that answer a question.

  bm25_search   keyword search over the FTS5 index (BM25 ranking, report
                title weighted below chunk text). Always available.
  embed_search  cosine similarity over stored chunk vectors (numpy). Runs only
                when the index holds vectors AND an embedder is available —
                see the README eval for whether that is switched on.
  rrf           Reciprocal Rank Fusion (k=60) merges the two rankings when
                both ran ("hybrid").

Commodity filter: when the question names a commodity (same keyword matcher
as chunk tagging), only chunks tagged with it are searched.

Abstaining: BM25 scores are relative, so "is the best hit relevant at all?"
is judged by IDF-weighted term coverage — the share of the question's
informative words (rare words count more) that appear in the passage. Below
MIN_COVERAGE (and, in hybrid mode, below MIN_COSINE) nothing is returned:
an honest "not covered" beats a confident answer from the wrong passage.
"""
import math
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rag.commodity_match import load_terms, match_commodities  # noqa: E402

RRF_K = 60
TOP_K = 5
CANDIDATES = 50          # per-retriever pool before fusion
MIN_COVERAGE = 0.5       # IDF-weighted share of question terms in a passage
MIN_COSINE = 0.80        # vector-only relevance floor (bge-small scale)
TITLE_WEIGHT, TEXT_WEIGHT = 0.5, 1.0
EMBED_MODEL = "BAAI/bge-small-en-v1.5"

STOPWORDS = frozenset("""
a about above after again against all also am an and any are as at be because been
before being below between both but by can could did do does doing down during each
few for from further had has have having he her here hers how i if in into is it its
itself just me more most my no nor not now of off on once only or other our out over
own same she should so some such than that the their them then there these they this
those through to too under until up very was we were what when where which while who
whom why will with would you your much many expected expect expects tell explain
describe according latest current currently
""".split())


# ---------------------------------------------------------------- helpers

def query_terms(question: str) -> list[str]:
    """Informative lowercase words of a question, de-duplicated in order."""
    seen, out = set(), []
    for w in re.findall(r"[a-z0-9]+", question.lower()):
        if len(w) < 2 or w in STOPWORDS or w in seen:
            continue
        seen.add(w)
        out.append(w)
    return out


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _commodity_clause(commodity_ids, alias="c"):
    if not commodity_ids:
        return "", []
    clause = " OR ".join(f"('|' || {alias}.commodity_ids || '|') LIKE ?" for _ in commodity_ids)
    return f" AND ({clause})", [f"%|{cid}|%" for cid in commodity_ids]


def index_ready(conn) -> bool:
    try:
        return conn.execute("SELECT count(*) FROM doc_chunk").fetchone()[0] > 0
    except sqlite3.OperationalError:
        return False


def detect_commodities(conn, question: str) -> list[str]:
    return match_commodities(question, load_terms(conn))


def rrf(rankings: list[list], k: int = RRF_K) -> dict:
    """Reciprocal Rank Fusion: score(d) = sum over rankings of 1 / (k + rank),
    rank 1-based. Rewards items ranked well by several retrievers without
    needing their raw scores to be comparable."""
    scores: dict = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return scores


# ---------------------------------------------------------------- keyword

def bm25_search(conn, question: str, k: int = CANDIDATES,
                commodity_ids: list[str] | None = None) -> list[tuple[int, float]]:
    """[(chunk_id, score)] best first; score = -bm25 (higher is better).
    Any question word may match (OR); BM25 rewards chunks matching more and
    rarer words."""
    terms = query_terms(question)
    if not terms:
        return []
    where, params = _commodity_clause(commodity_ids)
    rows = conn.execute(
        f"""SELECT f.rowid, bm25(doc_chunk_fts, {TITLE_WEIGHT}, {TEXT_WEIGHT}) AS s
            FROM doc_chunk_fts f JOIN doc_chunk c ON c.chunk_id = f.rowid
            WHERE doc_chunk_fts MATCH ?{where}
            ORDER BY s LIMIT ?""",
        [" OR ".join(_fts_phrase(t) for t in terms), *params, k]).fetchall()
    return [(cid, -s) for cid, s in rows]


def term_coverage(conn, question: str, chunk_ids: list[int]) -> dict[int, float]:
    """{chunk_id: IDF-weighted share of question terms present in the chunk's
    text}. A term absent from the whole corpus gets the highest IDF, so an
    off-topic question ('World Cup') scores low even if one common word
    ('world') matches."""
    terms = query_terms(question)
    if not terms or not chunk_ids:
        return {c: 0.0 for c in chunk_ids}
    n = conn.execute("SELECT count(*) FROM doc_chunk").fetchone()[0]
    ids = ",".join(str(int(c)) for c in chunk_ids)
    weights, present = {}, {c: set() for c in chunk_ids}
    for t in terms:
        q = "text : " + _fts_phrase(t)
        df = conn.execute("SELECT count(*) FROM doc_chunk_fts WHERE doc_chunk_fts MATCH ?",
                          (q,)).fetchone()[0]
        weights[t] = math.log((n - df + 0.5) / (df + 0.5) + 1.0)
        for (rid,) in conn.execute(
                f"SELECT rowid FROM doc_chunk_fts WHERE doc_chunk_fts MATCH ? "
                f"AND rowid IN ({ids})", (q,)):
            present[rid].add(t)
    total = sum(weights.values()) or 1.0
    return {c: sum(weights[t] for t in present[c]) / total for c in chunk_ids}


# ---------------------------------------------------------------- vectors

class Embedder:
    """fastembed (ONNX, no torch) wrapper. Imported lazily: the dashboard and
    keyword mode never need it."""

    def __init__(self, model_name: str = EMBED_MODEL):
        from fastembed import TextEmbedding

        self.model = TextEmbedding(model_name=model_name)

    def embed_passages(self, texts: list[str]):
        import numpy as np

        return _normalise(np.array(list(self.model.passage_embed(texts)), dtype=np.float32))

    def embed_query(self, text: str):
        import numpy as np

        return _normalise(np.array(list(self.model.query_embed(text)), dtype=np.float32))[0]


def _normalise(m):
    import numpy as np

    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


_EMBEDDER = None


def default_embedder():
    """Shared Embedder, or None when fastembed is not installed."""
    global _EMBEDDER
    if _EMBEDDER is None:
        try:
            _EMBEDDER = Embedder()
        except ImportError:
            return None
    return _EMBEDDER


def embed_search(conn, question: str, k: int = CANDIDATES,
                 commodity_ids: list[str] | None = None,
                 embedder=None) -> list[tuple[int, float]] | None:
    """[(chunk_id, cosine)] best first, or None when vector search cannot run
    (no stored vectors, or no embedder) — callers then use keyword only."""
    try:
        has = conn.execute("SELECT 1 FROM doc_chunk WHERE embedding IS NOT NULL "
                           "LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None
    if not has:
        return None
    embedder = embedder or default_embedder()
    if embedder is None:
        return None
    import numpy as np

    where, params = _commodity_clause(commodity_ids)
    rows = conn.execute(f"SELECT c.chunk_id, c.embedding FROM doc_chunk c "
                        f"WHERE c.embedding IS NOT NULL{where}", params).fetchall()
    if not rows:
        return []
    ids = [r[0] for r in rows]
    matrix = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
    sims = matrix @ embedder.embed_query(question)
    order = np.argsort(-sims)[:k]
    return [(ids[i], float(sims[i])) for i in order]


# ---------------------------------------------------------------- retrieve

def _fetch(conn, chunk_ids: list[int]) -> dict[int, dict]:
    if not chunk_ids:
        return {}
    ids = ",".join(str(int(c)) for c in chunk_ids)
    cur = conn.execute(
        f"""SELECT c.chunk_id, c.source_id, c.ordinal, c.text, c.commodity_ids,
                   s.title, s.publisher, s.url, s.published_date, s.license
            FROM doc_chunk c JOIN doc_source s ON s.source_id = c.source_id
            WHERE c.chunk_id IN ({ids})""")
    cols = [d[0] for d in cur.description]
    return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def retrieve(conn, question: str, k: int = TOP_K, use_vectors: bool = True,
             embedder=None, min_coverage: float = MIN_COVERAGE,
             min_cosine: float = MIN_COSINE) -> dict:
    """Top-k passages for a question.

    Returns {"passages": [...], "retrievers": ["keyword"] or ["keyword",
    "vector"], "commodity_ids": [...], "abstained": bool, "reason": str}.
    Each passage: chunk_id, source_id, ordinal, text, commodity_ids, title,
    publisher, url, published_date, license, score, coverage, found_by."""
    out = {"passages": [], "retrievers": [], "commodity_ids": [],
           "abstained": True, "reason": ""}
    if not index_ready(conn):
        out["reason"] = "report index not built (run src/rag/ingest_docs.py)"
        return out
    cids = detect_commodities(conn, question)
    out["commodity_ids"] = cids
    kw = bm25_search(conn, question, CANDIDATES, cids)
    vec = embed_search(conn, question, CANDIDATES, cids, embedder) if use_vectors else None
    out["retrievers"] = ["keyword"] + (["vector"] if vec is not None else [])

    found_by: dict[int, list[str]] = {}
    for name, hits in (("keyword", kw), ("vector", vec or [])):
        for cid, _ in hits:
            found_by.setdefault(cid, []).append(name)
    if vec is not None:
        fused = rrf([[c for c, _ in kw], [c for c, _ in vec]])
        ranked = sorted(fused, key=fused.get, reverse=True)[:k]
        scores = fused
    else:
        ranked = [c for c, _ in kw[:k]]
        scores = dict(kw)
    if not ranked:
        out["reason"] = ("no passage mentions " + "/".join(cids) if cids
                         else "no passage matches the question's words")
        return out

    coverage = term_coverage(conn, question, ranked)
    cosines = dict(vec or [])
    relevant = (max(coverage.values()) >= min_coverage
                or (vec is not None and max(cosines.get(c, 0.0) for c in ranked) >= min_cosine))
    if not relevant:
        out["reason"] = (f"best passage covers {max(coverage.values()):.0%} of the "
                         f"question's key terms (threshold {min_coverage:.0%})")
        return out

    meta = _fetch(conn, ranked)
    out["passages"] = [{**meta[c], "score": scores[c], "coverage": coverage[c],
                        "found_by": found_by.get(c, [])} for c in ranked]
    out["abstained"] = False
    return out
