"""患者コンテキストの経過タイムラインと出来事の記録（文書・ポンプ・ケア出来事）。"""
from datetime import datetime
import hashlib
import math
import sqlite3

from mcs_util import html_to_text

_EVENT_KEYS = ("measured_on", "observed_on", "onset", "last_confirmed_on")
_TIMELINE_CONTEXT = frozenset(("living", "adl", "care_level", "care_services", "services_provided",
                               "nutrition", "skin_wound", "oral_health", "medication_management",
                               "allergies", "adverse_events", "devices", "cognition", "excretion",
                               "incidents", "plan_goals", "followup", "observations", "course", "symptoms"))


def document_timelines(db, project_id, *, cfg=None):
    """Share one verified OCR read between referral and unverified device records."""
    import ocr_document_reader
    import pump_reader
    import referral_reader

    snapshot = ocr_document_reader.read(db, project_id, cfg=cfg)
    return referral_reader.project(snapshot), pump_reader.project(snapshot)


def _document_events(items, date_kind):
    events = []
    for item in items:
        at = item.get("time") or {}
        dated = (item.get("time_state") == "dated" and at.get("valid") is True
                 and at.get("role") == "event" and at.get("precision") in ("day", "month", "year")
                 and bool(at.get("value")))
        value = at["value"] if dated else None
        label = ("".join(part + unit for part, unit in zip(value.split("-"), ("年", "月", "日")))
                 if dated else None)
        events.append({**item, "event_date_text": label,
                       "event_date_kind": date_kind, "document_time_known": dated})
    events.sort(key=lambda item: (not item["document_time_known"],
                                 (item["time"]["value"] if item["document_time_known"] else "")))
    return events


def timeline(ev, categories=None, *, documents=None, pumps=None, care=None) -> dict:
    """経過タイムライン: oldest first; the written event date stays apart from the posting time
    and adjacent entries carry no causal link."""
    rows = []
    ordered = [*reversed(ev["items"]), *ev.get("historical_items", [])]
    def order(item):
        at = item.get("posted_at_ts")
        known = type(at) in (int, float) and math.isfinite(at)
        return not known, at if known else 0
    for item in sorted(ordered, key=order):
        if categories is not None and item["category"] not in categories:
            continue
        dates = {(detail["key"], detail["value"]) for detail in item.get("details") or []
                 if isinstance(detail, dict) and detail.get("key") in _EVENT_KEYS
                 and isinstance(detail.get("value"), str) and detail["value"]}
        date_kind, date_text = next(iter(dates)) if len(dates) == 1 else (None, None)
        row = {**item, "event_date_text": date_text, "event_date_kind": date_kind}
        # A source quote alone does not establish current state or a relationship.
        if item["category"] in _TIMELINE_CONTEXT and not item.get("view_bucket"):
            row["view_bucket"] = "unknown"
        rows.append(row)
    result = {"view": "timeline", "items": rows, "order_basis": "posting_time",
              "coverage": ev.get("coverage")}
    if documents is not None:
        result.update(document_events=_document_events(documents["events"], "referral_event"),
                      referral_documents=documents["documents"], document_coverage=documents["coverage"],
                      document_exclusions=documents.get("excluded_documents", []))
    if pumps is not None:
        result.update(pump_events=_document_events(pumps["events"], "pump_measurement"),
                      pump_coverage=pumps["coverage"])
    if care is not None:
        result["care_events"] = care
    return result


def care_events(db, project_id, *, cfg=None) -> dict:
    """Read source-bound care-event references and quotes on one borrowed snapshot."""
    from care_event_sources import collect
    from project_metadata_view import care_team_speaker
    from clinical_care_detail import care_detail_service
    from care_event_timeline import intervention_states

    db.execute("SAVEPOINT care_event_view")
    changes = db.total_changes
    try:
        projected = collect(db, project_id, cfg=cfg)
        items = []
        speaker_links = {}

        def speaker_at(sender_id, sender_type, at):
            # Reuse only inside this borrowed snapshot and patient scope.
            key = sender_id, sender_type, at
            if key not in speaker_links:
                speaker_links[key] = care_team_speaker(db, project_id, sender_id, sender_type, at)
            return speaker_links[key]

        for event in projected["events"]:
            row = db.execute(
                "SELECT body_text,body_html,content_hash,sender_id,sender_type FROM messages "
                "WHERE project_id=? AND message_id=? AND body_state='full'",
                (project_id, event["message_id"])).fetchone()
            span = event.get("span")
            valid = (row is not None and isinstance(row[0], str) and isinstance(row[1], str)
                     and row[2] == event["content_hash"]
                     and hashlib.sha256(row[1].encode()).hexdigest() == row[2]
                     and html_to_text(row[1]) == row[0]
                     and isinstance(span, list) and len(span) == 2
                     and all(type(value) is int for value in span)
                     and 0 <= span[0] < span[1] <= len(row[0])
                     and event.get("unverified") is False)
            if not valid and event.get("unverified") is False:
                projected["coverage"]["source_complete"] = False
                projected["coverage"]["invalid_source"] += 1
            item = {**event, "source": "chat",
                    "quote": row[0][span[0]:span[1]] if valid else None,
                    "text": None if valid else "出来事に関する記載あり（内容未確認）"}
            if valid:
                item["speaker"] = speaker_at(row[3], row[4], event.get("posted_at_ts"))
                detail = item.get("care_detail") or {}
                item["service"] = care_detail_service(detail, item["quote"])
                actor = detail.get("service_actor")
                speaker = item["speaker"]
                if (event.get("event_day") and not event.get("date_uncertain")
                        and event.get("posted_at_ts") is not None):
                    from mcs_queries import JST
                    cutoff = min(event["posted_at_ts"], datetime.fromisoformat(
                        event["event_day"]).replace(tzinfo=JST).timestamp())
                    # A retrospective report cannot borrow the poster's
                    # later affiliation as the provider at the event date.
                    speaker = speaker_at(row[3], row[4], cutoff)
                member = speaker.get("member") or {}
                self_reference = actor in ("当院", "当薬局", "当事業所", "当ステーション")
                same_facility = (actor not in (None, "unknown", "")
                                 and actor == member.get("facility"))
                posting = item["speaker"]
                self_link = (self_reference and posting["state"] == "matched"
                             and (posting.get("member") or {}).get("facility")
                             == member.get("facility"))
                matched = (speaker["state"] == "matched" and not event.get("date_uncertain")
                           and (self_link or same_facility))
                item["service_provider"] = {
                    "state": "observation_link_only" if matched and member.get("facility") else "unknown",
                    "label": member.get("facility") if matched else
                    actor if actor not in (None, "unknown", "") and not self_reference else None,
                    "professions": None,
                    "basis": "speaker_roster" if matched else "source_text" if actor
                    and actor != "unknown" and not self_reference else "unconfirmed",
                    "roster_artifact_id": speaker["artifact_id"] if matched else None,
                    "roster_row_hash": speaker["row_hash"] if matched else None}
            if not valid:
                item.update(subject="unknown", status="unknown", negated=None,
                            event_day=None, date_uncertain=True, unverified=True)
            items.append(item)
        items.sort(key=lambda item: (not item.get("event_day") or item.get("date_uncertain"),
                                     (item.get("event_day") or "") if not item.get("date_uncertain") else "",
                                     item.get("posted_at_ts") is None, item.get("posted_at_ts") or 0,
                                     item["message_id"], item["record_index"]))
        result = {"view": "care_events", "items": items, "coverage": projected["coverage"],
                  "order_basis": "event_day_then_posting_time",
                  "intervention_states": intervention_states(items, projected["coverage"])}
        if db.total_changes != changes:
            raise RuntimeError("patient_context_read_changed")
    except BaseException:
        try:
            db.execute("ROLLBACK TO care_event_view")
            db.execute("RELEASE care_event_view")
        except sqlite3.Error:
            pass
        raise
    else:
        db.execute("RELEASE care_event_view")
        return result
