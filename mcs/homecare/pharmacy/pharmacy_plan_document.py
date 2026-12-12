"""薬学的管理指導計画書を台帳から下書きし、書類として出す（#795）。

規則で埋め、推論は使わない。材料のない欄は空のまま「未登録」と出し、推測で埋めない。
確定した版だけを書類として出せる。下書きには「下書き」と入れる。出力は HTML（PDF のライブラリは足さない）。"""
import html

import homecare_conditions as conditions
import homecare_outputs as outputs
import homecare_records as records
import homecare_visits
import pharmacy_care_plans as care_plans
import pharmacy_coverages as coverages
import pharmacy_prescriptions as prescriptions
from homecare_store import transaction


def draft_materials(db, registry, patient_id):
    """What the document is built from: conditions, prescriptions, coverage, the pharmacist, the plan.

    Missing pieces stay empty and are shown as 未登録 — never guessed."""
    plan = care_plans.current(db, patient_id)
    drafts = care_plans.of_patient(db, patient_id)
    illness = [row for row in conditions.for_patient(db, patient_id)] if hasattr(conditions, "for_patient") else []
    meds = prescriptions.effective_for_patient(db, patient_id, limit=5)
    coverage = coverages.on_day(db, patient_id, homecare_visits.site_today())
    team = [dict(row) for row in db.execute(
        "SELECT s.name,s.staff_id FROM care_team c JOIN staff s ON s.staff_id=c.staff_id "
        "WHERE c.patient_id=? AND c.role LIKE '%pharmacist%' AND c.ended_at IS NULL", (patient_id,))]
    return {"plan": plan, "draft": drafts[0] if drafts and drafts[0]["status"] == "draft" else None,
            "conditions": illness, "prescriptions": meds, "coverage": coverage, "pharmacists": team}


def _cell(value):
    return html.escape(str(value)) if value else '<span class="missing">未登録</span>'


def render_html(db, registry, patient_id, *, use_draft=False):
    """The printable document. A confirmed plan renders clean; anything else is watermarked 下書き."""
    materials = draft_materials(db, registry, patient_id)
    plan = materials["plan"] if not use_draft else (materials["draft"] or materials["plan"])
    patient = db.execute("SELECT name,birth_date FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
    watermark = "" if plan and plan.get("status") == "confirmed" and not use_draft else "下書き"
    conditions_text = "、".join(row.get("name", "") for row in materials["conditions"] if row.get("name")) or ""
    meds_lines = []
    for med in materials["prescriptions"]:
        for line in (med.get("lines") or []):
            meds_lines.append(html.escape(str(line.get("drug_name") or line.get("name") or "")))
    coverage_text = ""
    if materials["coverage"]:
        coverage_text = {"medical": "医療保険", "care": "介護保険"}.get(materials["coverage"]["kind"], "")
        if materials["coverage"].get("care_level"):
            coverage_text += f"（{materials['coverage']['care_level']}）"
    pharmacists = "、".join(row["name"] for row in materials["pharmacists"])
    doc = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><title>薬学的管理指導計画書</title>
<style>body{{font-family:sans-serif;margin:2em}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #888;padding:.4em;text-align:left}}.missing{{color:#a33}}.watermark{{position:fixed;top:40%;left:30%;font-size:4em;color:#e0b0b0;transform:rotate(-20deg);z-index:-1}}</style>
</head><body>{f'<div class="watermark">{watermark}</div>' if watermark else ''}
<h1>薬学的管理指導計画書</h1>
<table>
<tr><th>患者</th><td>{_cell(patient['name'] if patient else '')}</td></tr>
<tr><th>対象の病名</th><td>{_cell(conditions_text)}</td></tr>
<tr><th>保険の別</th><td>{_cell(coverage_text)}</td></tr>
<tr><th>指示した医師</th><td>{_cell(plan['instructed_by'] if plan else '')}</td></tr>
<tr><th>薬剤の管理方法</th><td>{_cell(plan['management'] if plan else '')}</td></tr>
<tr><th>指導の内容</th><td>{_cell(plan['guidance'] if plan else '')}</td></tr>
<tr><th>訪問の回数と間隔</th><td>{_cell(plan['frequency'] if plan else '')}</td></tr>
<tr><th>今の処方</th><td>{'<br>'.join(meds_lines) if meds_lines else '<span class="missing">未登録</span>'}</td></tr>
<tr><th>担当の薬剤師</th><td>{_cell(pharmacists)}</td></tr>
</table>
</body></html>"""
    return {"html": doc, "confirmed": not watermark, "watermark": watermark}


def issue(db, registry, patient_id, *, actor, use_draft=False):
    """Render and record the output in one transaction."""
    rendered = render_html(db, registry, patient_id, use_draft=use_draft)
    with transaction(db):
        records.require_actor(db, actor)
        outputs.record_output(db, actor, "care-plan-document", {"patient_id": patient_id}, "print",
                              "document", 1)
    return rendered
