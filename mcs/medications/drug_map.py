"""Pinned private dictionaries and source-bound medication candidate annotations."""

from dataclasses import asdict, dataclass
from collections.abc import Mapping
from functools import cached_property
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from types import MappingProxyType
from typing import Literal, NotRequired, TypedDict

from clinical_medication_text import MedicationSurface, fold_surface, medication_surface
from mcs_queries import current_extract_pred, current_fact_pred
from mcs_requests import parse_command

SCHEMA = "mcs-drug-map/1"
SOURCE_SCHEMA = "mcs-drug-map/2"
RESOLVER_VERSION = "mcs-drug-ref/1"
KIND = "med_ref"
# Source product names, units and form metadata retain a bounded whole master.
MAX_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 20000
PROGRESS_KIND = "med_ref_progress"
ANNOTATION_PROGRESS_SQL = ("SELECT content FROM artifacts WHERE kind=? "
                           "ORDER BY artifact_id DESC LIMIT 1")
SCAN_BATCH = 100
MAX_ALIASES = 100
_GENERIC = {fold_surface(s) for s in ("薬", "処方薬", "内服薬", "降圧薬")}

@dataclass(frozen=True)
class Source:
    name: str
    url: str
    terms_checked_on: str
    approved_by: str
    as_of: str | None = None
    next_boundary_on: str | None = None


@dataclass(frozen=True)
class Product:
    medicine: str
    name: str
    unit: str
    form_code: str


@dataclass(frozen=True)
class Entry:
    id: str
    kind: Literal["ingredient", "class", "general_name", "product"]
    display: str
    aliases: tuple[str, ...] = ()
    products: tuple[Product, ...] = ()
    source_codes: tuple[str, ...] = ()


class Candidate(TypedDict):
    system: str
    code: str
    display: str
    kind: Literal["ingredient", "class", "general_name", "product"]
    method: str
    candidate: bool


class Ref(TypedDict):
    i: int
    name: str
    status: str
    cands: list[Candidate]


class Annotation(Ref):
    dict_id: str
    dict_sha256: str
    resolver_version: str
    source_kind: str


class Binding(TypedDict):
    source_artifact_id: int
    source_kind: str
    hash: str
    source_sha256: str


class DeriveResult(TypedDict):
    status: str
    done: int
    pids: list[int]
    # partial only: whether the cut walk moved its cursor (a resumable cut)
    progressed: NotRequired[bool]


def fold(text: str) -> str:
    """Reuse clinical surface folding, then fold dictionary spelling marks."""
    return re.sub(r"[・()\s]", "", fold_surface(text).translate(
        str.maketrans({c: "ー" for c in "‐‑‒–—―−-"})))


def split_surface(name: str) -> MedicationSurface:
    """Separate a trailing maker label, form and strength without fuzzy matching."""
    bare = re.sub(r"[「『][^「」『』]*[」』]$", "", name.strip())
    surface: MedicationSurface = medication_surface(fold(bare))
    if surface["form"] is None:
        extended = re.search(
            r"(ds|点眼|注|液)([0-9]+(?:\.[0-9]+)?(?:mg|μg|mcg|g|ml|%))?$",
            surface["surface"])
        if extended and extended.start() > 0:
            surface["base"] = surface["surface"][:extended.start()]
            surface["form"] = extended[1]
            surface["strength"] = extended[2]
    surface["base"] = fold(surface["base"])
    return surface


@dataclass(frozen=True)
class DrugMap:
    dict_id: str
    sha256: str
    source: Source
    aliases: Mapping[str, tuple[Entry, ...]]

    @property
    def approved(self) -> bool:
        return bool(self.source.approved_by)

    @cached_property
    def entries(self) -> Mapping[str, Entry]:
        """Each identity once (the last alias hit wins, as the former per-call scans did).

        Read-only and computed per instance; ``dataclasses.replace`` builds a fresh one.
        """
        return MappingProxyType({e.id: e for hits in self.aliases.values() for e in hits})

    def related_names(self, name: str, *, limit: int = 200) -> dict:
        """Expand exact official identities without erasing product strength or form."""
        if not valid_text(name) or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("drug_map_related_argument")
        ref = self.resolve(name)
        codes = {c["code"] for c in ref["cands"]}
        entries = {code: e for code, e in self.entries.items() if code in codes}
        names = sorted({a for e in entries.values() for a in e.aliases})
        products = {p.medicine: p for e in entries.values() for p in e.products}
        return {"status": ref["status"], "candidate_only": True,
                "approved": self.approved, "dictionary_sha256": self.sha256,
                "resolver_version": RESOLVER_VERSION, "identities": sorted(codes),
                "official_identity": bool(entries) and all(
                    e.kind in ("general_name", "product") for e in entries.values()),
                "names": names[:limit], "name_count": len(names),
                "products": [asdict(products[k]) for k in sorted(products)[:limit]],
                "product_count": len(products),
                "truncated": len(names) > limit or len(products) > limit,
                "metadata_available": bool(products)}

    def lookup(self, name: str) -> dict:
        """Explain an offline candidate lookup; approval never confirms a medication."""
        if not valid_text(name):
            raise ValueError("drug_map_lookup_name")
        ref = self.resolve(name)
        codes = {c["code"] for c in ref["cands"]}
        hits = self.aliases.get(fold(name), ())
        if not hits:
            hits = self.aliases.get(split_surface(name)["base"], ())
        return {**ref, "dictionary": {"id": self.dict_id, "sha256": self.sha256,
                    "resolver_version": RESOLVER_VERSION, "approved": self.approved,
                    "source": {"name": self.source.name, "url": self.source.url,
                               "terms_checked_on": self.source.terms_checked_on}},
                "surface": split_surface(name),
                "matched_aliases": sorted({alias for entry in hits if entry.id in codes
                                           for alias in entry.aliases}),
                "explanation": {"resolved": "辞書の一致候補。処方・成分の確定ではありません。",
                    "ambiguous": "複数の一致候補。用量・剤形等を確認してください。",
                    "generic": "総称のため個別薬剤を確定できません。",
                    "unresolved": "一致する候補はありません。類似名から推定しません。"}[ref["status"]]}

    def matching(self, needle: str) -> tuple[dict, set]:
        """Every entry whose folded alias or identifier contains needle, and the ids matched by identifier."""
        matches, id_matched, seen = {}, set(), set()
        for alias, entries in self.aliases.items():
            for entry in entries:
                if entry.id not in seen:
                    seen.add(entry.id)
                    if needle in fold(entry.id):
                        id_matched.add(entry.id)
                if entry.id in id_matched or needle in alias:
                    matches[entry.id] = entry
        return matches, id_matched

    def search(self, query: str, *, limit: int = 20) -> dict:
        """Search reference names/IDs by normalized substring, without resolution."""
        if (not valid_text(query) or not fold(query) or type(limit) is not int
                or not 0 <= limit <= 200):
            raise ValueError("drug_map_search_argument")
        needle = fold(query)
        matches, id_matched = self.matching(needle)
        items = []
        for code in sorted(matches)[:limit]:
            entry = matches[code]
            aliases = [alias for alias in entry.aliases if needle in fold(alias)]
            items.append({"id": entry.id, "display": entry.display, "kind": entry.kind,
                "matching_aliases": aliases[:limit], "matching_alias_count": len(aliases),
                "aliases_truncated": len(aliases) > limit,
                "matched_by": (["alias"] if aliases else [])
                              + (["id"] if code in id_matched else [])})
        return {"query": query, "normalized_query": needle,
                "candidate_only": True, "read_only": True,
                "dictionary": {"id": self.dict_id, "sha256": self.sha256,
                    "approved": self.approved, "source": {"name": self.source.name,
                        "url": self.source.url, "terms_checked_on": self.source.terms_checked_on}},
                "total": len(matches), "returned": len(items), "limit": limit,
                "truncated": len(matches) > len(items), "items": items,
                "explanation": "名称・別名・識別子の部分一致による参照検索です。処方や成分を特定せず、照合済み候補の付与・承認・設定変更は行いません。"}

    def diff(self, other: "DrugMap", *, limit: int = 50) -> dict:
        """Compare validated dictionary identities; never infer clinical equivalence."""
        if not isinstance(other, DrugMap) or type(limit) is not int or not 0 <= limit <= 200:
            raise ValueError("drug_map_diff_argument")
        before, after = self.entries, other.entries
        counts = {"added": 0, "removed": 0, "changed": 0, "display_changed": 0,
                  "kind_changed": 0, "aliases_changed": 0,
                  "new_ambiguous_aliases": 0, "expanded_ambiguous_aliases": 0}
        changes, collisions = [], []
        for code in sorted(before.keys() | after.keys()):
            old, new = before.get(code), after.get(code)
            fields = ([field for field in ("display", "kind", "aliases")
                       if getattr(old, field) != getattr(new, field)]
                      if old is not None and new is not None else [])
            if old is not None and new is not None and not fields:
                continue
            change = "added" if old is None else "removed" if new is None else "changed"
            counts[change] += 1
            for field in fields:
                counts[field + "_changed"] += 1
            if len(changes) < limit:
                changes.append({"id": code, "change": change, "fields": fields,
                    "before": ({"display": old.display, "kind": old.kind,
                                "aliases": list(old.aliases)} if old else None),
                    "after": ({"display": new.display, "kind": new.kind,
                               "aliases": list(new.aliases)} if new else None)})
        for alias in sorted(other.aliases):
            old = {entry.id for entry in self.aliases.get(alias, ())}
            new = {entry.id for entry in other.aliases[alias]}
            if len(new) < 2 or not new - old:
                continue
            change = "new" if len(old) < 2 else "expanded"
            counts[change + "_ambiguous_aliases"] += 1
            if len(collisions) < limit:
                collisions.append({"alias": alias, "change": change,
                    "before_count": len(old), "after_count": len(new),
                    "added_count": len(new - old), "removed_count": len(old - new),
                    "before_candidates": sorted(old)[:limit],
                    "after_candidates": sorted(new)[:limit],
                    "candidates_truncated": max(len(old), len(new)) > limit})
        changed_count = sum(counts[key] for key in ("added", "removed", "changed"))
        collision_count = counts["new_ambiguous_aliases"] + counts["expanded_ambiguous_aliases"]
        return {"before": {"id": self.dict_id, "sha256": self.sha256,
                           "approved": self.approved},
                "after": {"id": other.dict_id, "sha256": other.sha256,
                          "approved": other.approved},
                "counts": counts, "changes": changes, "collisions": collisions,
                "limit": limit,
                "truncated": {"changes": changed_count > len(changes),
                              "collisions": collision_count > len(collisions)},
                "explanation": "辞書の識別子・名称・別名の差分です。臨床的な同等性や成分の一致を示さず、承認・設定変更は行いません。"}

    def resolve(self, name: str, i: int = 0) -> Ref:
        """Return identity candidates; official product/general names are exact-only."""
        folded = fold(name)
        hits = self.aliases.get(folded, ())
        method = "alias"
        if not hits:
            hits = tuple(entry for entry in self.aliases.get(split_surface(name)["base"], ())
                         if entry.kind in ("ingredient", "class"))
            method = "stem"
        generic = folded in _GENERIC
        status = ("generic" if generic else "ambiguous" if len(hits) > 1
                  else "generic" if hits and hits[0].kind == "class"
                  else "resolved" if hits else "unresolved")
        cands: list[Candidate] = [{"system": "local", "code": entry.id,
                  "display": entry.display, "kind": entry.kind,
                  "method": method, "candidate": True} for entry in hits
                 if not generic or entry.kind == "class"]
        return {"i": i, "name": name, "status": status, "cands": cands}


def valid_text(value) -> bool:
    """A bounded, nonempty dictionary-manifest text value."""
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 512


def _source_identity(entry) -> bool:
    """Keep explicit official identities opaque; no code prefix implies an ingredient."""
    codes, rows = entry.get("codes"), entry.get("source_codes")
    if (not isinstance(codes, dict) or not isinstance(rows, list)
            or not 1 <= len(rows) <= MAX_ENTRIES
            or any(not isinstance(row, dict) or set(row) != {
                "medicine", "drug_price", "general_name"} for row in rows)):
        return False
    for row in rows:
        if (not isinstance(row["medicine"], str)
                or not re.fullmatch(r"[0-9]{1,9}", row["medicine"])
                or int(row["medicine"]) == 0
                or any(value is not None and (not isinstance(value, str)
                    or not re.fullmatch(r"[A-Za-z0-9]{1,12}", value))
                    for value in (row["drug_price"], row["general_name"]))):
            return False
    if entry["kind"] == "general_name":
        code = codes.get("general_name")
        return (set(codes) == {"general_name"} and isinstance(code, str)
                and re.fullmatch(r"[A-Za-z0-9]{12}", code) is not None
                and any(c != "0" for c in code)
                and entry["id"] == f"mhlw:general:{code}"
                and all(row["general_name"] == code for row in rows))
    code = codes.get("medicine")
    return (entry["kind"] == "product" and set(codes) == {"medicine"}
            and isinstance(code, str) and entry["id"] == f"mhlw:medicine:{code}"
            and len(rows) == 1 and rows[0]["medicine"] == code)


# (path, pin, dev, ino, size, mtime_ns, ctime_ns) -> immutable DrugMap; ctime changes on any rewrite.
_LOADED: list = [None, None]


def load(path: str | Path, *, expected_sha256: str) -> DrugMap | None:
    """Load only an explicit absolute, owner-private regular file with a SHA pin.

    Missing files are unavailable. Invalid, oversized, shared or unpinned files
    raise ValueError. No default path, environment lookup or service is used.
    The last parsed file is reused while its pin and file identity are unchanged.
    An unapproved dictionary may be resolved in isolation but derive refuses
    production application unless its caller explicitly selects synthetic mode.
    """
    path = Path(path)
    if not path.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("drug_map_path_or_pin")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("drug_map_file") from exc
    try:
        try:
            # Keep FD ownership here even if wrapping the stream fails.
            with os.fdopen(fd, "rb", closefd=False) as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_size > MAX_BYTES):
                    raise ValueError("drug_map_private_or_size")
                identity = (str(path), expected_sha256, info.st_dev, info.st_ino, info.st_size,
                       info.st_mtime_ns, info.st_ctime_ns)
                if _LOADED[0] == identity:
                    return _LOADED[1]
                raw = stream.read(MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        raise ValueError("drug_map_file") from exc
    if len(raw) > MAX_BYTES:
        raise ValueError("drug_map_size")
    sha = hashlib.sha256(raw).hexdigest()
    if sha != expected_sha256:
        raise ValueError("drug_map_sha256")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("drug_map_json") from exc
    if not isinstance(document, dict) or document.get("schema") not in (SCHEMA, SOURCE_SCHEMA):
        raise ValueError("drug_map_schema")
    source = document.get("source")
    entries = document.get("entries")
    if (not valid_text(document.get("dict_id")) or not isinstance(source, dict)
            or not all(valid_text(source.get(k)) for k in
                       ("name", "url", "terms_checked_on"))
            or ("approved_by" in source and not valid_text(source["approved_by"]))
            or not isinstance(entries, list) or len(entries) > MAX_ENTRIES):
        raise ValueError("drug_map_provenance_or_entries")
    try:
        terms_day = date.fromisoformat(source["terms_checked_on"])
    except ValueError as exc:
        raise ValueError("drug_map_terms_date") from exc
    as_of, next_boundary = source.get("as_of"), source.get("next_boundary_on")
    if ("as_of" in source) != ("next_boundary_on" in source):
        raise ValueError("drug_map_source_dates")
    if "as_of" in source:
        try:
            as_of_day = date.fromisoformat(as_of)
            if as_of_day.isoformat() != as_of or as_of_day < terms_day:
                raise ValueError("as_of")
            if next_boundary is not None:
                boundary_day = date.fromisoformat(next_boundary)
                if boundary_day.isoformat() != next_boundary or boundary_day <= as_of_day:
                    raise ValueError("next_boundary_on")
        except (TypeError, ValueError) as exc:
            raise ValueError("drug_map_source_dates") from exc
    aliases = {}
    ids = set()
    for entry in entries:
        if (not isinstance(entry, dict)
                or not valid_text(entry.get("id")) or entry["id"] in ids
                or entry.get("kind") not in (("ingredient", "class") if document["schema"] == SCHEMA
                                            else ("general_name", "product"))
                or not valid_text(entry.get("display"))
                or not isinstance(entry.get("aliases"), list)
                or len(entry["aliases"]) > MAX_ALIASES
                or not all(valid_text(a) for a in entry["aliases"])
                or not isinstance(entry.get("codes"), dict)
                or not all(k in (("yj", "ssk") if document["schema"] == SCHEMA
                                 else ("medicine", "general_name")) and valid_text(v)
                           for k, v in entry["codes"].items())
                or not isinstance(entry.get("forms"), list)
                or not all(valid_text(f) for f in entry["forms"])
                or len(entry["forms"]) > MAX_ALIASES):
            raise ValueError("drug_map_entry")
        if document["schema"] == SOURCE_SCHEMA and not _source_identity(entry):
            raise ValueError("drug_map_source_identity")
        products = entry.get("products", [])
        if (not isinstance(products, list) or len(products) > MAX_ENTRIES
                or any(not isinstance(p, dict) or set(p) != {"medicine", "name", "unit", "form_code"}
                       or not all(isinstance(v, str) and len(v) <= 200
                                  and not any(ord(c) < 32 for c in v) for v in p.values())
                       or not re.fullmatch(r"[0-9]{1,9}", p["medicine"])
                       or not valid_text(p["name"]) or not re.fullmatch(r"[0-9]", p["form_code"])
                       for p in products)
                or len({p["medicine"] for p in products}) != len(products)
                or (products and (document["schema"] != SOURCE_SCHEMA
                    or {p["medicine"] for p in products}
                    != {r["medicine"] for r in entry["source_codes"]}))):
            raise ValueError("drug_map_product_metadata")
        ids.add(entry["id"])
        # /1 ingredient/class identities remain unchanged. /2 uses explicit
        # official product/general-name identity, never inferred ingredients.
        candidate = Entry(entry["id"], entry["kind"], entry["display"],
                          tuple(sorted(set([entry["display"], *entry["aliases"]]))),
                          tuple(Product(**p) for p in products),
                          tuple(r["medicine"] for r in entry.get("source_codes", []))
                          if document["schema"] == SOURCE_SCHEMA else ())
        for alias in {fold(a) for a in [entry["display"], *entry["aliases"]]}:
            if not alias:
                raise ValueError("drug_map_empty_alias")
            aliases.setdefault(alias, []).append(candidate)
    provenance = Source(source["name"], source["url"], source["terms_checked_on"],
                        source.get("approved_by", ""), as_of, next_boundary)
    loaded = DrugMap(document["dict_id"], sha, provenance,
                     MappingProxyType({key: tuple(values)
                                       for key, values in aliases.items()}))
    _LOADED[:] = [identity, loaded]
    return loaded


def _source(db: sqlite3.Connection, mid: int):
    """Select the current published fact generation, with rule-only fallback."""
    return db.execute(f"""
        SELECT a.artifact_id, a.kind, a.content, m.content_hash, m.project_id
        FROM artifacts a JOIN messages m ON m.message_id=a.message_id
        WHERE a.message_id=? AND a.kind IN
          ('semantic_facts_v4','canonical_projection','extract_llm','extract_v1')
          {current_extract_pred()}
          AND (a.kind='extract_v1' OR (1=1 {current_fact_pred()}))
          AND COALESCE(json_extract(a.content,'$._error'),0)=0
        ORDER BY CASE a.kind WHEN 'semantic_facts_v4' THEN 0
          WHEN 'canonical_projection' THEN 1 WHEN 'extract_llm' THEN 2
          ELSE 3 END, a.artifact_id DESC LIMIT 1
    """, (mid,)).fetchone()


def config_error(value) -> str | None:
    """Validate config ``drug_map`` ({path, sha256}); None when well-formed."""
    if not isinstance(value, dict) or set(value) != {"path", "sha256"}:
        return "must contain only path and sha256"
    if not isinstance(value["path"], str) or not os.path.isabs(value["path"]):
        return "path must be absolute"
    if not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"]):
        return "sha256 must be a pinned lowercase SHA256"
    return None


def configured(cfg) -> tuple["DrugMap | None", str | None]:
    """The config-pinned dictionary: (map, None); (None, None) when unset;
    (None, "invalid_config"|"invalid_dictionary"|"missing_dictionary")."""
    setting = (cfg or {}).get("drug_map") if isinstance(cfg, dict) else None
    if setting is None:
        return None, None
    if config_error(setting) is not None:
        return None, "invalid_config"
    try:
        dictionary = load(setting["path"], expected_sha256=setting["sha256"])
    except ValueError:
        return None, "invalid_dictionary"
    # A configured file that vanished is an error, never "unconfigured".
    return (dictionary, None) if dictionary is not None else (None, "missing_dictionary")


def active_dictionary(db: sqlite3.Connection, cfg) -> tuple["DrugMap | None", str]:
    """The configured dictionary only while it is the DB's active derive
    generation — so a chat search never answers from a dictionary whose
    candidates the posts do not carry. State: active/unconfigured/
    inactive/invalid."""
    dictionary, error = configured(cfg)
    if error:
        return None, "invalid"
    if dictionary is None:
        return None, "unconfigured"
    if not dictionary.approved:
        return None, "inactive"
    progress = read_annotation_progress(db)
    if (not progress or progress.get("invalid") or progress.get("dictionary")
            != [dictionary.dict_id, dictionary.sha256, False, RESOLVER_VERSION]):
        return None, "inactive"
    return dictionary, "active"


def _source_meta(source) -> Binding:
    return {"source_artifact_id": source[0], "source_kind": source[1],
            "hash": source[3],
            "source_sha256": hashlib.sha256(source[2].encode()).hexdigest()}


def _source_meds(source) -> list[tuple[int, str]]:
    """Index and name of each named medication in a current source; ValueError on bad shape."""
    try:
        document = json.loads(source[2])
    except (TypeError, RecursionError) as error:
        raise ValueError("source_json") from error
    if not isinstance(document, dict):
        raise ValueError("source_shape")
    meds = document.get("medications" if source[1] == "extract_v1" else "meds", [])
    if not isinstance(meds, list):
        raise ValueError("medications_shape")
    return [(i, med["name"]) for i, med in enumerate(meds)
            if isinstance(med, dict) and valid_text(med.get("name"))]


def current_refs(db: sqlite3.Connection, mid: int) -> list[Annotation]:
    """Read only exact current-source annotations from the DB, never a dictionary."""
    return current_refs_with_progress(db, mid, read_annotation_progress(db))


def current_refs_with_progress(db: sqlite3.Connection, mid: int, progress: dict | None) -> list[Annotation]:
    """Reuse dictionary progress only within the caller's fixed snapshot."""
    if progress is not None and progress.get("dictionary") is None:
        return []
    source = _source(db, mid)
    if source is None:
        return []
    binding = _source_meta(source)
    row = db.execute(
        "SELECT content,meta FROM artifacts WHERE kind=? AND message_id=? "
        "AND (project_id IS NULL OR project_id=?) "
        "ORDER BY artifact_id DESC LIMIT 1", (KIND, mid, source[4])).fetchone()
    if row is None:
        return []
    try:
        content, meta = json.loads(row[0]), json.loads(row[1])
    except (ValueError, TypeError, RecursionError):
        return []
    if (not isinstance(content, dict) or not isinstance(meta, dict)
            or any(meta.get(k) != v for k, v in binding.items())
            or meta.get("resolver_version") != RESOLVER_VERSION
            or not valid_text(meta.get("dict_id"))
            or not isinstance(meta.get("dict_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", meta["dict_sha256"])
            or (progress is not None and progress.get("dictionary") !=
                [meta.get("dict_id"), meta.get("dict_sha256"), False, RESOLVER_VERSION])
            or meta.get("synthetic") is not False
            or not isinstance(meta.get("source"), dict)
            or not valid_text(meta["source"].get("approved_by"))
            or not isinstance(content.get("refs"), list)):
        return []
    try:
        # Readers and derivation share the same source-name contract. A
        # matching corrupt annotation must not bypass the derivation checks.
        meds = dict(_source_meds(source))
    except ValueError:
        return []
    refs = []
    for ref in content["refs"]:
        if (not isinstance(ref, dict) or type(ref.get("i")) is not int
                or ref["i"] not in meds
                or ref.get("name") != meds[ref["i"]]
                or ref.get("status") not in
                ("resolved", "ambiguous", "unresolved", "generic")
                or not isinstance(ref.get("cands"), list)):
            continue
        cands = ref["cands"]
        if not all(isinstance(c, dict) and c.get("system") == "local"
                   and valid_text(c.get("code")) and valid_text(c.get("display"))
                   and c.get("kind") in ("ingredient", "class", "general_name", "product")
                   and c.get("method") in ("alias", "stem")
                   and c.get("candidate") is True for c in cands):
            continue
        status = ref["status"]
        if ((status == "resolved" and
             (len(cands) != 1 or cands[0]["kind"] not in ("ingredient", "general_name", "product")))
                or (status == "ambiguous" and len(cands) < 2)
                or (status == "unresolved" and cands)
                or (status == "generic" and
                    any(c["kind"] != "class" for c in cands))):
            continue
        refs.append({**ref, "dict_id": meta["dict_id"],
                     "dict_sha256": meta["dict_sha256"],
                     "resolver_version": meta["resolver_version"],
                     "source_kind": source[1]})
    return refs


def parse_annotation_progress(raw) -> dict:
    """Validate a stored dictionary generation and cursor without reading state."""
    try:
        progress = parse_command(raw)
    except (ValueError, TypeError, RecursionError):
        return {"invalid": True}
    if not isinstance(progress, dict) or set(progress) != {"dictionary", "cursor"}:
        return {"invalid": True}
    cursor, generation = progress["cursor"], progress["dictionary"]
    if type(cursor) is not int or not 0 <= cursor <= 2**63 - 1:
        return {"invalid": True}
    if generation is not None and (
            not isinstance(generation, list) or len(generation) != 4
            or not valid_text(generation[0]) or not isinstance(generation[1], str)
            or not re.fullmatch(r"[0-9a-f]{64}", generation[1])
            or type(generation[2]) is not bool or generation[3] != RESOLVER_VERSION):
        return {"invalid": True}
    return progress


def read_annotation_progress(db: sqlite3.Connection) -> dict | None:
    row = db.execute(ANNOTATION_PROGRESS_SQL, (PROGRESS_KIND,)).fetchone()
    return None if row is None else parse_annotation_progress(row[0])


def generation_signature(db: sqlite3.Connection) -> str:
    """Stable active dictionary currency for rollup caches; cursor is excluded."""
    progress = read_annotation_progress(db)
    generation = ("legacy" if progress is None else "invalid" if progress.get("invalid")
                  else progress["dictionary"])
    return hashlib.sha256(json.dumps(generation, sort_keys=True).encode()).hexdigest()


def _save_progress(db: sqlite3.Connection, progress: dict) -> None:
    # One metadata-only artifact uses the existing durable storage mechanism.
    row = db.execute("SELECT artifact_id FROM artifacts WHERE kind=? "
                     "ORDER BY artifact_id DESC LIMIT 1", (PROGRESS_KIND,)).fetchone()
    payload = json.dumps(progress, sort_keys=True)
    if row:
        db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?",
                   (payload, row[0]))
    else:
        db.execute("INSERT INTO artifacts(kind,content,meta,created_at) VALUES(?,?,'{}',?)",
                   (PROGRESS_KIND, payload, time.time()))


def resume_cursor(progress: dict | None, generation) -> int:
    """Message id after which derive resumes; 0 starts a new cycle over every message."""
    progress = progress or {}
    if progress.get("dictionary") != generation:
        return 0
    cursor = progress.get("cursor", 0)
    return cursor if type(cursor) is int and cursor >= 0 else 0


def derive(ledger, dictionary: DrugMap | None, *,
           deadline: float | None = None, synthetic: bool = False) -> DeriveResult:
    """Resume a bounded source walk; commit each annotation with its cursor.

    Completed cycles start again to catch changes at earlier message IDs.
    Source bindings hide changed originals immediately; dictionary generation
    changes hide old references even while their bounded cleanup is unfinished.
    A cut walk reports ``progressed``: False means it examined no message.
    """
    usable = dictionary is not None and (dictionary.approved or synthetic)
    generation = [dictionary.dict_id, dictionary.sha256, synthetic, RESOLVER_VERSION] if usable else None
    provenance = asdict(dictionary.source) if dictionary is not None else {}
    if dictionary is not None and dictionary.source.as_of is None:
        # Preserve legacy annotation bytes and avoid a metadata-only rewrite.
        provenance.pop("as_of")
        provenance.pop("next_boundary_on")
    progress = read_annotation_progress(ledger.db)
    if progress is None and not usable and not ledger.db.execute(
            "SELECT 1 FROM artifacts WHERE kind=? LIMIT 1", (KIND,)).fetchone():
        return {"status": "unavailable", "done": 0, "pids": []}
    progress = progress or {}
    done, pids, cut = 0, set(), False
    if progress.get("dictionary") != generation:
        pids.update(r[0] for r in ledger.db.execute(
            "SELECT DISTINCT project_id FROM artifacts WHERE kind=? "
            "AND project_id IS NOT NULL", (KIND,)))
    cursor = resume_cursor(progress, generation)
    progress = {"dictionary": generation, "cursor": cursor}
    start = cursor
    with ledger.db:
        _save_progress(ledger.db, progress)
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            cut = True
            break
        rows = ledger.db.execute(("""
            SELECT message_id,project_id FROM messages WHERE message_id>?
            UNION """ if usable else "") + """SELECT message_id,project_id
            FROM artifacts WHERE kind=? AND message_id>?
            ORDER BY message_id LIMIT ?
        """, ((cursor, KIND, cursor, SCAN_BATCH) if usable else
              (KIND, cursor, SCAN_BATCH))).fetchall()
        if not rows:
            progress["cursor"] = 0
            with ledger.db:
                _save_progress(ledger.db, progress)
            break
        for mid, pid in rows:
            if deadline is not None and time.monotonic() >= deadline:
                cut = True
                break
            source = _source(ledger.db, mid) if usable else None
            content = meta = None
            if source is not None and dictionary is not None:
                try:
                    content = {"refs": [dictionary.resolve(name, i)
                                        for i, name in _source_meds(source)]}
                    meta = {**_source_meta(source), "dict_id": dictionary.dict_id,
                        "dict_sha256": dictionary.sha256,
                        "resolver_version": RESOLVER_VERSION,
                        "source": provenance, "synthetic": synthetic}
                    pid = source[4]
                except (ValueError, TypeError, AttributeError, RecursionError):
                    content = meta = None
            old = ledger.db.execute(
                "SELECT content,meta FROM artifacts WHERE kind=? AND message_id=?",
                (KIND, mid)).fetchall()
            encoded = json.dumps(content, ensure_ascii=False) if content else None
            encoded_meta = json.dumps(meta, ensure_ascii=False) if meta else None
            changed = not ((not old and content is None) or
                           (len(old) == 1 and tuple(old[0]) == (encoded, encoded_meta)))
            progress["cursor"] = mid
            if changed:
                with ledger.db:
                    ledger.db.execute("DELETE FROM artifacts WHERE kind=? AND message_id=?",
                                      (KIND, mid))
                    if content is not None:
                        ledger.artifact_add_tx(KIND, encoded, project_id=pid,
                                               message_id=mid, meta=meta)
                    _save_progress(ledger.db, progress)
            cursor = mid
            if changed:
                done += 1
                if pid is not None:
                    pids.add(pid)
        if cut:
            break
    if cut:
        # unchanged rows commit nothing (each commit is an fsync under
        # synchronous=FULL); the cursor is only a resume hint, saved here
        with ledger.db:
            _save_progress(ledger.db, progress)
    if usable and cut:
        return {"status": "partial", "done": done, "pids": sorted(pids),
                "progressed": progress["cursor"] != start}
    return {"status": "unavailable" if not usable else "ok",
            "done": done, "pids": sorted(pids)}


def candidate_note(ref: Annotation | None) -> str:
    """Human candidate wording: ambiguous references never expose ingredient names."""
    if not ref:
        return ""
    status = ref.get("status")
    # an unmatched or ambiguous name says so plainly — never reads as an
    # ingredient called 不明
    label = {"ambiguous": "複数あり", "generic": "総称・個別薬剤は特定不可",
             "unresolved": "一致なし"}.get(status)
    if status == "resolved":
        cands = ref.get("cands", [])
        if (len(cands) != 1 or cands[0].get("kind") not in ("ingredient", "general_name", "product")
                or cands[0].get("candidate") is not True):
            return ""
        label = cands[0]["display"]
    if not label:
        return ""
    kinds = {c.get("kind") for c in ref.get("cands", [])}
    prefix = ("辞書候補" if status != "resolved"
              else "製品候補" if kinds == {"product"} else "一般名処方候補" if kinds == {"general_name"}
              else "薬剤候補" if kinds & {"product", "general_name"} else "成分候補")
    # ［］ so the note never nests round brackets inside a med line's （）
    return (f"{prefix}: {label}［未確認・辞書 {ref['dict_id']}@"
            f"{ref['dict_sha256'][:8]}］")


IMPACT_TRANSITIONS = ("unchanged", "newly_matched", "lost_match", "became_ambiguous",
                      "disambiguated", "candidates_changed")


def _transition(old: Ref, new: Ref) -> str:
    codes = ({c["code"] for c in old["cands"]}, {c["code"] for c in new["cands"]})
    if old["status"] == new["status"] and codes[0] == codes[1]:
        return "unchanged"
    if new["status"] == "unresolved":
        return "lost_match"
    if old["status"] == "unresolved":
        return "newly_matched"
    if (old["status"], new["status"]) == ("resolved", "ambiguous"):
        return "became_ambiguous"
    if (old["status"], new["status"]) == ("ambiguous", "resolved"):
        return "disambiguated"
    # Same status with other codes, or any change to/from a generic class.
    return "candidates_changed"


def impact(db: sqlite3.Connection, before: DrugMap, after: DrugMap, *,
           limit: int = 50) -> dict:
    """Re-match current-source medication names with two dictionaries; names-only aggregate."""
    if (not isinstance(before, DrugMap) or not isinstance(after, DrugMap)
            or type(limit) is not int or not 0 <= limit <= 200):
        raise ValueError("drug_map_impact_argument")
    messages = {"evaluated": 0, "unevaluated_no_extraction": 0, "unevaluated_malformed": 0}
    counts = dict.fromkeys(IMPACT_TRANSITIONS, 0)
    names = {key: set() for key in IMPACT_TRANSITIONS}
    resolved, groups = {}, {}
    for (mid,) in db.execute("SELECT message_id FROM messages ORDER BY message_id").fetchall():
        source = _source(db, mid)
        if source is None:
            messages["unevaluated_no_extraction"] += 1
            continue
        try:
            meds = _source_meds(source)
        except ValueError:
            messages["unevaluated_malformed"] += 1
            continue
        messages["evaluated"] += 1
        for _i, name in meds:
            if name not in resolved:
                old, new = before.resolve(name), after.resolve(name)
                resolved[name] = (_transition(old, new), old["status"], len(old["cands"]),
                                  new["status"], len(new["cands"]))
            key = resolved[name]
            counts[key[0]] += 1
            names[key[0]].add(fold(name))
            group = (fold(name), *key)
            groups[group] = groups.get(group, 0) + 1
    changed = sorted(((count, group) for group, count in groups.items()
                      if group[1] != "unchanged"), key=lambda row: (-row[0], row[1]))
    examples = [{"name": name, "transition": transition, "mentions": count,
                 "before": {"status": old_status, "candidate_count": old_count},
                 "after": {"status": new_status, "candidate_count": new_count}}
                for count, (name, transition, old_status, old_count, new_status, new_count)
                in changed[:limit]]
    return {"before": {"id": before.dict_id, "sha256": before.sha256,
                       "approved": before.approved},
            "after": {"id": after.dict_id, "sha256": after.sha256,
                      "approved": after.approved},
            "messages": messages, "mentions": sum(counts.values()), "counts": counts,
            "names": {key: len(value) for key, value in names.items()},
            "examples": examples, "limit": limit,
            "truncated": {"examples": len(changed) > len(examples)},
            "read_only": True, "candidate_only": True,
            "explanation": "更新前後の辞書で、公開スナップショットの現行抽出にある薬剤名を照合し直した件数です。"
                           "辞書照合結果の変化であり、診療上の問題件数ではありません。"
                           "DB・辞書・設定は変更していません。"}


def compare_surfaces(observed: str, reference: str, *, observed_unit=None,
                     reference_unit=None) -> dict:
    """Flag explicit spelling-level differences, never dose or ingredient equivalence."""
    if (not valid_text(observed) or not valid_text(reference)
            or any(v is not None and not valid_text(v) for v in (observed_unit, reference_unit))):
        raise ValueError("drug_surface_argument")
    left, right = split_surface(observed), split_surface(reference)
    differences, missing = [], []
    for field in ("strength", "form"):
        a, b = left[field], right[field]
        if a is None or b is None:
            missing.append(field)
        elif a != b:
            differences.append(field + "_difference")
    if observed_unit is None or reference_unit is None:
        missing.append("unit")
    elif fold(observed_unit) != fold(reference_unit):
        differences.append("unit_difference")
    return {"status": "review" if differences else "unknown" if missing else "no_difference_observed",
            "reasons": differences, "missing": missing, "observed": left, "reference": right,
            "observed_unit": observed_unit, "reference_unit": reference_unit,
            "candidate_only": True, "equivalence_confirmed": False}
