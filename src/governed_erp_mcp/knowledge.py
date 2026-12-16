"""Governed policy knowledge: knowledge/*.md with YAML frontmatter, searched with BM25.

Each doc starts with frontmatter:

    ---
    id: POL-AP-002
    title: Approval thresholds
    owner: finance-policy
    review_by: 2027-03-31
    source: Finance Policy Manual, chapter 3 (sample policy for this demo)
    rules:                       # optional, machine-readable
      ap.controller_threshold_usd: 5000
      ap.human_approval_required: true
    ---

search() returns cited chunks with owner and review date and warns when a
returned doc is past its review date or when two docs set the same rule to
different values. check() is the full report behind `apctl knowledge check`,
including drift between doc rules and the values the server enforces.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError

# Doc rule keys that the server also enforces, mapped to registry controls.
ENFORCED_RULES = {
    "ap.price_tolerance_pct": "price_tolerance_pct",
    "ap.controller_threshold_usd": "controller_threshold_usd",
}

_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "we",
        "our",
        "you",
        "your",
        "do",
        "does",
        "not",
        "no",
        "can",
        "may",
        "must",
        "should",
        "what",
        "when",
        "which",
        "who",
        "how",
        "any",
        "all",
    ]
)
_TOKEN = re.compile(r"[a-z0-9]+")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3})")
_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


def tokenize(text: str) -> list[str]:
    text = _THOUSANDS.sub("", text.lower())
    tokens = []
    for tok in _TOKEN.findall(text):
        if tok in _STOPWORDS:
            continue
        if len(tok) > 4 and tok.endswith("ies"):
            tok = tok[:-3] + "y"
        elif len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
            tok = tok[:-1]
        tokens.append(tok)
    return tokens


class DocMeta(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    review_by: date
    source: str = Field(min_length=1)
    rules: dict[str, Any] = Field(default_factory=dict)


class PolicyDoc(BaseModel):
    meta: DocMeta
    path: Path
    body: str

    def stale(self, today: date) -> bool:
        return today > self.meta.review_by


class Chunk(BaseModel):
    doc_id: str
    section: str
    text: str


class Conflict(BaseModel):
    rule: str
    values: dict[str, Any]  # doc_id -> value

    def describe(self, enforced: dict[str, Any] | None = None) -> str:
        parts = ", ".join(f"{doc} says {fmt_value(value)}" for doc, value in sorted(self.values.items()))
        text = f"Conflict on {self.rule}: {parts}."
        if enforced and self.rule in enforced:
            text += f" The server enforces {fmt_value(enforced[self.rule])}."
        return text


def _split_frontmatter(text: str) -> tuple[str, str] | None:
    text = text.lstrip("\ufeff")  # a byte order mark some editors add
    if not text.startswith("---"):
        return None
    lines = text.splitlines()
    if lines[0].strip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[1:i]), "\n".join(lines[i + 1 :])
    return None


def _sections(body: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, text) sections. Text before the first heading is 'Overview'."""
    sections: list[tuple[str, list[str]]] = [("Overview", [])]
    for line in body.splitlines():
        match = _HEADING.match(line)
        if match:
            sections.append((match.group(2).strip(), []))
        else:
            sections[-1][1].append(line)
    out = []
    for heading, lines in sections:
        text = "\n".join(lines).strip()
        if text:
            out.append((heading, text))
    return out


def fmt_value(value: Any) -> str:
    """5000.0 -> '5000', 2.5 -> '2.5', True -> 'True'."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _same_value(a: Any, b: Any) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()


class KnowledgeBase:
    def __init__(self, docs_dir: Path, *, today: date, enforced: dict[str, Any] | None = None) -> None:
        self.docs_dir = Path(docs_dir)
        self.today = today
        self.enforced = enforced or {}
        self.docs: dict[str, PolicyDoc] = {}
        self.problems: list[str] = []
        self.chunks: list[Chunk] = []
        self._load()
        self._index()

    # ---- loading ---------------------------------------------------------------------

    def _load(self) -> None:
        if not self.docs_dir.is_dir():
            self.problems.append(f"Knowledge folder not found: {self.docs_dir}")
            return
        for path in sorted(self.docs_dir.glob("*.md")):
            parts = _split_frontmatter(path.read_text(encoding="utf-8"))
            if parts is None:
                self.problems.append(f"{path.name}: no YAML frontmatter")
                continue
            front, body = parts
            try:
                raw = yaml.safe_load(front) or {}
                meta = DocMeta.model_validate(raw)
            except (yaml.YAMLError, ValidationError) as exc:
                detail = (
                    "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
                    if isinstance(exc, ValidationError)
                    else str(exc)
                )
                self.problems.append(f"{path.name}: invalid frontmatter ({detail})")
                continue
            if meta.id in self.docs:
                self.problems.append(f"{path.name}: duplicate doc id {meta.id}")
                continue
            self.docs[meta.id] = PolicyDoc(meta=meta, path=path, body=body)

    def _index(self) -> None:
        for doc in self.docs.values():
            for heading, text in _sections(doc.body):
                self.chunks.append(Chunk(doc_id=doc.meta.id, section=heading, text=text))
        self._tokens = [tokenize(f"{self.docs[c.doc_id].meta.title} {c.section} {c.text}") for c in self.chunks]
        self._tf = [Counter(tokens) for tokens in self._tokens]
        self._avgdl = (sum(len(t) for t in self._tokens) / len(self._tokens)) if self._tokens else 0.0
        df: Counter[str] = Counter()
        for tokens in self._tokens:
            df.update(set(tokens))
        n = len(self._tokens)
        self._idf = {term: math.log((n - count + 0.5) / (count + 0.5) + 1.0) for term, count in df.items()}

    # ---- governance checks ---------------------------------------------------------------

    def stale_docs(self) -> list[PolicyDoc]:
        return [doc for doc in self.docs.values() if doc.stale(self.today)]

    def conflicts(self) -> list[Conflict]:
        by_rule: dict[str, dict[str, Any]] = {}
        for doc in self.docs.values():
            for rule, value in doc.meta.rules.items():
                by_rule.setdefault(rule, {})[doc.meta.id] = value
        out = []
        for rule, values in sorted(by_rule.items()):
            distinct: list[Any] = []
            for value in values.values():
                if not any(_same_value(value, seen) for seen in distinct):
                    distinct.append(value)
            if len(distinct) > 1:
                out.append(Conflict(rule=rule, values=values))
        return out

    def drift(self) -> list[str]:
        """Current (not stale) docs whose rules disagree with what the server enforces."""
        out = []
        for doc in self.docs.values():
            if doc.stale(self.today):
                continue
            for rule, value in doc.meta.rules.items():
                if rule in self.enforced and not _same_value(value, self.enforced[rule]):
                    out.append(
                        f"{doc.meta.id} sets {rule} = {fmt_value(value)} but the server enforces "
                        f"{fmt_value(self.enforced[rule])}"
                    )
        return out

    def check(self) -> dict[str, Any]:
        stale = self.stale_docs()
        conflicts = self.conflicts()
        drift = self.drift()
        return {
            "today": self.today.isoformat(),
            "docs": [
                {
                    "id": doc.meta.id,
                    "title": doc.meta.title,
                    "owner": doc.meta.owner,
                    "review_by": doc.meta.review_by.isoformat(),
                    "stale": doc.stale(self.today),
                    "rules": doc.meta.rules,
                    "file": doc.path.name,
                }
                for doc in sorted(self.docs.values(), key=lambda d: d.meta.id)
            ],
            "problems": list(self.problems),
            "stale": [doc.meta.id for doc in stale],
            "conflicts": [c.describe(self.enforced) for c in conflicts],
            "drift": drift,
            "ok": not (self.problems or stale or conflicts or drift),
        }

    # ---- search ------------------------------------------------------------------------

    def _score(self, query_tokens: list[str], i: int) -> float:
        k1, b = 1.5, 0.75
        tf = self._tf[i]
        dl = len(self._tokens[i])
        score = 0.0
        for term in query_tokens:
            freq = tf.get(term, 0)
            if not freq:
                continue
            denom = freq + k1 * (1 - b + b * dl / (self._avgdl or 1.0))
            score += self._idf.get(term, 0.0) * freq * (k1 + 1) / denom
        return score

    def search(self, query: str, top_k: int = 3) -> dict[str, Any]:
        top_k = max(1, min(int(top_k), 10))
        query_tokens = tokenize(query)
        scored = sorted(
            ((self._score(query_tokens, i), i) for i in range(len(self.chunks))),
            key=lambda pair: (-pair[0], pair[1]),
        )
        results = []
        for score, i in scored[:top_k]:
            if score <= 0:
                break
            chunk = self.chunks[i]
            meta = self.docs[chunk.doc_id].meta
            results.append(
                {
                    "citation": f"{meta.id} § {chunk.section}",
                    "doc_id": meta.id,
                    "title": meta.title,
                    "section": chunk.section,
                    "text": chunk.text,
                    "owner": meta.owner,
                    "review_by": meta.review_by.isoformat(),
                    "source": meta.source,
                    "stale": self.docs[chunk.doc_id].stale(self.today),
                    "score": round(score, 3),
                }
            )

        warnings = []
        returned = {r["doc_id"] for r in results}
        for doc_id in sorted(returned):
            doc = self.docs[doc_id]
            if doc.stale(self.today):
                warnings.append(
                    f"{doc_id} ({doc.meta.title}) is past its review date {doc.meta.review_by.isoformat()}. "
                    f"Do not rely on it; {doc.meta.owner} owns the update."
                )
        for conflict in self.conflicts():
            if returned & conflict.values.keys():
                warnings.append(conflict.describe(self.enforced))
        if not results:
            warnings.append("No policy text matched this query. Ask finance-policy before relying on memory.")
        return {"query": query, "results": results, "warnings": warnings, "as_of": self.today.isoformat()}
