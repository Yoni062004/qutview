"""Commodity keyword matching shared by chunk tagging (ingest) and question
detection (answer). One matcher, so a chunk tagged "rice" at ingest is found
by a question that says "basmati".

Terms = each dim_commodity name (parenthetical stripped: "Maize (feed)" ->
"maize") plus the hand-written ALIASES below. Matching is whole-word and
case-insensitive, so "corn" never fires on "corner" and "lamb" never on
"lambda". Deliberately simple and inspectable: a keyword list, not a model.
"""
import re
from functools import lru_cache

# Plain-English synonyms seen in USDA / World Bank prose. Keep these
# conservative: a too-broad alias (e.g. "oil" for palm_oil) would tag half
# the corpus and make the commodity filter useless.
ALIASES: dict[str, list[str]] = {
    "wheat": ["wheat", "durum"],
    "rice": ["rice", "paddy", "basmati"],
    "palm_oil": ["palm oil", "crude palm oil", "cpo", "palm kernel oil"],
    "sugar": ["sugar", "sugarcane", "sugar cane", "raw sugar", "white sugar"],
    "poultry": ["poultry", "chicken", "broiler", "broilers"],
    "maize": ["maize", "corn"],
    "sunflower_oil": ["sunflower oil", "sunflowerseed oil", "sunflower", "sunseed"],
    "beef": ["beef", "cattle", "bovine"],
    "soybean_meal": ["soybean meal", "soymeal", "soy meal", "soybean", "soybeans"],
    "dairy": ["dairy", "milk powder", "whole milk powder", "skim milk powder", "milk"],
    "barley": ["barley"],
    "lentils": ["lentil", "lentils", "pulses"],
    "mutton": ["mutton", "lamb", "sheep", "sheepmeat", "goat", "goat meat"],
}


def _clean_name(name: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", name).strip().lower()


def build_terms(commodity_names: dict[str, str] | None = None) -> dict[str, list[str]]:
    """{commodity_id: [terms]} from dim_commodity names + ALIASES. Names of
    commodities without an ALIASES entry still match by their own name."""
    terms = {cid: list(words) for cid, words in ALIASES.items()}
    for cid, name in (commodity_names or {}).items():
        clean = _clean_name(name)
        if clean and clean not in terms.setdefault(cid, []):
            terms[cid].append(clean)
    return terms


def load_terms(conn) -> dict[str, list[str]]:
    """Terms for every commodity in dim_commodity (falls back to ALIASES alone
    when the table is missing, e.g. a bare test DB)."""
    try:
        rows = conn.execute("SELECT commodity_id, name FROM dim_commodity").fetchall()
    except Exception:  # noqa: BLE001 — no dim table: aliases still work
        rows = []
    return build_terms(dict(rows))


@lru_cache(maxsize=None)
def _pattern(term: str) -> re.Pattern:
    # whole words; internal spaces match any run of whitespace (PDF line wraps)
    body = r"\s+".join(re.escape(w) for w in term.split())
    return re.compile(rf"(?<![A-Za-z]){body}(?![A-Za-z])", re.IGNORECASE)


def match_commodities(text: str, terms: dict[str, list[str]]) -> list[str]:
    """Commodity ids mentioned in text, ordered by first mention."""
    first: dict[str, int] = {}
    for cid, words in terms.items():
        for w in words:
            m = _pattern(w).search(text)
            if m and (cid not in first or m.start() < first[cid]):
                first[cid] = m.start()
    return sorted(first, key=first.get)
