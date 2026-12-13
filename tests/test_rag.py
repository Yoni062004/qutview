"""Ask QUTVIEW (src/rag/) — offline: no network, no API, synthetic corpus.

Covers the chunker, the manifest licence gate, the FTS index build and
retrieval, RRF, commodity detection, abstaining, citation-scoped grounding
(verify_answer) and the ask() fallbacks. The last test is the regression
guard for the hard constraint: retrieved passage text must never reach the
corridor brief's facts dict (verify_grounding harvests every number in it).
"""
import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from conftest import make_facts
from rag import answer as ans
from rag import ingest_docs as ing
from rag import retrieve as ret
from rag.commodity_match import build_terms, match_commodities

M = 1e6

GAIN_LICENSE = "Public domain (U.S. Government work; 17 U.S.C. 105)"
RICE_DOC = {
    "source_id": "usda-gain-AT2026-0001", "title": "Atlantis: Grain and Feed Annual",
    "publisher": "USDA Foreign Agricultural Service (GAIN)", "url": "https://example.org/at",
    "published_date": "2026-04-01", "license": GAIN_LICENSE, "commodity_ids": "rice",
}
OUTLOOK_DOC = {
    "source_id": "wb-test-outlook", "title": "Test Commodity Outlook",
    "publisher": "World Bank", "url": "https://example.org/wb",
    "published_date": "2026-10-28", "license": "CC BY 3.0 IGO", "commodity_ids": "",
}
RICE_CHUNKS = [
    "Atlantis rice production is forecast at 4.2 million metric tons in MY 2026/27, "
    "up 3 percent on better monsoon rains.",
    "Atlantis rice exports are projected at 1,350,000 tons as the parboiled rice "
    "export duty of 20 percent was removed.",
    "General notes on Atlantis port logistics and grain storage capacity of 600,000 tons.",
]
OUTLOOK_CHUNKS = [
    "Palm oil prices are expected to fall 8 percent in 2026 as Indonesian output recovers.",
    "Fertilizer prices rose 22 percent in the third quarter, led by urea.",
]


@pytest.fixture
def rag_db(db):
    conn = db.connect()
    ing.build_index(conn, [(RICE_DOC, RICE_CHUNKS), (OUTLOOK_DOC, OUTLOOK_CHUNKS)])
    yield conn
    conn.close()


# ---------------------------------------------------------------- chunker

def _para(i, n_sent=4):
    return " ".join(f"Paragraph {i} sentence {j} talks about wheat supply and the "
                    f"logistics chain in some detail." for j in range(n_sent))


def test_chunks_stay_within_bounds_and_end_on_paragraph_boundaries():
    paras = [_para(i) for i in range(12)]            # ~330 chars each
    chunks = ing.chunk_paragraphs(paras)
    assert len(chunks) > 1
    assert all(len(c) <= ing.CHUNK_MAX for c in chunks)
    assert all(len(c) >= ing.CHUNK_MIN for c in chunks[:-1])
    for c in chunks:                                  # each ends where a paragraph ends
        assert any(c.endswith(p) for p in paras)
    for p in paras:                                   # no paragraph is lost or cut
        assert any(p in c for c in chunks)


def test_each_chunk_opens_with_the_previous_chunks_last_sentence():
    chunks = ing.chunk_paragraphs([_para(i) for i in range(12)])
    for prev, nxt in zip(chunks, chunks[1:]):
        last = ing.split_sentences(prev)[-1]
        assert nxt.startswith(last)


def test_oversized_paragraph_splits_on_sentence_boundaries():
    big = " ".join(f"Sentence number {i} describes the rice export outlook." for i in range(80))
    chunks = ing.chunk_paragraphs([big])
    assert len(chunks) > 2
    assert all(len(c) <= ing.CHUNK_MAX for c in chunks)
    assert all(c.endswith(".") for c in chunks)


def test_tiny_tail_merges_into_previous_chunk():
    chunks = ing.chunk_paragraphs([_para(0), _para(1), _para(2), "Short tail."])
    assert chunks[-1].endswith("Short tail.")
    assert not any(c == "Short tail." for c in chunks)


def test_paragraphs_from_blank_lines_short_lines_and_hyphenation():
    long = "x" * 60
    page = (f"First paragraph line one {long}\nfirst paragraph ends here.\n\n"
            f"Second para with a hyphen- \nated word {long}\nand a short last line.\n"
            f"Heading\nThird paragraph {long}\ncontinues {long}\n")
    paras = ing.pages_to_paragraphs([page])
    assert paras[0].startswith("First paragraph line one")
    assert "hyphenated word" in paras[1]
    assert "Heading" in paras                         # short line closes a paragraph
    assert paras[-1].startswith("Third paragraph")


def test_running_headers_are_dropped():
    topics = ["wheat", "rice", "sugar", "palm oil", "beef", "barley"]
    pages = [f"COMMODITY MARKETS OUTLOOK | OCTOBER 2026\n{i + 20}\n"
             f"This page discusses {t} markets. " + f"{t} " * 15 for i, t in enumerate(topics)]
    text = " ".join(ing.pages_to_paragraphs(pages))
    assert "COMMODITY MARKETS OUTLOOK" not in text
    assert "This page discusses sugar markets." in text
    assert " 23 " not in f" {text} "                  # bare page number gone


def test_flattened_tables_and_contents_pages_are_flagged():
    assert ing.is_table_like(" ".join(["Production"] + [f"{i}.5" for i in range(30)]))
    assert ing.is_table_like("Contents ........ 1 Energy ........ 5 Food ........ 9")
    assert not ing.is_table_like(RICE_CHUNKS[0] * 3)


# ---------------------------------------------------------------- manifest + verify

def _write_manifest(tmp_path, rows):
    path = tmp_path / "m.csv"
    import csv
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ing.MANIFEST_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return path


def test_manifest_refuses_blank_licence(tmp_path):
    path = _write_manifest(tmp_path, [{**RICE_DOC, "license": ""}])
    with pytest.raises(ing.IngestError, match="blank licence"):
        ing.read_manifest(path)


def test_manifest_refuses_non_republishable_licence(tmp_path):
    path = _write_manifest(tmp_path, [{**RICE_DOC, "license": "All rights reserved"}])
    with pytest.raises(ing.IngestError, match="republishable"):
        ing.read_manifest(path)


def test_committed_manifest_is_valid_and_licensed():
    rows = ing.read_manifest()
    assert 15 <= len(rows) <= 30
    assert all(r["license"] for r in rows)


def test_ingest_exits_nonzero_and_leaves_db_alone_on_bad_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(ing, "MANIFEST", _write_manifest(tmp_path, [{**RICE_DOC, "license": ""}]))
    monkeypatch.setattr(ing, "DB_PATH", tmp_path / "never-created.db")
    monkeypatch.setattr(ing, "get_connection", lambda: pytest.fail("DB touched"))
    with pytest.raises(SystemExit) as exc:
        ing.main()
    assert exc.value.code == 1


def test_verify_document_checks_gain_report_number():
    pages = ["Report Number: AT2026-0001 " + "text " * 600]
    ing.verify_document(RICE_DOC, pages)
    with pytest.raises(ing.IngestError, match="report number"):
        ing.verify_document(RICE_DOC, ["Report Number: AT2026-9999 " + "text " * 600])


def test_verify_document_checks_cc_by_licence_text():
    with pytest.raises(ing.IngestError, match="licence"):
        ing.verify_document(OUTLOOK_DOC, ["no licence statement here " * 200])
    ing.verify_document(OUTLOOK_DOC, ["available under CC BY 3.0 IGO " * 100])


# ---------------------------------------------------------------- index + retrieval

def test_index_build_writes_sources_chunks_fts_and_tags(rag_db):
    assert rag_db.execute("SELECT count(*) FROM doc_source").fetchone()[0] == 2
    assert rag_db.execute("SELECT count(*) FROM doc_chunk").fetchone()[0] == 5
    assert rag_db.execute("SELECT count(*) FROM doc_chunk_fts").fetchone()[0] == 5
    tags = dict(rag_db.execute("SELECT text, commodity_ids FROM doc_chunk").fetchall())
    assert tags[RICE_CHUNKS[0]] == "rice"
    assert tags[RICE_CHUNKS[2]] == "rice"        # names no commodity: inherits doc tag
    assert tags[OUTLOOK_CHUNKS[0]] == "palm_oil"
    assert tags[OUTLOOK_CHUNKS[1]] == ""         # general, untagged
    rag_db.execute("INSERT INTO doc_chunk_fts(doc_chunk_fts) VALUES('integrity-check')")


def test_failed_rebuild_leaves_previous_index_intact(rag_db):
    with pytest.raises(Exception):
        ing.build_index(rag_db, [(RICE_DOC, ["new text"]), (RICE_DOC, ["duplicate id"])])
    assert rag_db.execute("SELECT count(*) FROM doc_chunk").fetchone()[0] == 5
    with pytest.raises(ing.IngestError, match="empty"):
        ing.build_index(rag_db, [])
    assert rag_db.execute("SELECT count(*) FROM doc_chunk").fetchone()[0] == 5


def test_keyword_retrieval_finds_the_right_passage(rag_db):
    r = ret.retrieve(rag_db, "What is the rice production forecast in Atlantis?")
    assert not r["abstained"]
    assert r["retrievers"] == ["keyword"]         # no stored vectors -> keyword only
    top = r["passages"][0]
    assert top["text"] == RICE_CHUNKS[0]
    assert top["source_id"] == RICE_DOC["source_id"] and top["license"] == GAIN_LICENSE
    assert top["found_by"] == ["keyword"]


def test_commodity_filter_limits_search_to_tagged_chunks(rag_db):
    r = ret.retrieve(rag_db, "Are palm oil prices expected to fall?", min_coverage=0)
    assert r["commodity_ids"] == ["palm_oil"]
    assert {p["source_id"] for p in r["passages"]} == {OUTLOOK_DOC["source_id"]}
    assert all("palm_oil" in p["commodity_ids"] for p in r["passages"])


def test_abstains_on_an_off_topic_question(rag_db):
    r = ret.retrieve(rag_db, "Who won the FIFA World Cup final?")
    assert r["abstained"] and r["passages"] == []
    assert r["reason"]


def test_missing_index_abstains_with_reason(db):
    conn = db.connect()
    r = ret.retrieve(conn, "rice exports?")
    conn.close()
    assert r["abstained"] and "not built" in r["reason"]


def test_hybrid_runs_and_fuses_when_vectors_are_stored(rag_db):
    import numpy as np

    class FakeEmbedder:                          # deterministic bag-of-words vectors
        vocab = ["rice", "palm", "fertilizer", "export", "price"]

        def embed_query(self, text):
            v = np.array([text.lower().count(w) for w in self.vocab], dtype=np.float32) + 0.01
            return v / np.linalg.norm(v)

    fe = FakeEmbedder()
    for cid, text in rag_db.execute("SELECT chunk_id, text FROM doc_chunk").fetchall():
        rag_db.execute("UPDATE doc_chunk SET embedding = ? WHERE chunk_id = ?",
                       (fe.embed_query(text).tobytes(), cid))
    r = ret.retrieve(rag_db, "Atlantis rice export duty", embedder=fe)
    assert r["retrievers"] == ["keyword", "vector"]
    assert r["passages"][0]["text"] == RICE_CHUNKS[1]
    assert set(r["passages"][0]["found_by"]) == {"keyword", "vector"}


# ---------------------------------------------------------------- RRF

def test_rrf_math():
    s = ret.rrf([["a", "b", "c"], ["c", "a"]], k=60)
    assert s["a"] == pytest.approx(1 / 61 + 1 / 62)
    assert s["b"] == pytest.approx(1 / 62)
    assert s["c"] == pytest.approx(1 / 63 + 1 / 61)
    assert sorted(s, key=s.get, reverse=True) == ["a", "c", "b"]


def test_rrf_default_k_is_60():
    assert ret.RRF_K == 60
    assert ret.rrf([["x"]])["x"] == pytest.approx(1 / 61)


# ---------------------------------------------------------------- commodity detection

@pytest.mark.parametrize("text, expected", [
    ("Basmati export prices", ["rice"]),
    ("What about corn and barley?", ["maize", "barley"]),
    ("The corner shop", []),
    ("lamb exports from Australia", ["mutton"]),
    ("a lambda function", []),
    ("crude palm oil levy", ["palm_oil"]),
    ("Brazilian chicken and sugar", ["poultry", "sugar"]),
    ("Maize (feed) in the UAE", ["maize"]),
])
def test_commodity_detection(text, expected):
    assert match_commodities(text, build_terms({"maize": "Maize (feed)"})) == expected


def test_detection_uses_dim_commodity_names(rag_db):
    assert ret.detect_commodities(rag_db, "sheep & goat meat imports") == ["mutton"]


# ---------------------------------------------------------------- verify_answer

PASSAGES = [
    {"text": RICE_CHUNKS[0]},      # S1: 4.2, 2026/27, 3
    {"text": RICE_CHUNKS[1]},      # S2: 1,350,000 and 20
    {"text": OUTLOOK_CHUNKS[1]},   # S3: 22
]


@pytest.fixture
def facts():
    return make_facts(risk=30.0, share=0.5, year=2024)


def test_accepts_a_fact_number_and_a_cited_passage_number(facts):
    text = ("QUTVIEW's computed figures put the corridor risk at 30.0/100. "
            "Atlantis rice production is forecast at 4.2 million metric tons in MY "
            "2026/27 [S1]. Exports are projected at 1,350,000 tons [S2].")
    # 30.0, 100 (facts) · 4.2, 2026, 27 (S1) · 1350000 (S2)
    assert ans.verify_answer(text, facts, PASSAGES) == 6


def test_accepts_citation_placed_after_the_full_stop(facts):
    assert ans.verify_answer("Production is forecast at 4.2 million tons. [S1]",
                             facts, PASSAGES) == 1


def test_commas_are_ignored_both_ways(facts):
    assert ans.verify_answer("Exports are projected at 1350000 tons [S2].", facts, PASSAGES)


def test_rejects_number_present_only_in_an_uncited_passage(facts):
    # 4.2 is in S1, but this sentence cites S2 only.
    with pytest.raises(ValueError, match=r"4\.2"):
        ans.verify_answer("Production is forecast at 4.2 million tons [S2].", facts, PASSAGES)
    # ...and a sentence that cites nothing cannot borrow S1 from its neighbour.
    with pytest.raises(ValueError, match=r"22"):
        ans.verify_answer("Rice output rose [S1]. Fertilizer rose 22 percent.",
                          facts, PASSAGES)


def test_rejects_number_in_no_source(facts):
    with pytest.raises(ValueError, match=r"9\.9"):
        ans.verify_answer("Production is forecast at 9.9 million tons [S1].", facts, PASSAGES)


def test_rejects_out_of_range_citation(facts):
    with pytest.raises(ValueError, match=r"\[S9\]"):
        ans.verify_answer("Exports are strong [S9].", facts, PASSAGES)


def test_rejects_answer_that_cites_nothing(facts):
    with pytest.raises(ValueError, match="cites no passage"):
        ans.verify_answer("Rice exports look healthy.", facts, PASSAGES)


def test_not_covered_reply_needs_no_citation(facts):
    assert ans.verify_answer(ans.NOT_COVERED, facts, PASSAGES) == 0


def test_citation_digits_are_not_treated_as_figures(facts):
    # [S3] contains a "3"; it must not be read as a figure needing a source.
    assert ans.verify_answer("Fertilizer prices rose [S3].", facts, PASSAGES) == 0


# ---------------------------------------------------------------- ask()

@pytest.fixture
def fake_llm(monkeypatch):
    calls = []

    def _install(text=None, exc=None):
        class _Messages:
            def create(self, **kw):
                calls.append(kw)
                if exc:
                    raise exc
                return SimpleNamespace(stop_reason="end_turn",
                                       content=[SimpleNamespace(type="text", text=text)])

        mod = ModuleType("anthropic")
        mod.Anthropic = lambda api_key=None: SimpleNamespace(messages=_Messages())
        monkeypatch.setitem(sys.modules, "anthropic", mod)
        monkeypatch.setattr(ans, "get_anthropic_key", lambda: "test-key")
        monkeypatch.setattr(ans, "get_brief_model", lambda: "fake-model")
        return calls
    return _install


Q = "What is the rice production forecast in Atlantis?"


def test_forced_offline_shows_sources_only(rag_db):
    text, mode, detail, passages = ans.ask(rag_db, Q, force_offline=True)
    assert mode == "sources" and "forced offline" in detail
    assert "retrieval: keyword" in detail
    assert passages and all(p["cited"] for p in passages)
    assert passages[0]["label"] == "S1"


def test_no_key_falls_back_with_honest_reason(rag_db, monkeypatch):
    monkeypatch.setattr(ans, "get_anthropic_key", lambda: None)
    _, mode, detail, _ = ans.ask(rag_db, Q)
    assert mode == "sources" and "no API key" in detail


def test_verified_llm_answer(rag_db, fake_llm):
    calls = fake_llm(text="Atlantis rice production is forecast at 4.2 million metric "
                          "tons in MY 2026/27 [S1].")
    text, mode, detail, passages = ans.ask(rag_db, Q)
    assert mode == "llm"
    assert "numbers traced" in detail and "retrieval: keyword" in detail
    assert [p["cited"] for p in passages][0] is True
    assert "[S1]" in calls[0]["messages"][0]["content"]
    assert "temperature" not in calls[0] and calls[0]["model"] == "fake-model"


def test_unverifiable_llm_answer_falls_back(rag_db, fake_llm):
    fake_llm(text="Atlantis rice production is forecast at 7.7 million tons [S1].")
    text, mode, detail, _ = ans.ask(rag_db, Q)
    assert mode == "sources" and "failed verification" in detail
    assert "7.7" not in text


def test_api_error_falls_back(rag_db, fake_llm):
    fake_llm(exc=RuntimeError("boom"))
    _, mode, detail, _ = ans.ask(rag_db, Q)
    assert mode == "sources" and "API error" in detail


def test_model_saying_not_covered_is_an_abstention(rag_db, fake_llm):
    fake_llm(text=ans.NOT_COVERED)
    _, mode, _, _ = ans.ask(rag_db, Q)
    assert mode == "abstain"


def test_off_topic_question_abstains_without_calling_the_model(rag_db, fake_llm):
    calls = fake_llm(text="should never be used")
    text, mode, _, passages = ans.ask(rag_db, "Who won the FIFA World Cup final?")
    assert mode == "abstain" and passages == [] and calls == []


def test_question_length_is_capped(rag_db):
    with pytest.raises(ValueError, match="longer than"):
        ans.ask(rag_db, "rice " * 100, force_offline=True)
    with pytest.raises(ValueError, match="empty"):
        ans.ask(rag_db, "   ", force_offline=True)


# ---------------------------------------------------------------- the hard constraint

SENTINEL = "Quokkaland poultry exports reached 987654 tonnes with zebrawood crates."


@pytest.fixture
def scored_with_corpus(db, score):
    """A scored poultry corridor plus a report index holding a sentinel passage."""
    db.add_flows("fact_imports", 2022, "poultry", {"Brazil": 600 * M, "USA": 250 * M})
    db.add_flows("fact_imports", 2023, "poultry", {"Brazil": 700 * M, "USA": 200 * M})
    db.add_prices("poultry", {f"{y}-{m:02d}": 2.0 + 0.01 * m
                              for y in (2022, 2023) for m in range(1, 13)})
    score()
    conn = db.connect()
    ing.build_index(conn, [({**RICE_DOC, "commodity_ids": "poultry"}, [SENTINEL])])
    yield conn
    conn.close()


def test_corridor_brief_facts_never_contain_passage_text(scored_with_corpus, monkeypatch):
    from brief.corridor_brief import _collect_fact_values, assemble_facts

    def harvested(facts):
        """The numbers verify_grounding would treat as allowed for these facts."""
        nums, periods, years = set(), set(), set()
        _collect_fact_values(facts, nums, periods, years)
        return nums

    conn = scored_with_corpus
    baseline = assemble_facts(conn, "poultry")
    assert 987654.0 not in harvested(baseline)
    assert "Quokkaland" not in json.dumps(baseline, default=str)

    seen = {}

    def capture(question, facts, passages):
        seen["facts"] = facts
        seen["passages"] = passages
        return "Exports reached 987654 tonnes [S1]."

    monkeypatch.setattr(ans, "call_llm", capture)
    monkeypatch.setattr(ans, "get_anthropic_key", lambda: "test-key")
    text, mode, _, _ = ans.ask(conn, "How much poultry did Quokkaland export?")
    assert mode == "llm"                                  # passage number, cited: OK
    assert seen["passages"][0]["text"] == SENTINEL        # passages went to the model...
    assert 987654.0 not in harvested(seen["facts"])       # ...not into the facts
    assert "Quokkaland" not in json.dumps(seen["facts"], default=str)
    assert SENTINEL not in json.dumps(seen["facts"], default=str)
    assert seen["facts"] == baseline                      # facts dict is exactly the brief's
    # and the brief's own grounding check still rejects the passage number
    from brief.corridor_brief import verify_grounding
    with pytest.raises(ValueError):
        verify_grounding("Exports reached 987654 tonnes.", seen["facts"])
