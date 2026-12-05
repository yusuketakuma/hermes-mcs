"""Own-office request-target words and parameterized SQL fragments."""
from __future__ import annotations

from dataclasses import dataclass

import self_identity
from message_observations import get_message_metadata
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
    # An empty profession list suppresses pharmacist-authored response
    # evidence, but historically it did not suppress the target vocabulary
    # itself. Keep that backward-compatible default here.
    for profession in professions or ("薬剤師",):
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


_UNSET = object()


def _mention_hit(metadata, self_id, own_user_ids, station_ids) -> bool | None:
    if metadata["mentions"] is None:
        return None
    users = set(own_user_ids or ())
    if self_id is not None:
        users.add(self_id)
    if not users and not station_ids:
        return None
    return any((m["type"] == "user" and m["id"] in users)
               or (m["type"] == "station" and m["id"] in station_ids)
               for m in metadata["mentions"])


def addressed_to_us(db, message_id, *, request_to=None, sig_cfg=None,
                    metadata=None, self_id=_UNSET, own_user_ids=None,
                    station_ids=None) -> bool | None:
    """Whether a post is addressed to the user or their own office.

    ``request_to=None`` means there is no extracted target text to use.
    The result is ``True`` when either the MCS mention metadata or that text
    matches, ``False`` only when the usable evidence is negative, and ``None``
    when a decisive mention observation or own-office identity is missing.
    Keyword-only preloaded values keep callers that scan many rows from
    repeating identity and metadata reads.
    """
    if metadata is None:
        metadata = get_message_metadata(db, message_id)
    if self_id is _UNSET:
        self_id = self_identity.self_sender_id(db)
    if own_user_ids is None:
        own_user_ids = self_identity.own_sender_ids(db)
    if station_ids is None:
        station_ids = self_identity.own_station_ids(db)
    mention = _mention_hit(metadata, self_id, own_user_ids, station_ids)
    if mention is True:
        return True
    target = None
    if request_to is not None:
        target = target_text_matches(
            request_to, own_target_words(sig_cfg, db))
        if target is True:
            return True
    if mention is None:
        return None
    return False
