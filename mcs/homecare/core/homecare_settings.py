"""システム設定の保存・検証・監査: スキーマはコード側の宣言、書込みは複数キーを1つの取引で版つきに。"""
import json
import time

from homecare_store import Conflict, audit

# 各 key の宣言: label(日本語名), description, type(bool/int/number/str/enum), default,
# enum は許容値、min/max は数値の範囲、admin_only, security_sensitive, resident_required,
# clinical(薬学的設定), reload(即時反映できず再読込が必要)。
CORE_SCHEMA = {
    "core.security.normal_mode_write_level": {
        "label": "通常起動で許す操作の範囲", "type": "enum", "default": "nonclinical_write",
        "enum": ("read_only", "nonclinical_write", "clinical_draft"),
        "description": "clinical_draft でも薬学的確定は許さない",
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "core.security.output_retention_days": {
        "label": "出力ファイルの保持日数", "type": "int", "default": 30, "min": 1, "max": 3650,
        "description": "実際の削除処理は別 issue。患者ファイルの取り下げ後の実体の保持期間にも使う（暫定）",
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "core.security.upload_free_floor_mb": {
        "label": "保存を止める空き容量の下限(MB)", "type": "int", "default": 500, "min": 50, "max": 102400,
        "description": "ファイルを上げる操作は、保存後にこの空きを残せないとき保存の前に止まる",
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "core.tasks.default_due_days": {
        "label": "作業の既定の期限(日)", "type": "int", "default": 7, "min": 1, "max": 90,
    },
    "core.schedule.show_staff_names": {
        "label": "患者・家族向けの予定表に職員の名前を出す", "type": "bool", "default": True,
        "clinical": False, "security_sensitive": False, "resident_required": False, "admin_only": True,
    },
    "core.schedule.generation_horizon_days": {
        "label": "繰り返し予定の生成の先読み(日)", "type": "int", "default": 28, "min": 7, "max": 180, "reload": True,
    },
}
PHARMACY_SCHEMA = {
    "pharmacy.spacing.six_days_for_all": {
        "label": "全員に「6日以上あける」規則を当てる", "type": "bool", "default": False, "clinical": True,
        "security_sensitive": False, "resident_required": False, "admin_only": True,
    },
    "pharmacy.audit.allow_same_person_exception": {
        "label": "同一者監査の例外運用を許す", "type": "bool", "default": False, "clinical": True,
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "pharmacy.audit.exception_reason_required": {
        "label": "同一者例外で理由を必須にする", "type": "bool", "default": True, "clinical": True,
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "pharmacy.plan.require_before_first_visit": {
        "label": "初回訪問の確定に計画・指示・同意を必須にする", "type": "bool", "default": True, "clinical": True,
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "pharmacy.plan.block_review_overdue": {
        "label": "見直し期限切れで継続訪問の確定を止める", "type": "bool", "default": False, "clinical": True,
        "description": "強制停止は初回訪問の前だけ（#434）なので既定は警告のみ",
        "security_sensitive": True, "resident_required": True, "admin_only": True,
    },
    "pharmacy.report.footer_note": {
        "label": "報告書に出す事業所の固定文言", "type": "str", "default": "",
    },
    "pharmacy.filing.filed": {
        "label": "訪問薬剤管理の届出済み", "type": "bool", "default": False,
        "description": "届出の書類そのものは保存しない。事実だけを記録する",
    },
    "pharmacy.filing.filed_on": {
        "label": "届出の年月日", "type": "str", "default": "",
    },
    "pharmacy.filing.destination": {
        "label": "届出先", "type": "str", "default": "",
    },
    "pharmacy.filing.reviewed_on": {
        "label": "届出の変更・更新を確かめた日", "type": "str", "default": "",
    },
    "pharmacy.delivery.default_confirmation_required": {
        "label": "配達の受領確認を必須にする", "type": "bool", "default": True, "clinical": True,
    },
}
SCHEMAS = {"core": CORE_SCHEMA, "pharmacy": PHARMACY_SCHEMA}


def schema_for(registry):
    """The declared keys of the enabled modules, each with its metadata; unknown keys are never read or written."""
    out = {}
    for module in registry.modules:
        for key, declaration in SCHEMAS.get(module.name, {}).items():
            out[key] = {"module": module.name, "admin_only": declaration.get("admin_only") is True,
                        "security_sensitive": declaration.get("security_sensitive") is True,
                        "resident_required": declaration.get("resident_required") is True,
                        "clinical": declaration.get("clinical") is True,
                        "reload": declaration.get("reload") is True,
                        "label": declaration["label"], "description": declaration.get("description", ""),
                        "type": declaration["type"], "default": declaration["default"],
                        **({"enum": list(declaration["enum"])} if "enum" in declaration else {})}
    return out


def _validate(declaration, value):
    kind = declaration["type"]
    if kind == "bool" and type(value) is not bool:
        raise ValueError("invalid_fields")
    if kind == "int" and (type(value) is not int or isinstance(value, bool)):
        raise ValueError("invalid_fields")
    if kind == "number" and (type(value) not in (int, float) or isinstance(value, bool)):
        raise ValueError("invalid_fields")
    if kind == "str" and type(value) is not str:
        raise ValueError("invalid_fields")
    if kind == "enum" and value not in declaration["enum"]:
        raise ValueError("invalid_fields")
    if kind in ("int", "number"):
        if "min" in declaration and value < declaration["min"]:
            raise ValueError("invalid_fields")
        if "max" in declaration and value > declaration["max"]:
            raise ValueError("invalid_fields")


def read(db, registry, *, module=None):
    """Default-merged snapshot of every declared key, with stored versions; never carries secrets (none are stored)."""
    declared = schema_for(registry)
    if module:
        declared = {k: v for k, v in declared.items() if v["module"] == module}
    rows = {row["key"]: row for row in db.execute(
        "SELECT key,value_json,version FROM homecare_settings WHERE key IN (%s)" % ",".join("?" * len(declared)),
        tuple(declared)).fetchall()} if declared else {}
    values = {}
    for key, meta in declared.items():
        row = rows.get(key)
        values[key] = {"value": json.loads(row["value_json"]) if row else meta["default"],
                       "version": row["version"] if row else 0, **meta}
    return {"settings": values}


def update_tx(db, registry, actor, changes, *, reason, admin, resident):
    """Atomically apply every ``{key, value, expected_version}``; one failure rolls back all. Audit per key.

    ``admin``/``resident`` come from the server-side actor context, never from the request body.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason_required")
    if not isinstance(changes, list) or not changes or len(changes) > 50:
        raise ValueError("bad_request")
    declared = schema_for(registry)
    enabled = {m.name for m in registry.modules}
    now = time.time()
    results = []
    for change in changes:
        if not isinstance(change, dict) or "key" not in change:
            raise ValueError("bad_request")
        key = change["key"]
        meta = declared.get(key)
        if meta is None:
            all_keys = {k for schema in SCHEMAS.values() for k in schema}
            raise ValueError("module_disabled" if key in all_keys else "unknown_setting")
        if meta["module"] not in enabled:
            raise ValueError("module_disabled")
        if meta["admin_only"] and not admin:
            raise ValueError("admin_required")
        if meta["resident_required"] and not resident:
            raise ValueError("resident_required")
        declaration = SCHEMAS[meta["module"]][key]
        value = change.get("value")
        _validate(declaration, value)
        row = db.execute("SELECT setting_id,version,value_json FROM homecare_settings WHERE key=?", (key,)).fetchone()
        stored_version = row["version"] if row else 0
        if change.get("expected_version") != stored_version:
            raise Conflict("version_conflict")
        before = json.loads(row["value_json"]) if row else declaration["default"]
        if row:
            db.execute("UPDATE homecare_settings SET value_json=?,version=version+1,updated_by=?,updated_at=? "
                       "WHERE setting_id=?", (json.dumps(value), actor, now, row["setting_id"]))
            setting_id = row["setting_id"]
        else:
            cur = db.execute("INSERT INTO homecare_settings(key,module,value_json,updated_by,updated_at,created_at) "
                             "VALUES(?,?,?,?,?,?)", (key, meta["module"], json.dumps(value), actor, now, now))
            setting_id = cur.lastrowid
        audit(db, actor, "settings.update", setting_id, {"key": key, "value": before},
              {"key": key, "value": value, "reason": reason})
        results.append({"key": key, "version": stored_version + 1})
    return {"updated": results}


def value(db, registry, key):
    """One key's effective value (default-merged) for server-side consumers."""
    meta = schema_for(registry).get(key)
    if meta is None:
        return None
    row = db.execute("SELECT value_json FROM homecare_settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value_json"]) if row else meta["default"]
