"""Tokenization, light stemming and glossary expansion shared by enrichment and retrieval."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

_WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset("""
a an the of for to in on at by with and or not no is are was were be been being do does did
what which who whom whose when where why how many much list show give me all any each every
get find tell please number count total than then this that these those it its from into per
there their have has had as i we you our your my can could would should between over under
""".split())


def stem(tok: str) -> str:
    """Tiny suffix stemmer: enough to match visits/visit, medicines/medicine, diagnosed/diagnosis-ish."""
    if len(tok) <= 3 or tok.isdigit():
        return tok
    for suf, rep in (("ies", "y"), ("sses", "ss"), ("ses", "s"), ("es", "e"), ("s", "")):
        if tok.endswith(suf) and not tok.endswith("ss") and len(tok) - len(suf) >= 3:
            tok = tok[: -len(suf)] + rep
            break
    for suf in ("ing", "ed"):
        if tok.endswith(suf) and len(tok) - len(suf) >= 4:
            return tok[: -len(suf)]
    return tok


def split_identifier(name: str) -> list[str]:
    """`dwc_visit_bp_pr` -> ['dwc','visit','bp','pr']; also splits camelCase."""
    name = re.sub(r"([a-z])([A-Z])", r"\1_\2", name)
    return [p for p in re.split(r"[^A-Za-z0-9]+", name.lower()) if p]


def tokenize(text: str, drop_stop: bool = True) -> list[str]:
    toks = _WORD.findall(text.lower().replace("_", " "))
    return [stem(t) for t in toks if not (drop_stop and t in STOPWORDS)]


class Glossary:
    """Business vocabulary: abbreviations and synonyms, loaded from YAML (data, not code).

    abbreviations: {bp: "blood pressure"}  - expanded inside identifiers
    synonyms:      {doctor: [physician, consulted_by]} - expanded inside questions
    definitions:   {"allopathy details": "diagnoses and medicines ..."} - business meaning of a
                   phrase; given to the model when a question uses it, and used in search
    """

    def __init__(self, abbreviations: dict[str, str] | None = None,
                 synonyms: dict[str, list[str]] | None = None,
                 definitions: dict[str, str] | None = None):
        self.definitions = {k.strip().lower(): " ".join(str(v).split())
                            for k, v in (definitions or {}).items() if v}
        self.abbreviations = {k.lower(): v for k, v in (abbreviations or {}).items()}
        self.synonyms: dict[str, list[str]] = {}
        for k, vals in (synonyms or {}).items():
            self.synonyms[stem(k.lower())] = [v.lower() for v in vals]

    @classmethod
    def load(cls, path: str | Path) -> "Glossary":
        p = Path(path)
        if not p.exists():
            return cls()
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return cls(data.get("abbreviations"), data.get("synonyms"), data.get("definitions"))

    def define(self, question: str) -> list[tuple[str, str]]:
        """Defined terms used in the question: every word of the term appears (stemmed)."""
        q = set(tokenize(question))
        return [(term, meaning) for term, meaning in self.definitions.items()
                if (words := tokenize(term)) and set(words) <= q]

    def humanize(self, identifier: str) -> str:
        parts = [self.abbreviations.get(p, p) for p in split_identifier(identifier)]
        return " ".join(parts)

    def expand_query(self, question: str, definitions: bool = True) -> list[str]:
        """Tokens of the question plus glossary synonyms and abbreviation expansions."""
        toks = tokenize(question)
        out = list(toks)
        raw = _WORD.findall(question.lower())
        for t in raw:
            if t in self.abbreviations:
                out += tokenize(self.abbreviations[t])
        # multi-word synonym keys ("blood pressure") are matched on the raw text
        low = question.lower()
        for key, vals in self.synonyms.items():
            if key in toks or (" " in key and key in low):
                for v in vals:
                    out += tokenize(v)
        for _, meaning in (self.define(question) if definitions else []):
            out += tokenize(meaning)
        return out
