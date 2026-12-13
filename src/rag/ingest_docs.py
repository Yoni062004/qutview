"""Ingest public commodity reports into the "Ask QUTVIEW" retrieval index.

Reads the corpus manifest (data/rag_sources.csv), downloads each PDF into the
gitignored cache (data/rag_cache/), extracts text, splits it into
paragraph-aligned chunks, tags each chunk with the commodities it mentions,
and writes three tables into data/qutview.db:

  doc_source      one row per report (title, publisher, url, date, licence)
  doc_chunk       ~800-1200-char passages; embedding BLOB stays NULL unless
                  the retrieval eval justified embeddings (see README)
  doc_chunk_fts   FTS5 keyword index over (report title, chunk text) —
                  contentless, so chunk text is stored once, in doc_chunk

Licence discipline (the DB is committed to a PUBLIC repo): a manifest row
with a blank licence, or a licence outside the republishable families below,
is refused. Only chunk text + metadata enter the DB — never the PDFs. Each
PDF is also checked against its own text before it is accepted: a USDA GAIN
report must contain its report number, a CC BY document its licence code.

Fail loudly, never half-built: every document is fetched, verified and
chunked BEFORE the database is touched; the index is then replaced inside one
transaction. Any error exits non-zero and leaves the previous index intact.

Run:  python src/rag/ingest_docs.py            (downloads missing PDFs)
      python src/rag/ingest_docs.py --offline  (cache only, no network)
"""
import csv
import re
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import DATA_DIR, DB_PATH, get_connection, record_data_source  # noqa: E402
from rag.commodity_match import load_terms, match_commodities  # noqa: E402

MANIFEST = DATA_DIR / "rag_sources.csv"
CACHE_DIR = DATA_DIR / "rag_cache"
MANIFEST_COLUMNS = ["source_id", "title", "publisher", "url", "published_date",
                    "license", "commodity_ids"]
# Licence families whose terms permit republishing extracted text. Anything
# else is refused even if non-blank.
ALLOWED_LICENSE_PREFIXES = ("Public domain", "CC BY")

CHUNK_MIN = 800        # pack paragraphs until at least this long...
CHUNK_MAX = 1200       # ...but never past this (oversized paragraphs are
                       # split on sentence boundaries)
OVERLAP_MAX = 250      # carry the previous chunk's last sentence if <= this
TAIL_MIN = 200         # a final scrap shorter than this merges backwards
# A chunk where this share of tokens are bare numbers is a flattened table:
# PDF extraction loses its rows/columns, so a figure can no longer be tied to
# the right year or series. Dropped rather than offered as citable evidence.
TABLE_NUMERIC_SHARE = 0.40
TABLE_MIN_TOKENS = 20

USER_AGENT = "QUTVIEW-corpus-builder/1.0 (+public reports ingest)"
MAX_RETRIES = 3

SCHEMA = """
CREATE TABLE doc_source (
    source_id       TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    publisher       TEXT NOT NULL,
    url             TEXT NOT NULL,
    published_date  TEXT NOT NULL,     -- 'YYYY-MM-DD', from the document itself
    license         TEXT NOT NULL,     -- exact licence string from the manifest
    fetched_at      TEXT NOT NULL
);
CREATE TABLE doc_chunk (
    chunk_id        INTEGER PRIMARY KEY,   -- = doc_chunk_fts rowid
    source_id       TEXT NOT NULL REFERENCES doc_source(source_id),
    ordinal         INTEGER NOT NULL,      -- position within the document
    text            TEXT NOT NULL,
    commodity_ids   TEXT NOT NULL DEFAULT '',  -- pipe-separated dim_commodity ids
    embedding       BLOB                   -- float32 vector, NULL = not embedded
);
CREATE INDEX doc_chunk_source ON doc_chunk(source_id, ordinal);
CREATE VIRTUAL TABLE doc_chunk_fts USING fts5(
    title, text, content='', tokenize='porter unicode61 remove_diacritics 2'
);
"""
RAG_TABLES = ("doc_chunk_fts", "doc_chunk", "doc_source")


class IngestError(RuntimeError):
    """Any reason a document must not enter the index."""


# ---------------------------------------------------------------- manifest

def read_manifest(path: Path = MANIFEST) -> list[dict]:
    """Rows of the manifest, validated. Raises IngestError on a missing
    column, a duplicate id, a blank field, or a non-republishable licence."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = [c for c in MANIFEST_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise IngestError(f"manifest {path.name} is missing columns {missing}")
        rows = [{k: (v or "").strip() for k, v in r.items()} for r in reader]
    seen = set()
    for i, r in enumerate(rows, start=2):
        sid = r["source_id"] or f"<row {i}>"
        if not r["license"]:
            raise IngestError(f"{sid}: blank licence — refusing to ingest (the DB is public)")
        if not r["license"].startswith(ALLOWED_LICENSE_PREFIXES):
            raise IngestError(f"{sid}: licence {r['license']!r} is not in a "
                              f"republishable family {ALLOWED_LICENSE_PREFIXES}")
        for col in ("source_id", "title", "publisher", "url", "published_date"):
            if not r[col]:
                raise IngestError(f"{sid}: blank {col}")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["published_date"]):
            raise IngestError(f"{sid}: published_date must be YYYY-MM-DD")
        if sid in seen:
            raise IngestError(f"duplicate source_id {sid}")
        seen.add(sid)
    return rows


# ---------------------------------------------------------------- fetch + verify

def fetch_pdf(row: dict, cache_dir: Path = CACHE_DIR, offline: bool = False) -> Path:
    """Cached PDF path for a manifest row, downloading it if absent."""
    path = cache_dir / f"{row['source_id']}.pdf"
    if path.exists() and path.read_bytes()[:5] == b"%PDF-":
        return path
    if offline:
        raise IngestError(f"{row['source_id']}: not in cache and --offline given")
    import requests  # lazy: tests and the dashboard never download

    cache_dir.mkdir(parents=True, exist_ok=True)
    last = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(row["url"], headers={"User-Agent": USER_AGENT}, timeout=180)
            if r.status_code == 200 and r.content[:5] == b"%PDF-":
                path.write_bytes(r.content)
                return path
            last = f"HTTP {r.status_code}, content-type {r.headers.get('content-type')}"
        except requests.RequestException as exc:
            last = str(exc)
        time.sleep(2 * attempt)
    raise IngestError(f"{row['source_id']}: download failed ({last})")


def extract_pages(path: Path) -> list[str]:
    from pypdf import PdfReader  # lazy: only the ingest needs it

    return [p.extract_text() or "" for p in PdfReader(path).pages]


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def verify_document(row: dict, pages: list[str]) -> None:
    """The PDF must be the document the manifest claims: a GAIN report carries
    its report number; a CC BY document states its licence code."""
    text = _squash(" ".join(pages))
    if len(text) < 2000:
        raise IngestError(f"{row['source_id']}: almost no extractable text "
                          f"({len(text)} chars) — scanned PDF?")
    gain = re.fullmatch(r"usda-gain-([A-Z]{2}\d{4}-\d{4})", row["source_id"])
    if gain and gain.group(1) not in text:
        raise IngestError(f"{row['source_id']}: report number {gain.group(1)} "
                          f"not found in the PDF — wrong document?")
    if row["license"].startswith("CC BY"):
        code = row["license"].split(" (")[0]          # e.g. 'CC BY 3.0 IGO'
        if code not in text:
            raise IngestError(f"{row['source_id']}: licence {code!r} not stated "
                              f"in the document")


# ---------------------------------------------------------------- text -> chunks

def _fix_glyphs(text: str) -> str:
    # pypdf renders curly quotes / dashes it cannot map as U+FFFD.
    text = re.sub(r"(?<=\w)�(?=(?:s|t|re|ve|ll|d)\b)", "'", text)
    text = re.sub(r"[-]", " ", text)   # private-use bullet glyphs
    return text.replace("�", " - ")


def _boilerplate(pages: list[list[str]]) -> set[str]:
    """Running headers/footers: a line (digits masked) on >= half the pages."""
    if len(pages) < 4:
        return set()
    counts: dict[str, int] = {}
    for lines in pages:
        for key in {re.sub(r"\d+", "#", ln.strip()) for ln in lines if ln.strip()}:
            counts[key] = counts.get(key, 0) + 1
    return {k for k, n in counts.items() if n >= max(3, len(pages) / 2)}


def _join_lines(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        ln = ln.strip()
        if out.endswith("-") and ln[:1].islower():
            out = out[:-1] + ln          # re-join a hyphenated line break
        else:
            out = f"{out} {ln}" if out else ln
    return _squash(out).strip()


def pages_to_paragraphs(pages: list[str]) -> list[str]:
    """Paragraphs from per-page PDF text. A paragraph ends at a blank line
    (USDA layout) or after a short line — a paragraph's last line or a
    heading is visibly shorter than the column width (World Bank two-column
    layout has no blank lines). Headers/footers and bare page numbers go."""
    split = [_fix_glyphs(p).splitlines() for p in pages]
    noise = _boilerplate(split)
    paragraphs: list[str] = []
    for lines in split:
        kept = [ln.rstrip() for ln in lines
                if re.sub(r"\d+", "#", ln.strip()) not in noise
                and not re.fullmatch(r"\s*\d{1,3}\s*", ln)]
        widths = [len(ln.strip()) for ln in kept if ln.strip()]
        short = 0.7 * statistics.median(widths) if widths else 0
        buf: list[str] = []
        for ln in kept:
            if not ln.strip():
                if buf:
                    paragraphs.append(_join_lines(buf))
                    buf = []
                continue
            buf.append(ln)
            # short line = paragraph end, unless it ends mid-word ("hyphen-")
            if len(ln.strip()) < short and not ln.rstrip().endswith("-"):
                paragraphs.append(_join_lines(buf))
                buf = []
        if buf:
            paragraphs.append(_join_lines(buf))
    return [p for p in paragraphs if p]


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")


def split_sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_END.split(text) if s]


def _split_oversized(paragraph: str, max_chars: int) -> list[str]:
    """Sentence-aligned pieces <= max_chars; a single sentence longer than
    max_chars is hard-split on whitespace (rare: flattened tables)."""
    pieces, cur = [], ""
    for sent in split_sentences(paragraph):
        while len(sent) > max_chars:
            cut = sent.rfind(" ", 0, max_chars)
            cut = cut if cut > 0 else max_chars
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        if cur and len(cur) + 1 + len(sent) > max_chars:
            pieces.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}" if cur else sent
    if cur:
        pieces.append(cur)
    return pieces


def chunk_paragraphs(paragraphs: list[str], min_chars: int = CHUNK_MIN,
                     max_chars: int = CHUNK_MAX, overlap_max: int = OVERLAP_MAX,
                     tail_min: int = TAIL_MIN) -> list[str]:
    """Pack whole paragraphs into chunks of min_chars..max_chars.

    - A chunk closes at a paragraph boundary once it reaches min_chars, or
      when the next paragraph would push it past max_chars.
    - A paragraph longer than max_chars is split on sentence boundaries.
    - Overlap: each new chunk opens with the previous chunk's last sentence
      when that sentence is <= overlap_max chars (context across the cut).
    - A final scrap under tail_min chars merges into the previous chunk.
    """
    units: list[str] = []
    for p in paragraphs:
        units.extend(_split_oversized(p, max_chars) if len(p) > max_chars else [p])

    chunks: list[str] = []
    cur, seed_len = "", 0          # seed_len: chars of cur that are overlap

    def close() -> None:
        nonlocal cur, seed_len
        chunks.append(cur)
        cur = _overlap_seed(cur, overlap_max)
        seed_len = len(cur)

    for u in units:
        if len(cur) > seed_len and len(cur) + 1 + len(u) > max_chars:
            close()                                # would overflow: cut here
        if cur and len(cur) + 1 + len(u) > max_chars:
            cur, seed_len = "", 0                  # overlap seed doesn't fit
        cur = f"{cur} {u}" if cur else u
        if len(cur) >= min_chars:
            close()
    new_text = cur[seed_len:].strip()
    if new_text:
        if chunks and len(new_text) < tail_min:
            chunks[-1] = f"{chunks[-1]} {new_text}"   # tiny scrap: merge back
        else:
            chunks.append(cur)
    return chunks


def _overlap_seed(chunk: str, overlap_max: int) -> str:
    sents = split_sentences(chunk)
    last = sents[-1] if sents else ""
    return last if 0 < len(last) <= overlap_max and len(sents) > 1 else ""


def is_table_like(text: str) -> bool:
    """A flattened table, or a table of contents (dot leaders)."""
    if len(re.findall(r"\.{5,}", text)) >= 3:
        return True
    tokens = text.split()
    if len(tokens) < TABLE_MIN_TOKENS:
        return False
    numeric = sum(1 for t in tokens if re.fullmatch(r"[(\-–]?[\d.,%/]+\)?", t))
    return numeric / len(tokens) > TABLE_NUMERIC_SHARE


def document_chunks(pages: list[str]) -> tuple[list[str], int]:
    """(kept chunks, number dropped as flattened tables)."""
    chunks = chunk_paragraphs(pages_to_paragraphs(pages))
    kept = [c for c in chunks if not is_table_like(c)]
    return kept, len(chunks) - len(kept)


def tag_chunk(text: str, doc_commodities: list[str], terms: dict) -> list[str]:
    """Commodities the chunk itself names; a chunk naming none inherits the
    document's manifest tags (general context inside a rice report is still
    rice context)."""
    return match_commodities(text, terms) or list(doc_commodities)


# ---------------------------------------------------------------- write

def build_index(conn: sqlite3.Connection, docs: list[tuple[dict, list[str]]],
                embeddings: dict | None = None) -> int:
    """Replace the whole RAG index with docs = [(manifest_row, chunks)] in ONE
    transaction (DDL included): either the new index is complete or the old
    one is untouched. embeddings: optional {(source_id, ordinal): bytes}.
    Returns the number of chunks written."""
    terms = load_terms(conn)
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    previous_isolation = conn.isolation_level
    conn.isolation_level = None              # manual transaction control
    try:
        conn.execute("BEGIN")
        for t in RAG_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                conn.execute(stmt)
        n = 0
        for row, chunks in docs:
            conn.execute(
                "INSERT INTO doc_source (source_id, title, publisher, url, "
                "published_date, license, fetched_at) VALUES (?,?,?,?,?,?,?)",
                (row["source_id"], row["title"], row["publisher"], row["url"],
                 row["published_date"], row["license"], fetched_at))
            doc_tags = [c for c in row.get("commodity_ids", "").split("|") if c]
            for ordinal, text in enumerate(chunks):
                tags = tag_chunk(text, doc_tags, terms)
                vec = (embeddings or {}).get((row["source_id"], ordinal))
                cur = conn.execute(
                    "INSERT INTO doc_chunk (source_id, ordinal, text, commodity_ids, "
                    "embedding) VALUES (?,?,?,?,?)",
                    (row["source_id"], ordinal, text, "|".join(tags), vec))
                conn.execute("INSERT INTO doc_chunk_fts (rowid, title, text) "
                             "VALUES (?,?,?)", (cur.lastrowid, row["title"], text))
                n += 1
        if n == 0:
            raise IngestError("no chunks to index — refusing to replace the index "
                              "with an empty one")
        record_data_source(conn, "doc_corpus", "live")
        conn.execute("COMMIT")
        return n
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = previous_isolation


def corpus_stamp(conn) -> str:
    """Version of the report index ('' when not built) — part of the answer
    cache key, so a re-ingest invalidates cached answers."""
    try:
        row = conn.execute("SELECT max(fetched_at) || ':' || count(*) FROM doc_source").fetchone()
        return row[0] or ""
    except sqlite3.OperationalError:
        return ""


# ---------------------------------------------------------------- CLI

def prepare(rows: list[dict], offline: bool = False) -> list[tuple[dict, list[str]]]:
    """Fetch, verify and chunk every document. Network/IO only — no DB."""
    docs = []
    for row in rows:
        pages = extract_pages(fetch_pdf(row, offline=offline))
        verify_document(row, pages)
        chunks, dropped = document_chunks(pages)
        if not chunks:
            raise IngestError(f"{row['source_id']}: produced no usable chunks")
        print(f"  {row['source_id']:<24} {len(pages):>3} pages -> {len(chunks):>4} "
              f"chunks ({dropped} table-like dropped)")
        docs.append((row, chunks))
    return docs


def main() -> None:
    offline = "--offline" in sys.argv
    size_before = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    try:
        rows = read_manifest(MANIFEST)
        print(f"Manifest: {len(rows)} documents")
        docs = prepare(rows, offline=offline)
        conn = get_connection()
        try:
            n = build_index(conn, docs)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — fail loudly, index untouched
        print(f"INGEST FAILED — existing report index left untouched: {exc}",
              file=sys.stderr)
        sys.exit(1)
    size_after = DB_PATH.stat().st_size
    print(f"Indexed {len(docs)} documents, {n} chunks. "
          f"DB {size_before/1e6:.2f} MB -> {size_after/1e6:.2f} MB")


if __name__ == "__main__":
    main()
