"""Own-office request-target words and parameterized SQL fragments."""
from __future__ import annotations

from dataclasses import dataclass

from self_identity import self_sets


PROFESSION_TARGET_WORDS = {
    "薬剤師": ("薬剤師", "薬局", "調剤"),
    "看護師": ("看護師", "訪問看護", "ステーション"),
    "医師": ("医師", "先生", "クリニック"),
}


@dataclass(frozen=True)
class TargetWords:
    """Role/facility substrings and exact configured request-target spellings."""

    role_words: tuple[str, ...]
    exact_targets: tuple[str, ...]


@dataclass(frozen=True)
class TargetSQL:
    """A parenthesized SQL predicate and the parameters in textual order."""

    sql: str
    params: tuple[str, ...]


def own_target_words(sig_cfg, db) -> TargetWords:
    """Resolve target words for the configured/fetched professions.

    ``signals.request_targets`` keeps its existing exact-match meaning;
    profession words keep the existing substring-match meaning. The default
    pharmacist configuration therefore matches the former PHARM_TARGET_SQL.
    """
    _orgs, professions, exact = self_sets(sig_cfg, db)
    role = []
    for profession in professions:
        for word in PROFESSION_TARGET_WORDS.get(profession, (profession,)):
            if word and word not in role:
                role.append(word)
    exact_words = []
    for word in exact:
        if word and word not in exact_words:
            exact_words.append(word)
    return TargetWords(tuple(role), tuple(exact_words))


def target_text_matches(text, words: TargetWords) -> bool:
    """Python-side equivalent of ``target_sql`` for already-extracted text."""
    if not isinstance(text, str) or not text:
        return False
    return (any(word in text for word in words.role_words)
            or text in words.exact_targets)


def target_sql(column_sql: str, words: TargetWords) -> TargetSQL:
    """Build a parameterized target predicate; values never enter SQL text."""
    clauses = []
    params = []
    for word in words.role_words:
        clauses.append(f"{column_sql} LIKE ?")
        params.append(f"%{word}%")
    if words.exact_targets:
        marks = ",".join("?" for _ in words.exact_targets)
        clauses.append(f"{column_sql} IN ({marks})")
        params.extend(words.exact_targets)
    if not clauses:
        return TargetSQL("(0)", ())
    return TargetSQL("(" + " OR ".join(clauses) + ")", tuple(params))
