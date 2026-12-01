"""クラウド利用の予約と結果を期間ごとに集計し、会計行の観測値を数える。"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal, InvalidOperation
import hashlib
import math
import time

from anthropic_client import AnthropicError
from cloud_usage_accounting import (
    KINDS, PRICE_DEFINITIONS, PROVIDERS, _accounting_meta, _accounting_snapshot, _matching_rows_many,
    _periods, _price_definition, _reserve_valid, _settled, _validate_accounting_timestamps,
    carryover_entries, carryover_marker)
from mcs_util import canonical


def usage_report(ledger, *, now=None, period="month"):
    """Aggregate JST attempts; ambiguous results retain the full reserved amount.
    All retained accounting timestamps must be readable. With ``period="day"``,
    the count and cost fields cover only today's rows."""
    try:
        with _accounting_snapshot(ledger.db):
            _validate_accounting_timestamps(ledger.db)
            return _usage_report_snapshot(ledger, now=now, period=period)
    except (AnthropicError, ValueError, InvalidOperation, TypeError, OverflowError, OSError):
        return {"daily_requests": None, "monthly_cost_usd": None,
                "settled_cost_usd": None, "max_reserved_cost_usd": None,
                "unresolved_requests": None, "pricing_unverified": True}


def _accounting_order_source(db) -> str:
    """The table expression for the accounting reads ordered by artifact_id.

    Inside the caller's read snapshot, the exact order index (ledger_schema) lets
    these reads skip a temporary sort; without it they keep their original plan."""
    import ledger_schema
    if ledger_schema.cloud_usage_order_index_state(db) == "present":
        return f"artifacts INDEXED BY {ledger_schema.CLOUD_USAGE_ORDER_INDEX}"
    return "artifacts"


def _usage_report_snapshot(ledger, *, now=None, period="month"):
    now = time.time() if now is None else now
    day, month = _periods(now)
    rows = list(ledger.db.execute(
        "SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
        f"FROM {_accounting_order_source(ledger.db)} "
        "WHERE kind IN ('cloud_usage_reserve','cloud_usage_result') "
        "AND created_at>=? ORDER BY artifact_id", (day if period == "day" else month,)))
    reserves, results = {}, {}
    daily, invalid = 0, False
    total, settled, unknown = Decimal(0), Decimal(0), 0
    provider_names = set(PROVIDERS) | {definition["provider"] for definition in PRICE_DEFINITIONS.values()}
    providers = {name: {"cost_usd": Decimal(0), "unresolved_requests": 0} for name in sorted(provider_names)}
    try:
        for row in rows:
            m = _accounting_meta(row["meta"])
            rid = m.get("reservation_id")
            if row["kind"] == "cloud_usage_reserve":
                maximum = _reserve_valid(m, row)
                if rid in reserves:
                    raise AnthropicError("pricing_unverified", "duplicate_reservation")
                reserves[rid] = (m, maximum)
                daily += int(row["created_at"] >= day)
            else:
                if not isinstance(rid, str):
                    raise AnthropicError("pricing_unverified", "result_invalid")
                results.setdefault(rid, []).append((m, row))
        for rid, (m, maximum) in reserves.items():
            cost, valid_usage = maximum, False
            if results.get(rid):
                try:
                    cost, valid_usage = _settled(m, maximum, results[rid])
                except (AnthropicError, ValueError, InvalidOperation, TypeError):
                    invalid = True
            total += cost
            name = _price_definition(m["model"], m["price_version"])["provider"]
            providers[name]["cost_usd"] += cost
            providers[name]["unresolved_requests"] += int(not valid_usage)
            if valid_usage:
                settled += cost
            else:
                unknown += 1
        # Late results belong to the reservation's month; fetch their prior-month
        # bindings once per bounded ID group, rather than once per result.
        previous = {}
        orphan_ids = results.keys() - reserves.keys()
        for row in _matching_rows_many(ledger, KINDS[0], orphan_ids, now=now, _timestamps_checked=True):
            meta = _accounting_meta(row["meta"])
            previous.setdefault(meta.get("reservation_id"), []).append((meta, row))
        for rid in orphan_ids:
            prior = previous.get(rid, [])
            try:
                if len(prior) != 1:
                    raise ValueError
                # validated like an in-period result; its cost stays in its own period
                _settled(prior[0][0], _reserve_valid(*prior[0]), results[rid])
            except (AnthropicError, ValueError, InvalidOperation, TypeError):
                invalid = True
        for at, provider, requests, cost, done in carryover_entries(ledger.db, day if period == "day" else month):
            daily += requests * int(at >= day)
            total += cost
            providers.setdefault(provider, {"cost_usd": Decimal(0), "unresolved_requests": 0})
            providers[provider]["cost_usd"] += cost
            if done:
                settled += cost
            else:
                unknown += requests
                providers[provider]["unresolved_requests"] += requests
        return {"daily_requests": daily, "monthly_cost_usd": str(total),
                "settled_cost_usd": str(settled), "max_reserved_cost_usd": str(total - settled),
                "unresolved_requests": unknown, "pricing_unverified": invalid,
                "providers": {name: {**values, "cost_usd": str(values["cost_usd"])} for name, values in providers.items()}}
    except (AnthropicError, ValueError, InvalidOperation):
        return {"daily_requests": None, "monthly_cost_usd": None,
                "settled_cost_usd": None, "max_reserved_cost_usd": None,
                "unresolved_requests": None, "pricing_unverified": True}


def _hash_row(digest, row):
    try:
        digest.update(canonical(tuple(row)))
    except (TypeError, ValueError, UnicodeError):
        raise AnthropicError('pricing_unverified', 'usage_invalid') from None
    digest.update(b'\n')


class _Tally:
    """usage_report's month totals kept incrementally for the reservation gate:
    unchanged rows are hashed without decoding their metadata again; changed
    history rebuilds the tally, and unreadable history stops the gate."""

    def __init__(self, month, connection):
        self.month = month
        self.connection = connection
        self.precheck = None
        self.last_id = 0
        self.prefix = None   # fingerprint of the rows already tallied
        # sha256 state over the in-period rows up to _main_id (fingerprint's
        # first part): appended rows extend it instead of re-reading history
        self._main = hashlib.sha256()
        self._main_id = 0
        self.open = {}       # rid -> (meta, maximum, day): reserved, no result yet
        self.closed = {}     # rid -> (maximum, cost, settled, day): one result seen
        self.orphans = {}    # rid -> (prior-month reservation rows, results)
        self.checked_at = None
        self.history_valid_until = math.inf
        self.days = {}       # day -> [requests, cost]
        self.provider_days = {}
        self.provider_totals = {}
        self.total = Decimal(0)
        self.invalid = False
        self.carried = None   # carry-over marker the totals include; None until first read
        # (guard mutation count, artifact id, digest state) of committed rows hashed
        # outside any transaction while the write-time guard was installed, else None.
        self._guarded = None

    def _add(self, day, cost, provider):
        self.days.setdefault(day, [0, Decimal(0)])[1] += cost
        self.total += cost
        self.provider_days[(provider, day)] = self.provider_days.get((provider, day), Decimal(0)) + cost
        self.provider_totals[provider] = self.provider_totals.get(provider, Decimal(0)) + cost

    def fingerprint(self, ledger, now):
        """Hash all accounting columns, including reservations outside the period.

        Re-reads every in-period row (the same-length mutation check) and keeps
        the verified state so update() can extend it with appended rows only."""
        digest = hashlib.sha256()
        with closing(ledger.db.execute(
            "SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
            f"FROM {_accounting_order_source(ledger.db)} "
            "WHERE kind IN ('cloud_usage_reserve','cloud_usage_result') AND created_at>=? "
            "AND artifact_id<=? ORDER BY artifact_id", (self.month, self.last_id))) as rows:
            for row in rows:
                _hash_row(digest, row)
        self._main, self._main_id = digest.copy(), self.last_id
        return self._with_prior(digest, ledger, now)

    def unchanged(self, ledger, now):
        """The rows this tally already hashed are unchanged in the caller's read snapshot.

        The installed write-time guard moves its mutation count whenever an accounting
        row is changed, removed, replaced or inserted below a newer id; appends leave it
        alone. While it still matches the count seen when committed rows were hashed,
        those rows hold and only the rows tallied after them (which a rollback may have
        removed or an id reuse replaced) are hashed again. Otherwise everything is."""
        guarded, mutations = self._guarded, _guard_mutations(ledger.db)
        if guarded is not None and mutations == guarded[0] and guarded[1] <= self.last_id:
            digest = guarded[2].copy()
            if guarded[1] < self.last_id:
                # The tail is an artifact_id range: read it through the accounting-only
                # order index when present, else by rowid, never by the kind/created_at
                # index that would walk the whole period.
                source = _accounting_order_source(ledger.db)
                with closing(ledger.db.execute(_GUARDED_TAIL_SQL.format(
                        source=source if source != "artifacts" else "artifacts NOT INDEXED"),
                        (guarded[1] + 1, self.last_id, self.month))) as rows:
                    for row in rows:
                        _hash_row(digest, row)
            if self._with_prior(digest.copy(), ledger, now) == self.prefix:
                self._main, self._main_id = digest, self.last_id
                return True
        return self.prefix == self.fingerprint(ledger, now)

    def _mark_guarded(self, ledger):
        """Remember the verified digest of committed rows for unchanged()'s guarded check."""
        mutations = None if ledger.db.in_transaction else _guard_mutations(ledger.db)
        if mutations is not None and self._main_id == self.last_id:
            self._guarded = (mutations, self._main_id, self._main.copy())

    def _with_prior(self, digest, ledger, now):
        """Finish a main-row digest with the prior-period reservations, in fingerprint's order."""
        prior = _matching_rows_many(ledger, KINDS[0], self.orphans, now=now, _timestamps_checked=True)
        for row in sorted(prior, key=lambda row: row['artifact_id']):
            _hash_row(digest, row)
        return digest.digest()

    def update(self, ledger, now):
        if self.carried is None:
            # Rows a reset deleted after this tally's last_id leave no fingerprint
            # change; _current_tally rebuilds on a changed carry-over marker instead.
            self.carried = carryover_marker(ledger.db)
            for at, provider, requests, cost, _settled_group in carryover_entries(ledger.db, self.month):
                day = _periods(at)[0]
                self.days.setdefault(day, [0, Decimal(0)])[0] += requests
                self._add(day, cost, provider)
        last_id = self.last_id
        new_orphans = {}
        changed_orphans = set()
        # Extend only a state that covers exactly the rows tallied so far.
        extend = self._main.copy() if self._main_id == last_id else None
        with closing(ledger.db.execute(
            "SELECT artifact_id,kind,project_id,message_id,model,meta,created_at "
            f"FROM {_accounting_order_source(ledger.db)} "
            "WHERE kind IN ('cloud_usage_reserve','cloud_usage_result') AND created_at>=? "
            "AND artifact_id>? ORDER BY artifact_id", (self.month, self.last_id))) as rows:
            for row in rows:
                if extend is not None:
                    _hash_row(extend, row)
                m = _accounting_meta(row["meta"])
                rid = m.get("reservation_id")
                if row["kind"] == "cloud_usage_reserve":
                    maximum = _reserve_valid(m, row)
                    if rid in self.open or rid in self.closed:
                        raise AnthropicError("pricing_unverified", "duplicate_reservation")
                    day = _periods(row["created_at"])[0]
                    self.open[rid] = (m, maximum, day)
                    self.days.setdefault(day, [0, Decimal(0)])[0] += 1
                    self._add(day, maximum, _price_definition(m["model"], m["price_version"])["provider"])
                elif not isinstance(rid, str):
                    raise AnthropicError("pricing_unverified", "result_invalid")
                elif rid in self.open:
                    meta, maximum, day = self.open.pop(rid)
                    try:
                        cost, settled = _settled(meta, maximum, [(m, row)])
                    except (AnthropicError, ValueError, InvalidOperation, TypeError):
                        self.invalid = True
                        cost, settled = maximum, False
                    provider = _price_definition(meta["model"], meta["price_version"])["provider"]
                    self._add(day, cost - maximum, provider)
                    self.closed[rid] = (maximum, cost, settled, day, provider)
                elif rid in self.closed:
                    # a second result row: the pair no longer settles (usage_report's _settled)
                    maximum, cost, settled, day, provider = self.closed[rid]
                    self.invalid = True
                    self._add(day, maximum - cost, provider)
                    self.closed[rid] = (maximum, maximum, False, day, provider)
                else:
                    entry = self.orphans.get(rid)
                    if entry is None:
                        entry = self.orphans[rid] = ([], [])
                        new_orphans[rid] = entry
                    entry[1].append((m, row))
                    changed_orphans.add(rid)
                self.last_id = row["artifact_id"]
        # Bind all late results together; each lookup validates retained history.
        for row in _matching_rows_many(ledger, KINDS[0], new_orphans, now=now, _timestamps_checked=True):
            meta = _accounting_meta(row["meta"])
            new_orphans[meta["reservation_id"]][0].append((meta, row))
            self.history_valid_until = min(self.history_valid_until, row['created_at'] + 62 * 86400)
        for rid in changed_orphans:
            prior, results = self.orphans[rid]
            try:
                if len(prior) != 1:
                    raise ValueError
                _settled(prior[0][0], _reserve_valid(*prior[0]), results)
            except (AnthropicError, ValueError, InvalidOperation, TypeError):
                self.invalid = True
        # The caller already verified this prefix in the same read snapshot.
        if self.prefix is None or self.last_id != last_id:
            if extend is not None:
                self._main, self._main_id = extend.copy(), self.last_id
                self.prefix = self._with_prior(extend, ledger, now)
            else:
                self.prefix = self.fingerprint(ledger, now)
        self._mark_guarded(ledger)
        self.checked_at = now


_GUARDED_TAIL_SQL = (
    "SELECT artifact_id,kind,project_id,message_id,model,meta,created_at FROM {source} "
    "WHERE artifact_id BETWEEN ? AND ? AND kind IN ('cloud_usage_reserve','cloud_usage_result') "
    "AND created_at>=? ORDER BY artifact_id")


def _guard_mutations(db):
    """The accounting guard's mutation count while its exact index and triggers are installed, else None."""
    import ledger_schema
    state = ledger_schema.cloud_usage_guard_state(db)
    return None if state is None else state[1]


def _tally_precheck(db, start):
    if db.in_transaction:
        return None
    return db, start, db.execute('PRAGMA data_version').fetchone()[0], db.total_changes


def _current_tally(ledger, start, attribute, now):
    tally = getattr(ledger, attribute, None)
    before = _tally_precheck(ledger.db, start)
    previous = tally.precheck if tally is not None else None
    if (before is not None and before == previous and not tally.invalid
            and (not tally.orphans or tally.checked_at <= now <= tally.history_valid_until)):
        return tally
    if tally is not None:
        tally.precheck = None
    try:
        with _accounting_snapshot(ledger.db):
            _validate_accounting_timestamps(ledger.db)
            if (tally is None or tally.connection is not ledger.db or tally.month != start or tally.invalid
                    or tally.carried != carryover_marker(ledger.db)
                    or (tally.prefix is not None and not tally.unchanged(ledger, now))):
                tally = _Tally(start, ledger.db)
                setattr(ledger, attribute, tally)
            tally.update(ledger, now)
    except BaseException:
        setattr(ledger, attribute, None)
        raise
    if before is not None:
        if before == _tally_precheck(ledger.db, start) and not tally.invalid:
            tally.precheck = before
        # Otherwise a concurrent write must not attach a fresh stamp to an older total. The
        # tally itself stays: unstamped, its next use re-verifies the hashed rows in a new
        # snapshot (through the write-time guard when installed) before extending it.
    return tally


def _tally(ledger, now=None):
    now = time.time() if now is None else now
    return _current_tally(ledger, _periods(now)[1], "_cloud_usage_tally", now)


def _window_tally(ledger, start):
    """The same incremental tally as the monthly one, bounded below by the period start."""
    return _current_tally(ledger, start, "_cloud_window_tally", time.time())


# Observations only: a reserved slot older than this may still be in flight
# (claim leases can outlast it), so it is not proof that a send was interrupted.
RESERVED_AGE_S = 600
# Rows read per category at most; above it the count is reported as unknown.
EVIDENCE_SCAN_LIMIT = 20000
_UNREADABLE_JSON = ("typeof({c})!='text' OR length({c})>32768 OR NOT json_valid({c}) "
                    "OR json_type({c})!='object' OR EXISTS (SELECT 1 FROM json_tree({c}) "
                    "WHERE key IS NOT NULL GROUP BY parent,key HAVING COUNT(*)>1)")


def evidence_hold_counts(db, *, now, scan_limit=EVIDENCE_SCAN_LIMIT):
    """Observed counts, without IDs, behind source-repair holds; None where not fully counted.

    unattributable_accounting_rows: accounting rows failing the global structure
    check that holds every repair adoption. Per-reservation evidence failures
    (missing, duplicate, altered or disposed results) are not counted here.
    old_reserved_repair_slots: repair slots, across all patients, scopes and
    history, still marked reserved after RESERVED_AGE_S; not proof of an
    interrupted send. unparseable_repair_slots: slots whose content is not one
    JSON object without duplicate keys, or whose creation time is not a finite number.
    Other faults the repair reader rejects are not counted, so zero is not
    evidence that nothing holds a repair.
    """
    from patient_context_artifacts import CANDIDATE_KIND
    receipt_kinds = ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition')
    out = {"unattributable_accounting_rows": None, "old_reserved_repair_slots": None,
           "unparseable_repair_slots": None, "reserved_age_s": RESERVED_AGE_S, "scan_limit": scan_limit}
    # The bound applies before counting: a full COUNT(*) would itself read every row.
    rows = db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM artifacts WHERE kind IN (?,?,?) LIMIT ?)",
                      (*receipt_kinds, scan_limit + 1)).fetchone()[0]
    if rows <= scan_limit:
        out["unattributable_accounting_rows"] = db.execute(
            "SELECT COUNT(*) FROM artifacts WHERE kind IN (?,?,?) AND CASE WHEN "
            + _UNREADABLE_JSON.format(c="meta") + " THEN 1 WHEN EXISTS (SELECT 1 FROM json_tree(meta) "
            "WHERE type='real' AND abs(value)>1.7976931348623157e308) THEN 1 ELSE 0 END",
            receipt_kinds).fetchone()[0]
    slots = db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM artifacts WHERE kind=? LIMIT ?)",
                       (CANDIDATE_KIND, scan_limit + 1)).fetchone()[0]
    if slots <= scan_limit:
        unreadable = ("typeof(created_at) NOT IN ('integer','real') "
                      "OR abs(created_at)>1.7976931348623157e308 OR "
                      + _UNREADABLE_JSON.format(c="content"))
        bad, old = db.execute(
            "SELECT COALESCE(SUM(CASE WHEN " + unreadable + " THEN 1 ELSE 0 END),0),"
            "COALESCE(SUM(CASE WHEN " + unreadable + " THEN 0 WHEN created_at<? "
            "AND json_extract(content,'$.phase')='reserved' THEN 1 ELSE 0 END),0) "
            "FROM artifacts WHERE kind=?", (now - RESERVED_AGE_S, CANDIDATE_KIND)).fetchone()
        out["unparseable_repair_slots"], out["old_reserved_repair_slots"] = bad, old
    return out
