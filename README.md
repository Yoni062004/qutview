# QUTVIEW — Sovereign Food-Corridor Risk Intelligence (Prototype)

Early-warning risk intelligence for the UAE's strategic food import corridors.
Tracks thirteen commodities (wheat, rice, sugar, palm oil, sunflower oil,
poultry, beef, sheep & goat meat, dairy, maize, soybean meal, barley, lentils)
spanning every essential category — cereals, oils, sugar, protein, dairy,
pulses, and the complete animal-feed complex (energy grain, protein meal, and
barley) — scores each import corridor for concentration and volatility risk, and
produces baseline 6-month price forecasts with honestly backtested error rates.

**Stack:** Python 3.11 · SQLite (star schema) · pandas · statsmodels (SARIMAX) · Streamlit + Plotly

**Public data sources:** UN Comtrade (UAE import flows by origin), World Bank
Pink Sheet (monthly commodity prices). Ingest scripts fail loudly: if a
source can't be refreshed, existing data is left untouched and the step exits
non-zero (`refresh_all.py` then reports the run as incomplete). Sample data is
never written over live data — use `--sample` for an offline demo, and the
dashboard's LIVE / SAMPLE provenance badge shows which you are looking at.

**Out-of-the-box sample prices (intentional).** The repo ships with a populated
`data/qutview.db`, so a clone runs on real data immediately. If you instead
build a database from scratch (e.g. delete `data/qutview.db` and run
`init_db.py`) and the World Bank Pink Sheet download is unavailable,
`worldbank_prices.py` fills the **empty** price table with clearly labelled
sample prices (provenance `sample`, shown as SAMPLE on the dashboard) so the
app is runnable. This only ever happens when the price table is empty: it
never overwrites real prices, and once any prices exist a failed download
keeps them and exits non-zero. Import flows have no such fallback — run
`comtrade_imports.py --sample` for an offline demo database.

## Quick start

```powershell
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run the pipeline — one command does all of it, including the
#    Power BI CSV export (or run the steps individually, in this order)
python scripts/refresh_all.py        # or double-click refresh_all.bat

python src/db/init_db.py
python src/ingest/comtrade_imports.py           # add --sample to skip the API
python src/ingest/worldbank_prices.py           # add --sample to skip the download
python src/ingest/comtrade_mirror_monthly.py    # monthly mirror flows (needs API key)
python src/ingest/comtrade_mirror_annual.py     # annual mirror flows for years the UAE
                                                # hasn't published yet (needs API key)
python src/ingest/faostat_production.py         # UAE domestic production (FAOSTAT bulk)
python src/features/risk_indicators.py
python src/features/risk_indicators_monthly.py
python src/features/dependency_ratios.py
python src/models/forecast.py

# 4. Launch the dashboard
streamlit run app/dashboard.py

# 5. (Optional) Export CSVs for the Power BI report
python scripts/export_powerbi.py     # then follow docs/powerbi_guide.md

# 6. (Optional) Generated corridor brief in the terminal — LLM-written if
#    ANTHROPIC_API_KEY is set in .env, deterministic template otherwise.
#    Also shown on the dashboard for the selected commodity.
python src/brief/corridor_brief.py wheat        # add --facts to audit numbers
```

**How the brief stays grounded.** Figures are computed deterministically in assemble_facts() before the model runs; the LLM rephrases a prepared narrative rather than deriving numbers. A grounding check then verifies every figure against the source data as a second layer, and any brief that fails falls back to a deterministic template. The check is a strong filter, not a
proof: periods must match exactly, years to within one of a fact year, and
decimals to rounding precision, but an invented whole number can occasionally
match an unrelated fact by coincidence (documented in
`tests/test_grounding.py`).

Refreshing later: `python scripts/refresh_all.py` re-pulls all sources and
re-exports the Power BI CSVs; then open [docs/QUTVIEW.pbix](docs/QUTVIEW.pbix)
and hit **Home → Refresh** — the report reads the CSVs live, so that one click
is the only manual step (Power BI Desktop has no unattended refresh).

## Ask QUTVIEW — answers from cited reports

A dashboard section (after the corridor brief) that answers free-text
questions — *"What changed in Indonesia's palm oil export levy?"* — from a
small library of public reports, citing the passage behind every claim.

```powershell
python src/rag/ingest_docs.py                     # build the report index (cache-first)
python src/rag/answer.py "What is Pakistan's rice export forecast?"   # add --offline for passages only
python scripts/eval_retrieval.py                  # retrieval eval (no API calls)
```

**Corpus** ([data/rag_sources.csv](data/rag_sources.csv)): 15 USDA FAS GAIN
attaché reports (U.S. Government works, public domain) and the two latest World
Bank Commodity Markets Outlooks (April and October 2026, CC BY 3.0 IGO). Each
URL was verified against the PDF's own text (GAIN report number, World Bank
licence line) and the ingest re-checks this on every run. The database is
public, so a manifest row with a blank or non-republishable licence is refused,
and only chunk text + metadata are stored — PDFs stay in the gitignored
`data/rag_cache/`.

**How it works.** `ingest_docs.py` cuts each report into paragraph-aligned
~800–1,200-character chunks (one-sentence overlap), drops flattened tables,
tags chunks with the commodities they name, and builds an SQLite FTS5 keyword
index. `retrieve.py` ranks chunks with BM25 (filtered to the commodity a
question names) and abstains when the best passages share too little of the
question's key words. `answer.py` gives Claude QUTVIEW's computed figures for
the named commodity plus numbered passages `[S1]..[Sn]`, then **verifies** the
answer: every number in a sentence must appear verbatim in a passage cited in
*that* sentence, or trace to the computed figures under the corridor brief's
existing tolerances; every `[S#]` must exist. A failed check, missing key or
API error shows the passages instead, with the reason on the caption (e.g.
`sources only — no API key`). Retrieved text never enters the corridor brief's
fact dict, so the brief's grounding check is unchanged; RAG is not wired into
the brief.

**Retrieval evaluation** (`scripts/eval_retrieval.py`, 27 answerable + 3
off-topic questions in [tests/rag_eval/questions.csv](tests/rag_eval/questions.csv),
committed before any retrieval code existed; zero API calls):

| mode | recall@5 | MRR@10 | off-topic abstained | answerable wrongly abstained |
|---|---|---|---|---|
| keyword (BM25) | 1.00 | 0.95 | 2/3 | 1/27 |
| hybrid (BM25 + bge-small vectors, RRF k=60) | 1.00 | 0.96 | 2/3 | 1/27 |

**Decision: keyword-only ships.** The bar, fixed before the first run, was
recall@5 +0.10 with MRR not lower; hybrid gained +0.00 recall and +0.01 MRR
(two questions moved up one or two ranks). That does not justify ~80 MB of
ONNX runtime + model on Streamlit Cloud, so `fastembed` is **not** in
requirements.txt and no vectors are stored; `embed_search` and RRF stay in
the code and switch on automatically if vectors are ever ingested.

Read these numbers modestly: 27 questions, each aimed at one report, scored at
the *source* level (did a passage from the right report make the top 5?), not
whether the passage contains the answer. The misses are informative: the one
wrongly abstained question (q14, "Australian lamb and mutton") fails because
Porter stemming does not merge "Australian" with "Australia", and one of three
off-topic questions (sourdough bread) is not caught lexically because
"bread", "bake" and "home" occur in wheat reports — there the model's
"not covered" rule is the guard.

Known limits (small corpus, annual-report lag, PDF table extraction errors,
lexical abstention) are in the honesty ledger of the architecture document.

## Project structure

```
├── app/dashboard.py               # Streamlit dashboard (risk cards, origins, forecasts, monthly monitor)
├── src/
│   ├── common.py                  # shared constants, DB helpers, commodity registry
│   ├── db/init_db.py              # SQLite star schema (dim/fact tables)
│   ├── ingest/
│   │   ├── comtrade_imports.py            # UAE annual import flows by origin (UN Comtrade)
│   │   ├── comtrade_mirror_monthly.py     # monthly flows via mirror statistics (origin-reported)
│   │   ├── comtrade_mirror_annual.py      # annual mirror flows extending past the last UAE-published year
│   │   ├── faostat_production.py          # UAE domestic production (FAOSTAT bulk file)
│   │   └── worldbank_prices.py            # monthly prices (World Bank Pink Sheet)
│   ├── features/
│   │   ├── risk_indicators.py             # annual HHI, dependency, volatility → composite risk
│   │   ├── risk_indicators_monthly.py     # rolling 12-month risk series from mirror flows
│   │   └── dependency_ratios.py           # import dependency vs domestic production
│   ├── brief/corridor_brief.py    # fact assembler + LLM/template corridor intelligence brief
│   ├── rag/                       # Ask QUTVIEW: report ingest, BM25 retrieval, cited + verified answers
│   └── models/forecast.py         # SARIMAX forecasts + backtested MAPE
└── data/qutview.db                # generated — not committed
```

## Risk methodology (v1)

Per commodity-year: **composite risk (0–100)** =
50% × origin-concentration HHI + 30% × top-origin import share + 20% × normalized
price volatility (stdev of monthly returns, capped at 10%). Forecasts are a
SARIMAX(1,1,1)(1,0,1,12) baseline; the dashboard reports the model's real
6-month holdout MAPE rather than claiming accuracy.

**Monthly corridor monitor (v2):** the UAE stopped publishing monthly customs
data to Comtrade after 2019, so monthly flows are reconstructed from *mirror
statistics* — each top origin's own reported exports to the UAE (FOB,
origin-reported). The same composite formula runs over a rolling 12-month
window, giving a risk series that reacts to corridor shifts within months.
Each commodity's mirror coverage is cross-checked against UAE-reported annual
imports and shown in the dashboard (51%–137%; wheat is lowest because Russia
stopped publishing trade data in 2022). Levels read higher than the annual
model because only top corridors are tracked — the series is for direction
and shift detection, not absolute comparison.

**Import dependency (v2):** imports / (imports + UAE domestic production),
by weight, using FAOSTAT production data. Most staples are 100% imported;
maize (~97%), poultry (~91%) and beef (~82%) have partial domestic cushions.
The dashboard shows an *exposure-adjusted risk* (corridor risk × import
dependency) alongside the raw corridor score. Approximations disclosed:
re-exports are not netted out, and HS import headings map only roughly to
FAO production items.

## Running the tests

```powershell
pip install -r requirements.txt -r requirements-dev.txt   # test deps are dev-only
pytest                                                    # ~15 s, fully offline
pytest --cov=src --cov-report=term                        # with coverage
python scripts/ci_check_dashboard.py                      # headless dashboard render
```

The suite never calls a live API and never reads the committed
`data/qutview.db`: each test builds a small synthetic SQLite database from the
production schema. It covers the risk model (HHI, composite weighting,
volatility cap), the 75% mirror coverage gate, the reporting-lag ($0-drop)
guard, alert thresholds and the materiality floor, the LLM grounding check and
its template fallback, ingest fallback behaviour, and the PDF export.

Tests marked **xfail** are known problems the suite found and deliberately
leaves failing until they are fixed; each one states the bug in its `reason`.
`pytest -rx` lists them. They are strict: once the bug is fixed the test passes,
pytest reports it, and the marker must be removed.

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the tests and
the dashboard render on every push and pull request to `master`. Because
`master` auto-deploys to Streamlit Cloud, a red CI run means "do not trust the
live app until fixed".

## Power BI report

A three-page Power BI report ([docs/QUTVIEW.pbix](docs/QUTVIEW.pbix)) built over the same
data as the Streamlit dashboard, via `scripts/export_powerbi.py` CSVs. Same CVD-safe
palette ([docs/qutview_theme.json](docs/qutview_theme.json)); build steps in
[docs/powerbi_guide.md](docs/powerbi_guide.md).

**Risk Overview** — corridor risk ranked, with import-dependency and exposure-adjusted
risk, and a data-freshness card:

![Risk Overview](docs/screenshots/1_risk_overview.png)

**Monthly Corridor Monitor** — origin-level monthly flows (mirror statistics) and the
rolling 12-month composite risk series, with the mirror-coverage caveat on-canvas:

![Monthly Corridor Monitor](docs/screenshots/2_monthly_corridor_monitor.png)

**Prices & Forecasts** — sliced per commodity (wheat shown: note the 2022 supply-shock
spike), 6-month SARIMAX forecast with 90% interval and the backtested MAPE:

![Prices & Forecasts](docs/screenshots/3_prices_forecasts.png)

## Roadmap

- [x] Phase 0–1: schema + ingestion (this repo)
- [x] Phase 2: corridor risk indicators
- [x] Phase 3: baseline forecasting with backtesting
- [x] Phase 4a: Streamlit dashboard
- [x] Registered UN Comtrade API key (authenticated endpoint, no preview rate caps)
- [x] Monthly granularity via mirror statistics + rolling 12-month risk series
- [x] Import-dependency ratios (FAOSTAT production data) + exposure-adjusted risk
- [x] Phase 4b: Power BI report over the same SQLite database
- [x] Animal-feed tranche 1: soybean meal (HS 2304) added — with maize, the
      protein+energy feed-dependency pair (UAE imports 90%+ of feed)
- [x] Sheep & goat meat (mutton, HS 0204) added — a $435M red-meat corridor,
      Australia-dominant with a Horn-of-Africa mix (Kenya, Ethiopia, India).
      Pink-Sheet-native ("Lamb" series, $/kg — no new adapter). The one
      **partial-dependency** commodity (~51%): the UAE produces ~63 kt/yr
      (predominantly goat), so it isn't 100% import-dependent like the grains.
      Live sheep (HS 0104) parked — no clean monthly price (only AUD regional
      live-export series).
- [x] Dairy (milk powder, HS 0402) added — the UAE's #1 food import (~$1B/yr).
      Priced from the FAO Dairy Price Index (an index, 2014-16=100, labelled as
      such — not $/kg); ~100% import-dependent on powder (UAE produces fresh
      milk but essentially no powder)
- [x] Barley (HS 1003) added — completes the animal-feed complex (maize +
      soybean meal + barley). The World Bank dropped its Pink Sheet barley
      series in Aug 2020, but the IMF PCPS series (USD/mt, FRED `PBARLUSDM`,
      confirmed current) replaces it — a real price, no FX or index needed.
      Gated to 2023 (~42% mirror coverage, like wheat); ~100% import-dependent.
      No monthly mirror monitor (those origins report HS 1003 to the UAE
      annually, not monthly) — disclosed as a data gap.
- [x] Lentils (HS 0713.40) added — the pulses corridor ($324M in 2023,
      Canada-dominant, ~100% import-dependent). Priced from the US PPI for Dry
      Peas & Lentils (FRED `WPU0113012`, an index 2015=100, labelled as such —
      lentils are a core component; peas a reasonable proxy). Extends to
      mirror-derived 2025 (86% coverage).
- [ ] Chickpeas (HS 0713.20): **parked on price** — a material corridor
      (~$116M) but the Dry Peas & Lentils index does not cover chickpeas, and
      the only chickpea-specific monthly source is StatCan in CAD (FX). Buildable
      if a clean chickpea price series appears — no proxy until then.
- [ ] Harden `comtrade_imports.py` retry to cover DNS/connection errors, not
      only HTTP 429/5xx (self-recovers on retry today, but a transient DNS
      blip aborts the whole run)
- [ ] AIS shipping-lane signals, satellite crop indices
