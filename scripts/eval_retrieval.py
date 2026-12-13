"""Retrieval evaluation for Ask QUTVIEW: keyword (BM25) vs hybrid (BM25 +
vectors, RRF). Makes ZERO API calls — it never imports the answer module or
the Anthropic SDK; it scores retrieval only.

Questions: tests/rag_eval/questions.csv, written and committed before any
retrieval code existed. q-rows have expected source_id(s); x-rows are
off-topic and should be abstained on.

Metrics (answerable questions only):
  recall@5  share of questions with a passage from an expected source in
            the top 5
  MRR@10    mean of 1/rank of the first expected-source passage in the top
            10 (0 if none)
Ranking metrics run with abstention disabled, so they measure ranking alone;
abstention is reported separately at the production thresholds.

Adoption bar, fixed BEFORE the first run: embeddings ship only if hybrid
improves recall@5 by >= 0.10 absolute (3+ of 27 questions) AND does not
lower MRR@10. Anything less does not justify ~80 MB of ONNX runtime + model
on Streamlit Cloud and a slower ingest.

Hybrid needs fastembed installed locally (pip install fastembed); vectors are
written into a TEMPORARY COPY of the DB, never into data/qutview.db.

Run:  python scripts/eval_retrieval.py              (keyword + hybrid)
      python scripts/eval_retrieval.py --keyword    (keyword only)
"""
import csv
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from common import DB_PATH  # noqa: E402
from rag.retrieve import MIN_COSINE, MIN_COVERAGE, retrieve  # noqa: E402

QUESTIONS = PROJECT_ROOT / "tests" / "rag_eval" / "questions.csv"
RECALL_K, MRR_K = 5, 10
BAR_RECALL_GAIN = 0.10


def load_questions(path: Path = QUESTIONS) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["expected"] = {s for s in r["expected_source_ids"].split("|") if s}
    return rows


def first_hit_rank(source_ids: list[str], expected: set[str]) -> int | None:
    for rank, sid in enumerate(source_ids, start=1):
        if sid in expected:
            return rank
    return None


def score(ranks: list[int | None]) -> tuple[float, float]:
    """(recall@RECALL_K, MRR@MRR_K) from first-hit ranks (None = miss)."""
    n = len(ranks) or 1
    recall = sum(1 for r in ranks if r is not None and r <= RECALL_K) / n
    mrr = sum(1.0 / r for r in ranks if r is not None and r <= MRR_K) / n
    return recall, mrr


def run_mode(conn, questions, use_vectors: bool, embedder=None) -> dict:
    ranks, abstain_ok, false_abstain, per_q = [], 0, 0, {}
    t0 = time.time()
    for q in questions:
        if q["expected"]:
            r = retrieve(conn, q["question"], k=MRR_K, use_vectors=use_vectors,
                         embedder=embedder, min_coverage=0.0, min_cosine=-1.0)
            rank = first_hit_rank([p["source_id"] for p in r["passages"]], q["expected"])
            ranks.append(rank)
            per_q[q["question_id"]] = rank
            retrievers = r["retrievers"]
        prod = retrieve(conn, q["question"], k=RECALL_K, use_vectors=use_vectors,
                        embedder=embedder, min_coverage=MIN_COVERAGE, min_cosine=MIN_COSINE)
        if q["expected"]:
            false_abstain += prod["abstained"]
        else:
            abstain_ok += prod["abstained"]
            per_q[q["question_id"]] = "abstained" if prod["abstained"] else "answered"
    recall, mrr = score(ranks)
    return {"recall": recall, "mrr": mrr, "per_q": per_q, "retrievers": retrievers,
            "abstain_ok": abstain_ok, "false_abstain": false_abstain,
            "secs": time.time() - t0}


def embed_copy(db_path: Path, embedder) -> Path:
    """Temp copy of the DB with every chunk embedded (the real DB is untouched)."""
    tmp = Path(tempfile.mkdtemp()) / "eval.db"
    shutil.copy(db_path, tmp)
    conn = sqlite3.connect(tmp)
    rows = conn.execute("SELECT chunk_id, text FROM doc_chunk ORDER BY chunk_id").fetchall()
    vecs = embedder.embed_passages([t for _, t in rows])
    conn.executemany("UPDATE doc_chunk SET embedding = ? WHERE chunk_id = ?",
                     [(v.astype("float32").tobytes(), cid) for (cid, _), v in zip(rows, vecs)])
    conn.commit()
    conn.close()
    return tmp


def main() -> None:
    questions = load_questions()
    answerable = [q for q in questions if q["expected"]]
    offtopic = [q for q in questions if not q["expected"]]
    print(f"{len(answerable)} answerable + {len(offtopic)} off-topic questions")

    with sqlite3.connect(DB_PATH) as conn:
        kw = run_mode(conn, questions, use_vectors=False)
    results = {"keyword": kw}

    if "--keyword" not in sys.argv:
        from rag.retrieve import Embedder

        t0 = time.time()
        embedder = Embedder()
        tmp = embed_copy(DB_PATH, embedder)
        print(f"embedded corpus in {time.time() - t0:.0f}s (temp copy {tmp})")
        conn = sqlite3.connect(tmp)
        try:
            results["hybrid"] = run_mode(conn, questions, use_vectors=True, embedder=embedder)
        finally:
            conn.close()

    print(f"\n| mode | retrievers | recall@{RECALL_K} | MRR@{MRR_K} | off-topic abstained "
          f"| answerable wrongly abstained |")
    print("|---|---|---|---|---|---|")
    for name, r in results.items():
        print(f"| {name} | {'+'.join(r['retrievers'])} | {r['recall']:.2f} | {r['mrr']:.2f} "
              f"| {r['abstain_ok']}/{len(offtopic)} | {r['false_abstain']}/{len(answerable)} |")

    print("\nFirst expected-source rank per question (- = not in top "
          f"{MRR_K}):")
    ids = [q["question_id"] for q in questions]
    for qid in ids:
        cells = []
        for name, r in results.items():
            v = r["per_q"].get(qid)
            cells.append(f"{name}={v if v is not None else '-'}")
        print(f"  {qid}: " + "  ".join(cells))

    if "hybrid" in results:
        gain = results["hybrid"]["recall"] - kw["recall"]
        mrr_ok = results["hybrid"]["mrr"] >= kw["mrr"]
        verdict = ("ADOPT hybrid" if gain >= BAR_RECALL_GAIN - 1e-9 and mrr_ok
                   else "KEEP keyword-only")
        print(f"\nrecall@{RECALL_K} gain {gain:+.2f} (bar +{BAR_RECALL_GAIN:.2f}), "
              f"MRR {'not lower' if mrr_ok else 'LOWER'} -> {verdict}")


if __name__ == "__main__":
    main()
