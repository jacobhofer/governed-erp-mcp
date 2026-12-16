"""Text normalization used for matching vendors, invoice numbers and line descriptions."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from difflib import SequenceMatcher
from typing import TypeVar

_WS = re.compile(r"\s+")
_TOKEN = re.compile(r"[a-z0-9]+")

# Words that say nothing about which vendor this is.
_NAME_NOISE = frozenset(
    {"the", "and", "co", "company", "inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "plc"}
)


def normalize_invoice_number(value: str) -> str:
    """Invoice numbers compare ignoring case and spaces: 'tjs - 88412' == 'TJS-88412'."""
    return _WS.sub("", value or "").upper()


def name_tokens(name: str) -> set[str]:
    return {t for t in _TOKEN.findall((name or "").lower()) if t not in _NAME_NOISE}


def name_similarity(a: str, b: str) -> float:
    """Share of the shorter name's significant tokens found in the other, 0..1."""
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return 0.0
    overlap = len(ta & tb) / min(len(ta), len(tb))
    ratio = SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio()
    return max(overlap, ratio if ratio >= 0.9 else 0.0)


def _name_key(name: str) -> set[str]:
    """Significant name words with plurals folded, so 'Supplies' and 'Supply' are the same word."""
    key = set()
    for token in name_tokens(name):
        if len(token) > 4 and token.endswith("ies"):
            token = token[:-3] + "y"
        elif len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
            token = token[:-1]
        key.add(token)
    return key


def same_vendor_name(invoice_name: str, record_name: str) -> bool:
    """The same name apart from case, punctuation, plurals and words like Inc or Co.

    'QUILLFEATHER OFFICE SUPPLY CO.' is the same as 'Quillfeather Office Supply'.
    'Quilfeather Office Supply' is not: one letter off is how look-alike invoices work.
    """
    key = _name_key(invoice_name)
    return bool(key) and key == _name_key(record_name)


def vendor_name_matches(invoice_name: str, record_name: str) -> bool:
    """Stricter than name_similarity: is this invoice plausibly from this vendor record?

    'Quillfeather Office Supply Co.' matches 'Quillfeather Office Supply'.
    'Office Supply Partners' does not, even though two of its three words overlap.
    """
    ta, tb = name_tokens(invoice_name), name_tokens(record_name)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    overlap = len(ta & tb) / max(len(ta), len(tb))
    ratio = SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio()
    return overlap >= 0.75 or ratio >= 0.85


def description_similarity(a: str, b: str) -> float:
    a_norm = " ".join(_TOKEN.findall((a or "").lower()))
    b_norm = " ".join(_TOKEN.findall((b or "").lower()))
    if not a_norm or not b_norm:
        return 0.0
    ta, tb = set(a_norm.split()), set(b_norm.split())
    jaccard = len(ta & tb) / len(ta | tb)
    return max(jaccard, SequenceMatcher(None, a_norm, b_norm).ratio())


def normalize_item_id(value: str | None) -> str:
    return re.sub(r"[\s_-]+", "", (value or "")).upper()


T = TypeVar("T")


def rank_by_name(
    query: str,
    items: Iterable[T],
    name_of: Callable[[T], str],
    id_of: Callable[[T], str],
    min_score: float = 0.5,
) -> list[tuple[float, T]]:
    """Rank items whose name looks like query. An exact ID match scores 1.0."""
    q = (query or "").strip()
    scored: list[tuple[float, T]] = []
    for item in items:
        if q and id_of(item).upper() == q.upper():
            scored.append((1.0, item))
            continue
        score = name_similarity(q, name_of(item))
        if score >= min_score:
            scored.append((round(score, 3), item))
    scored.sort(key=lambda pair: (-pair[0], id_of(pair[1])))
    return scored
