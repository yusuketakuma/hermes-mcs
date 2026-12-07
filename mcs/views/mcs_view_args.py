"""MCS snapshot 閲覧 CLI の引数パーサー定義。"""
import argparse
from pathlib import Path

import mcs_requests as requests
from mcs_util import HOME


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '{"ok":false,"error":"bad_arguments"}\n')


def build_parser(description):
    parser = _Parser(description=description)
    parser.add_argument("--snapshot", type=Path,
                        default=Path(HOME) / "data/snapshots/ledger-snapshot.db")
    parser.add_argument("--cmd-dir", type=Path, default=Path(HOME) / "data/cmd")
    subs = parser.add_subparsers(dest="kind", required=True)
    plan = subs.add_parser("card_part_plan", help="Local operator: inspect a recoverable part without approving a write")
    plan.add_argument("--delivery-id", required=True)
    plan.add_argument("--part-id", required=True)
    plan.add_argument("--include-related", action="store_true",
                      help="Include every unresolved attachment in the same latest Slack update; never approve it")
    tracking = subs.add_parser("card_part_tracking_plan",
                               help="Local operator: inspect one historical confirmed length rejection")
    tracking.add_argument("--delivery-id", required=True)
    tracking.add_argument("--part-id", required=True)
    plan2 = subs.add_parser("attachment_identity_plan",
                            help="Local operator: inspect a held attachment identity without approving a write")
    plan2.add_argument("--delivery-id", required=True)
    plan2.add_argument("--part-id", required=True)
    worklist = subs.add_parser("recovery_parts",
                               help="Local operator: page the bounded delivery-recovery worklist")
    worklist.add_argument("--offset", type=int, default=0)
    worklist.add_argument("--limit", type=int, default=20)
    check = subs.add_parser("card_part_check",
                            help="Local operator: read-only journal check for a resolvable part")
    check.add_argument("--delivery-id", required=True)
    check.add_argument("--part-id", required=True)
    check.add_argument("--data-dir", type=Path, required=True,
                       help="Live MCS data dir holding notify journal state; never inferred")
    for kind in ("status", "search", "timeline", "evidence", "thread", "attachments", "candidates", "receipt", "notification_receipt", "requests", "staff", "qc", "semantic", "comparison", "loops", "operations", "control", "stats", "signals", "read_model", "project_metadata", "cross_lists", "response_observations", "patient_context", "local_measurements"):
        sub = subs.add_parser(kind)
        if kind == "control":
            actions = sub.add_subparsers(dest="action", required=True)
            action_names = ("scan", "retry", "pause", "resume", "adopt_summary", "signal_dismiss",
                            "signal_policy", "refstat_approve", "card_resolve", "card_part_resolve", "card_part_tracking_ack",
                            "attachment_identity_confirm", "patient_notify_level_set")
            parsers = [actions.add_parser(action) for action in action_names]
            for write in parsers:
                write.add_argument("--confirm-human", action="store_true", required=True,
                                   help="Queue an exact human-approved operation from JSON stdin.")
        elif kind == "requests":
            actions = sub.add_subparsers(dest="action", required=True)
            parsers = [actions.add_parser(action) for action in ("list", "show", "create", "update")]
            parsers[0].add_argument("--status", choices=requests.STATUSES)
            parsers[1].add_argument("--request-id", type=int, required=True)
            for write in parsers[2:]:
                write.add_argument("--confirm-human", action="store_true", required=True,
                                   help="Only after a human explicitly approved this exact change. Read JSON from stdin.")
        else:
            parsers = [sub]
        for index, child in enumerate(parsers):
            if kind == "stats":
                break  # stats carries its own arg set below
            # card_resolve derives its project set from the stored
            # render/coverage — a --project input would be meaningless
            # and wrong; notification_receipt keys on command_id only
            projectless = (kind in ("status", "signals", "cross_lists", "response_observations",
                                    "notification_receipt", "read_model")
                           or (kind == "control" and action_names[index] in ("card_resolve", "card_part_resolve", "card_part_tracking_ack",
                                               "attachment_identity_confirm")))
            child.add_argument("--project", type=int,
                               required=not projectless)
            if kind == "read_model":
                child.add_argument("--scope", default="aggregate",
                                   choices=("aggregate", "detail"))
                # machine output defaults to COMPLETE records — an
                # explicit --limit bounds honestly via 'truncated'
                child.add_argument("--limit", type=int, default=None)
            elif kind not in ("evidence", "receipt", "notification_receipt", "project_metadata", "cross_lists",
                            "control", "patient_context", "local_measurements") and (kind != "requests" or index == 0):
                child.add_argument("--limit", type=int, default=50)
                if kind != "signals":
                    child.add_argument("--cursor")
        if kind == "search":
            sub.add_argument("--query", required=True)
        if kind == "patient_context":
            sub.add_argument("--view", required=True, choices=(
                "background", "changes", "replies", "previsit", "timeline", "care_events", "observations", "discrepancies",
                "handoff", "search", "transition_course", "participants"))
            sub.add_argument("--since", type=int, help="changes: inclusive epoch seconds (default: 7 days)")
            sub.add_argument("--query", help="search: whitespace-separated terms")
            sub.add_argument("--cursor", help="search: JSON next_cursor from the previous result")
            from patient_context_view import ROLE_ORDER
            sub.add_argument("--role", choices=tuple(sorted(ROLE_ORDER)),
                             help="background: section order only; access is unchanged")
        if kind == "response_observations":
            sub.add_argument("--publication", action="store_true")
            sub.add_argument("--max-age-s", type=float)
        if kind == "local_measurements":
            sub.add_argument("--cursor")
        if kind in ("project_metadata", "cross_lists"):
            from project_metadata_contract import DATASETS
            sub.add_argument("--dataset", required=True, choices=(
                DATASETS if kind == "project_metadata" else ("mentioned", "bookmarked")))
            sub.add_argument("--publication", action="store_true",
                             help="explicit local read publication; acquisition remains separate")
            if kind == "project_metadata":
                sub.add_argument("--item-id", type=int)
                sub.add_argument("--include-chat", action="store_true",
                                 help="show distinct unconfirmed chat candidates without merging")
            else:
                sub.add_argument("--unread-only", action="store_true")
        if kind == "stats":
            group = sub.add_mutually_exclusive_group(required=True)
            group.add_argument("--stat")
            group.add_argument("--preset")
            group.add_argument("--list", action="store_true")
            # dates: YYYY-MM-DD = JST midnight of that day; the scope is
            # half-open [since, until) — pass the next day for a whole day;
            # datetimes must carry an explicit offset (A-6)
            sub.add_argument("--since")
            sub.add_argument("--until")
            sub.add_argument("--as-of", dest="as_of")
            sub.add_argument("--project", type=int)
            sub.add_argument("--limit", type=int, default=20)
        if kind in ("search", "timeline", "thread", "candidates"):
            sub.add_argument("--since", type=int, help="Inclusive epoch seconds; excludes unknown posting times")
            sub.add_argument("--until", type=int, help="Inclusive epoch seconds")
        if kind in ("evidence", "thread", "attachments", "semantic", "comparison"):
            sub.add_argument("--message-id", type=int, required=True)
        if kind == "qc":
            sub.add_argument("--message-id", type=int)
            sub.add_argument("--needs-confirmation", action="store_true",
                             help="list only confirmation candidates")
        if kind == "receipt":
            sub.add_argument("--command-id", required=True)
            sub.add_argument("--payload-hash", required=True)
        if kind == "notification_receipt":
            sub.add_argument("--command-id", required=True)
            sub.add_argument("--payload-hash")
    return parser
