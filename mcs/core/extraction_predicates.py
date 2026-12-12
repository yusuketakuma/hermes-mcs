"""現行の抽出・QC・投影・事実の成果物を選ぶ共有 SQL 述語を所有する。"""
from inference_version import CURRENT_VERSION, current_meta_pred, valid_meta_pred
from semantic_projection import PROJECTION_VERSION


# a message (alias m) whose full body is stored and non-empty — the
# extraction eligibility rule shared by writers, coverage and read models.
# Job admission, retry timing and extraction generations are separate filters.
ELIGIBLE_MESSAGE = ("m.body_text IS NOT NULL AND m.body_text != '' "
                    "AND (m.body_state IS NULL OR m.body_state='full')")


def json_or_null(col: str) -> str:
    """JSON document argument that is NULL unless `col` is valid JSON.
    JSON functions outside current_extract_pred's CASE take their input
    through this, so a malformed row cannot raise under any join order."""
    return f"CASE WHEN json_valid({col}) THEN {col} END"


# `progress=` assignment that records a stable hold code (one `?`) while
# keeping any existing receipt; an unparseable receipt is preserved under
# invalid_progress, as the text-route hold does.
HOLD_PROGRESS_SET = (
    "progress=json_set(CASE WHEN progress IS NULL OR progress='' THEN '{}' "
    "WHEN json_valid(progress) AND json_type(progress)='object' "
    "THEN progress ELSE json_object('invalid_progress',progress) END,"
    "'$.hold_reason',?)")


def json_object_or_null(col: str) -> str:
    """Like json_or_null, but also NULL unless `col` is a JSON object."""
    return (f"CASE WHEN json_valid({col}) AND json_type({col})='object' "
            f"THEN {col} END")


def _source_extract_pred(art: str = "a", msg: str = "m", *,
                         content: bool = True,
                         error_check: bool = True,
                         current_implies_valid: bool = False) -> str:
    # the json leaves go through the json_or_null wrapper so they textually
    # match idx_artifacts_extract_probe's precomputed expressions: the probes
    # then answer from the covering index instead of fetching every candidate
    # row (#898). Inside the json_valid guards the wrapper is transparent, and
    # every use is guarded, so the meaning is unchanged.
    wmeta = json_or_null(f"{art}.meta")
    guards = [f"json_valid({art}.meta)"]
    parts = []
    if not current_implies_valid:
        parts.append(f"json_type({wmeta})='object'")
    if content:
        guards.append(f"json_valid({art}.content)")
        parts.append(f"json_type({json_or_null(f'{art}.content')})='object'")
    if error_check:
        parts.append(f"COALESCE(json_extract({wmeta},'$.error'),0)=0")
    parts.append(f"COALESCE(json_extract({wmeta},'$.invalidated'),0)=0")
    parts.append(f"json_extract({wmeta},'$.hash')={msg}.content_hash")
    # Legacy message artifacts may omit project_id (the public ledger API
    # permits it); their globally unique message_id supplies the scope.
    # An explicitly conflicting project must never supply this patient's facts.
    return (f" AND ({art}.project_id IS NULL OR {art}.project_id={msg}.project_id)"
            f" AND {msg}.body_state IS NOT 'deleted'"
            " AND CASE WHEN " + " AND ".join(guards)
            + " THEN " + " AND ".join(parts) + " ELSE 0 END"
            + ("" if current_implies_valid else " AND " + valid_meta_pred(f"{art}.meta")))


def source_extract_pred(art: str = "a", msg: str = "m", *,
                        content: bool = True,
                        error_check: bool = True) -> str:
    """Match a valid source-bound extraction without a public version constraint.

    json_valid MUST gate every json_extract — one malformed
    meta/content row would otherwise raise and kill the whole query.

    `content=False` is for the "parsed" definition in data_quality:
    an extraction attempt counts as parsed even when its content did
    not survive JSON round-trip. `error_check=False` is for extract_v1,
    which does not mark failures in meta."""
    return _source_extract_pred(art, msg, content=content, error_check=error_check)


def _newer_marked_extract(art, msg, inference_target):
    content_marker = ("CASE WHEN json_valid(proof_hold.content) THEN "
        "json_type(proof_hold.content,'$.__mcs_internal_proof_v1') IS NOT NULL "
        "ELSE instr(proof_hold.content,'\"__mcs_internal_proof_v1\"')>0 END")
    return ("SELECT 1 FROM artifacts proof_hold WHERE proof_hold.kind='extract_llm' "
        f"AND proof_hold.message_id={art}.message_id AND proof_hold.artifact_id>{art}.artifact_id "
        f"AND (proof_hold.project_id IS NULL OR proof_hold.project_id={msg}.project_id) "
        "AND CASE WHEN json_valid(proof_hold.meta) THEN "
        "(json_type(proof_hold.meta,'$.internal_proof_version') IS NOT NULL "
        f"OR json_type(proof_hold.meta,'$.internal_proof_hash') IS NOT NULL OR ({content_marker})) "
        "AND CASE WHEN json_type(proof_hold.meta,'$.hash')='text' "
        "AND length(json_extract(proof_hold.meta,'$.hash'))=64 "
        "AND json_extract(proof_hold.meta,'$.hash') NOT GLOB '*[^0-9a-f]*' "
        f"THEN json_extract(proof_hold.meta,'$.hash')={msg}.content_hash ELSE 1 END "
        "AND COALESCE(json_extract(proof_hold.meta,'$.invalidated'),0)=0 "
        f"AND ({current_meta_pred('proof_hold.meta', target=inference_target)} "
        f"OR NOT {valid_meta_pred('proof_hold.meta')}) ELSE "
        "(instr(proof_hold.meta,'\"internal_proof_version\"')>0 "
        "OR instr(proof_hold.meta,'\"internal_proof_hash\"')>0 "
        f"OR ({content_marker})) END")


def current_extract_pred(art: str = "a", msg: str = "m", *,
                         content: bool = True, error_check: bool = True,
                         inference_target: str = CURRENT_VERSION) -> str:
    """Require the exact public inference version as well as source validity.

    The exact-version test is a strict subset of the object/canonical-version
    tests, so repeating those older gates here would only parse the same meta
    again on every row."""
    newer_marked = _newer_marked_extract(art, msg, inference_target)
    return (_source_extract_pred(art, msg, content=content, error_check=error_check,
                                 current_implies_valid=True)
            + " AND " + current_meta_pred(f"{art}.meta", target=inference_target)
            + f" AND ({art}.kind!='extract_llm' OR NOT EXISTS ({newer_marked}))")


CANONICAL_PROJECTION_KIND = "canonical_projection"
# T18: the PASS-only v4 read model — a distinct kind the legacy
# extract_llm `_replace_current` DELETE can never reach. When a
# current v4 row exists it outranks both older kinds. "v4" here is the
# semantic engine version, unrelated to mcs/extract/llm (extract_llm);
# always filter by kind, never by a bare version number.
V4_PROJECTION_KIND = "semantic_facts_v4"
# human ⚠ report on one extraction (card button -> ops.extract_feedback)
EXTRACT_FEEDBACK_KIND = "extract_feedback_v1"
FACT_KINDS_SQL = ("'extract_llm','canonical_projection',"
                  "'semantic_facts_v4'")


def qc_source_id(msg: str = "m", *, version: int) -> str:
    """Newest valid extraction for the QC generation being evaluated."""
    if type(version) is not int or version < 0:
        raise ValueError("extract_version_invalid")
    return ("(SELECT MAX(qx.artifact_id) FROM artifacts qx"
            f" WHERE qx.kind='extract_llm' AND qx.message_id={msg}.message_id"
            f" {current_extract_pred('qx', msg)}"
            f" AND json_type({json_or_null('qx.content')})='object'"
            f" AND json_extract({json_or_null('qx.meta')},"
            f"'$.extract_version')={version})")


def current_qc_pred(art: str = "a", msg: str = "m", *, version: int) -> str:
    """QC belongs to an exact extraction, including same-body re-extraction."""
    meta = json_or_null(f"{art}.meta")
    return (current_extract_pred(art, msg)
            + f" AND json_extract({meta},'$.extract_version')={version}"
              f" AND json_extract({meta},'$.source_artifact_id')="
              f"{qc_source_id(msg, version=version)}")


def _projection_pred(art: str, hash_ref: str, *,
                     engine_version: int | None = None,
                     require_version: bool = True,
                     inference_target: str = CURRENT_VERSION) -> str:
    """Build the shared current-row predicate for both projection kinds."""
    col = f"{art}." if art else ""
    return (f"CASE WHEN json_valid({col}content) AND json_valid({col}meta) "
            f"THEN json_type({col}content)='object' "
            f"AND json_type({col}meta)='object' "
            f"AND {current_meta_pred(f'{col}meta', target=inference_target)} "
            f"AND COALESCE(json_extract({col}content,'$._error'),0)=0 "
            f"AND COALESCE(json_extract({col}meta,'$.error'),0)=0 "
            f"AND json_extract({col}meta,'$.hash')={hash_ref} "
            + (f"AND json_extract({col}meta,'$.engine_version')="
               f"{engine_version} " if engine_version is not None else "")
            + (f"AND json_extract({col}meta,'$.projection_version')="
               f"{PROJECTION_VERSION} " if require_version else "")
            + f"AND COALESCE(json_extract({col}meta,'$.invalidated'),0)=0 "
            "ELSE 0 END")


def current_projection_pred(art: str = "c", hash_ref: str = "?", *,
                            require_version: bool = True,
                            inference_target: str = CURRENT_VERSION) -> str:
    """Predicate: a canonical_projection row is usable right now —
    valid payloads, no error, hash-current to the source message, and not
    superseded by a later source save (meta.invalidated), using the
    current projection version. Only bounded maintenance may omit the
    version check. Shared by current_projection_id and candidates."""
    return _projection_pred(art, hash_ref, require_version=require_version,
                            inference_target=inference_target)


def current_projection_id(msg: str = "m", *, require_version: bool = True,
                          inference_target: str = CURRENT_VERSION) -> str:
    """Subquery: THE current canonical-projection row for a message —
    the newest valid artifact_id among hash-current, unexpired projections.
    The writer expires source/context/policy generations explicitly; a
    newer projection of the same generation supersedes older ones, and a new
    EMPTY projection legitimately replaces an old non-empty one (C06).
    Returns the artifact_id or NULL."""
    pred = current_projection_pred("c", f"{msg}.content_hash",
                                   require_version=require_version,
                                   inference_target=inference_target)
    return (f"(SELECT MAX(c.artifact_id) FROM artifacts c"
            f" WHERE c.kind='{CANONICAL_PROJECTION_KIND}'"
            f" AND c.message_id={msg}.message_id"
            f" AND c.project_id={msg}.project_id"
            f" AND {pred})")


def current_v4_pred(art: str = "v", hash_ref: str = "?", *,
                    require_version: bool = True,
                    inference_target: str = CURRENT_VERSION) -> str:
    """Predicate: a semantic_facts_v4 row is usable — same contract as
    current_projection_pred plus the engine version pin."""
    return _projection_pred(art, hash_ref, engine_version=4,
                            require_version=require_version,
                            inference_target=inference_target)


def current_v4_id(msg: str = "m", *, require_version: bool = True,
                  inference_target: str = CURRENT_VERSION) -> str:
    """Subquery: THE current v4 read-model row for a message."""
    pred = current_v4_pred("v", f"{msg}.content_hash",
                          require_version=require_version,
                          inference_target=inference_target)
    return (f"(SELECT MAX(v.artifact_id) FROM artifacts v"
            f" WHERE v.kind='{V4_PROJECTION_KIND}'"
            f" AND v.message_id={msg}.message_id"
            f" AND v.project_id={msg}.project_id"
            f" AND {pred})")


def current_fact_pred(art: str = "a", msg: str = "m", *,
                      content: bool = True,
                      error_check: bool = True,
                      inference_target: str = CURRENT_VERSION) -> str:
    """AND-fragment for fact-extraction reads: v4 PASS outranks the
    canonical projection, which outranks a legacy ``extract_llm`` row;
    each must satisfy current_extract_pred. A delayed v3 writer can
    still land a row but can never displace a published v4
    generation. The caller's FROM clause must admit all three kinds —
    ``<art>.kind IN ('extract_llm','canonical_projection',
    'semantic_facts_v4')``."""
    v4 = current_v4_id(msg, inference_target=inference_target)
    projection = current_projection_id(msg, inference_target=inference_target)
    return (current_extract_pred(art, msg, content=content,
                                 error_check=error_check,
                                 inference_target=inference_target)
            + f" AND CASE WHEN {art}.kind='{V4_PROJECTION_KIND}'"
              f" THEN {art}.artifact_id={v4}"
              f" WHEN {art}.kind='{CANONICAL_PROJECTION_KIND}'"
              f" THEN {art}.artifact_id="
              f"{projection}"
              f" AND {v4} IS NULL"
              f" ELSE {projection} IS NULL"
              f" AND {v4} IS NULL END")
