"""保存済みの抽出チャンクを、提供元の受領記録で確かめたうえで再利用候補として読み出す。"""
from __future__ import annotations

import json
import sqlite3

from inference_version import is_current
from inference_dependency_loss import fatal_read_error
from mcs_queries import iter_artifacts
import mcs_util
import extraction_provenance
import provider_registry


PROVIDER_RECEIPT_PAGE = 64
PROVIDER_RECEIPT_PAGE_BYTES = 2 * 1024 * 1024


def _provider_input(row):
    # The local model decides only locally produced rows (_chunk_candidates),
    # so it is no input here: a cloud chunk is bound by its own receipt.
    try:
        import cloud_policy
        meta = mcs_util.strict_json(row["meta"])
        content = mcs_util.strict_json(row["content"])
        proof = meta["provider_provenance"]
        provider = proof.get("provider")
        actual = meta.get("actual_model")
        result_hash = mcs_util.payload_hash(content)
        rid = proof.get("reservation_id")
        binding = _chunk_provider_binding(meta, row["project_id"], row["message_id"], row["model"], provider, result_hash, rid)
        if (proof.get("binding_hash") != mcs_util.payload_hash(binding)
                or type(proof.get("version")) is not int or proof["version"] != 1
                or proof.get("stage") != "chunk" or proof.get("result_hash") != result_hash
                or not isinstance(row["model"], str) or not row["model"]):
            return None
        if provider == "local":
            return (meta, provider, actual, rid) if (actual == row["model"]
                                and not any(model == actual for model, _ in cloud_policy.PRICE_DEFINITIONS)
                                and rid is None) else None
        if provider not in cloud_policy.PROVIDERS:
            return None
        requests = meta.get("inference_requests")
        if not isinstance(rid, str) or not rid or not isinstance(requests, list) or not requests or requests[-1] != rid:
            return None
        return meta, provider, actual, rid
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError, AttributeError):
        return None


def _provider_reservation_id(db, row, rid):
    import cloud_policy
    rows = db.execute("SELECT artifact_id FROM artifacts WHERE kind=? AND project_id IS ? AND message_id IS ? "
                      "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.reservation_id')=? ELSE 0 END LIMIT 2",
                      (cloud_policy.KINDS[0], row["project_id"], row["message_id"], rid)).fetchall()
    return rows[0]["artifact_id"] if len(rows) == 1 else None


def _provider_from_reservation(row, prepared, reservation):
    try:
        import cloud_policy
        meta, provider, actual, rid = prepared
        if not (reservation.get("reservation_id") == rid and reservation.get("model") == actual
                            and reservation.get("route") == "semantic_backlog"
                            and reservation.get("project_id") == row["project_id"]
                            and reservation.get("message_id") == row["message_id"]):
            return None
        contract = meta.get("actual_contract")
        if contract is None:
            # Older proofs have no effort field and only the original pinned model.
            return provider if ("effort" not in reservation
                                and actual == cloud_policy.PROVIDERS[provider]) else None
        import cloud_inference
        effort, profile = reservation.get("effort"), reservation.get("profile")
        definition = cloud_policy.PRICE_DEFINITIONS.get((actual, reservation.get("price_version")))
        if definition is None or definition["provider"] != provider:
            return None
        if not cloud_policy.profile_contract_valid(provider, actual, effort, profile,
                                                   reservation.get("max_tokens")):
            return None
        selection = {"provider": provider, "model": actual, "effort": effort}
        return provider if contract == cloud_inference.cloud_provider_contract(selection=selection) else None
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError, AttributeError):
        return None


def _cached_provider(db, row):
    """Keep the single-candidate provider oracle for direct and ordered fallback reads."""
    try:
        import cloud_policy
        prepared = _provider_input(row)
        if prepared is None or prepared[1] == "local":
            return None if prepared is None else "local"
        artifact_id = _provider_reservation_id(db, row, prepared[3])
        if artifact_id is None:
            return None
        reservation = cloud_policy.reservation_evidence(db, artifact_id)["reservation"]
        return _provider_from_reservation(row, prepared, reservation)
    except sqlite3.Error as error:
        if fatal_read_error(error):
            raise
        return None
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError, AttributeError):
        return None


def _cached_providers(db, rows):
    """Validate one bounded page against one financial read, preserving single outcomes."""
    import cloud_policy
    prepared = [_provider_input(row) for row in rows]
    references = {}
    try:
        for row, candidate in zip(rows, prepared):
            if candidate is None or candidate[1] == "local":
                continue
            key = (row["project_id"], row["message_id"], candidate[3])
            if key not in references:
                references[key] = _provider_reservation_id(db, row, candidate[3])
        ids = list(dict.fromkeys(aid for aid in references.values() if aid is not None))
        proofs = cloud_policy.reservation_evidence_batch(db, ids) if ids else {}
    except ValueError:
        # One missing/unknown receipt must not hide another candidate's valid
        # proof. Replay the original decisions in their original order.
        return [_cached_provider(db, row) for row in rows]
    result = []
    for row, candidate in zip(rows, prepared):
        if candidate is None or candidate[1] == "local":
            result.append(None if candidate is None else "local")
            continue
        aid = references[(row["project_id"], row["message_id"], candidate[3])]
        result.append(None if aid is None else _provider_from_reservation(
            row, candidate, proofs[aid]["reservation"]))
    return result


def _chunk_provider_binding(meta, project_id, message_id, model, provider, result_hash, reservation_id):
    binding = {"version": 1, "stage": "chunk", "project_id": project_id, "message_id": message_id,
            "provider": provider, "actual_model": meta.get("actual_model"),
            "model": model, "source_fingerprint": meta.get("source_fingerprint"), "source_hash": meta.get("source_hash"),
            "revision": meta.get("revision"), "generation": meta.get("generation"), "chunk_index": meta.get("chunk_index"),
            "chunks_total": meta.get("chunks_total"), "chunk_hash": meta.get("chunk_hash"),
            "start_codepoint": meta.get("start_codepoint"), "end_codepoint": meta.get("end_codepoint"),
            "result_hash": result_hash, "reservation_id": reservation_id}
    if "actual_contract" in meta:
        binding["actual_contract"] = meta["actual_contract"]
    return binding


def _claims_cloud(meta):
    import cloud_policy
    proof = meta.get("provider_provenance")
    return isinstance(proof, dict) and proof.get("provider") in cloud_policy.PROVIDERS


def _chunk_candidates(rows, specs, source, source_fp, body_hash, revision, schema, generation, extra,
                      local_model=None, generation_match=None):
    wanted = {spec["index"]: spec for spec in specs}
    for row in rows:
        try:
            meta = json.loads(row["meta"] or "{}")
            if not isinstance(meta, dict) or type(meta.get("chunk_index")) is not int:
                continue
            index = meta["chunk_index"]
            spec = wanted[index]
            row_model = row["model"] if "model" in row.keys() else None
            if (local_model is not None and not _claims_cloud(meta)
                    and not extraction_provenance.local_producer_current(None, row_model, local_model)):
                continue  # locally produced (or unproven) under another local model
            expected_generation = generation(row_model) if callable(generation) else generation
            generation_ok = (generation_match(meta, row_model) if generation_match is not None
                             else meta.get("generation") == expected_generation)
            if (not is_current(meta) or meta.get("schema") != schema
                    or not generation_ok
                    or meta.get("status") != "complete"
                    or meta.get("source_fingerprint") != source_fp
                    or meta.get("source_hash") != body_hash
                    or meta.get("revision", "") != revision
                    or meta.get("chunks_total") != len(specs)
                    or meta.get("chunk_hash") != spec["hash"]
                    or meta.get("start_codepoint") != spec["start"]
                    or meta.get("end_codepoint") != spec["end"]):
                continue
            content = json.loads(row["content"])
            if (not isinstance(content, dict)
                    or content.get("chunk_index") != index
                    or content.get("start_codepoint") != spec["start"]
                    or content.get("end_codepoint") != spec["end"]
                    or not isinstance(content.get("facts"), list)
                    or type(content.get("dropped", 0)) is not int
                    or content.get("dropped", 0) < 0):
                continue
            if any(not isinstance(fact, dict) for fact in content["facts"]):
                continue
            for fact in content["facts"]:
                evidence = fact.get("_evidence") if isinstance(fact, dict) else None
                if evidence is not None:
                    if not isinstance(evidence, dict):
                        raise ValueError("cached_evidence_invalid")
                    # v1 rows use start/end_codepoint, v2 rows use
                    # start/end — accept either spelling or every
                    # evidence-bearing v2 chunk misses the cache and
                    # re-extracts on each restart (FIX-SE2)
                    start = evidence.get("start_codepoint",
                                       evidence.get("start"))
                    end = evidence.get("end_codepoint",
                                       evidence.get("end"))
                    quote = evidence.get("quote")
                    if (type(start) is not int or type(end) is not int
                            or not isinstance(quote, str)
                            or not spec["start"] <= start < end <= spec["end"]
                            or source[start:end] != quote
                            or spec["text"].find(quote) != start - spec["start"]
                            or spec["text"].rfind(quote) != start - spec["start"]):
                        raise ValueError("cached_evidence_invalid")
            if extra is not None and not extra(content):
                continue
            yield row, meta, content, index
        except (KeyError, TypeError, ValueError, RecursionError):
            continue


def _chunk_candidate_pages(candidates):
    page, size = [], 0
    for candidate in candidates:
        row = candidate[0]
        cost = sum(4 * len(row[field]) if isinstance(row[field], str) else len(row[field])
                   if isinstance(row[field], bytes) else 0 for field in ("meta", "content"))
        if page and (len(page) >= PROVIDER_RECEIPT_PAGE or size + cost > PROVIDER_RECEIPT_PAGE_BYTES):
            yield page
            page, size = [], 0
        page.append(candidate)
        size += cost
    if page:
        yield page


def _read_cached_chunks(db, project_id, message_id, source_fp, body_hash, revision, specs, source, *,
                        kind, schema, extra, generation, expected_model, expected_provider, expected_contract,
                        local_model, generation_match=None):
    cached = {}
    rows = iter_artifacts(db, kind, project_id=project_id, message_id=message_id)
    candidates = _chunk_candidates(rows, specs, source, source_fp, body_hash, revision, schema, generation, extra,
                                   local_model, generation_match=generation_match)
    for page in _chunk_candidate_pages(candidates):
        providers = (_cached_providers(db, [item[0] for item in page])
                     if expected_model is not None else [None] * len(page))
        for (row, meta, content, index), provider in zip(page, providers):
            if (expected_model is not None and provider in (None, "local")
                    and not extraction_provenance.local_producer_current(
                        None, row["model"] if "model" in row.keys() else None, local_model)):
                continue  # a cloud claim its receipt does not prove is judged as local
            _adopt_cached_chunk(cached, index, content, meta, provider, expected_provider, expected_contract)
    return cached


def _adopt_cached_chunk(cached, index, content, meta, provider, expected_provider, expected_contract):
    try:
        if expected_provider is not None and provider != expected_provider:
            return
        if expected_contract is not None and expected_provider not in (None, 'local'):
            actual_contract = meta.get('actual_contract')
            if actual_contract is None and provider is not None:
                import cloud_inference
                actual_contract = cloud_inference.cloud_provider_contract(selection={
                    'provider': provider, 'model': meta.get('actual_model'),
                    'effort': provider_registry.original_effort(provider)})
            if expected_contract is not None and actual_contract != expected_contract:
                return
        cached[index] = {"facts": content["facts"],
                         "dropped": content.get("dropped", 0),
                         "extra": {k: content[k] for k in content
                                   if k not in {"schema", "chunk_index",
                                                "start_codepoint",
                                                "end_codepoint",
                                                "facts", "dropped"}}}
        if provider is not None:
            cached[index]["provider"] = provider
            if provider != 'local':
                contract = meta.get('actual_contract')
                if contract is None:
                    import cloud_inference
                    contract = cloud_inference.cloud_provider_contract(selection={
                        'provider': provider, 'model': meta.get('actual_model'),
                        'effort': provider_registry.original_effort(provider)})
                cached[index]['producer_contract'] = contract
                cached[index]['reservation_id'] = meta['provider_provenance']['reservation_id']
    except (KeyError, TypeError, ValueError, RecursionError):
        return
