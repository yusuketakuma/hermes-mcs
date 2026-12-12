"""LLM extraction and summarization (spec §13.1, §15).

Prompts, response parsing, the fact extraction wrapper, and the
summary/repair pass. llm_fn is injected; semantic_transport owns network
requests and retry state, and semantic_extraction owns durable fact chunks."""
from __future__ import annotations

import json
import time

import semantic_jev as jev
import semantic_runtime as runtime
from mcs_util import json_answer_object
from semantic_policy import SCHEMA_VERSION

FACT_KINDS = ("medication_event", "symptom", "explicit_request",
              "pending_item", "schedule", "preference", "observation",
              "other")
FACT_STATUSES = ("considered", "planned", "order_reported",
                 "execution_reported", "cancelled", "not_stated",
                 "conflicting")
POLARITIES = ("affirmed", "negated", "uncertain")
CLAIM_KINDS = ("reported_fact", "inference", "limitation")
CLAIM_SECTIONS = ("medication", "status", "pharmacy", "followup",
                  "progress", "flow", "other")

_FACT_PROMPT = """あなたは在宅医療チャット記録の事実候補抽出器です。以下の投稿本文から、
記載されている事実候補をJSONのみで列挙してください。推測や外部知識は禁止です。
引用は本文から一字一句そのままコピーしてください。
薬剤・対象・事象・時点ごとに候補を分け、別薬剤の変更なしと増量を混ぜないでください。
同一事実の重複説明と任意欄のnullは省略する。statement/kind/status/polarity/evidence_quoteは省略しない。

各候補のキー:
- "statement": 対象・値・否定・時制を省略せず簡潔に（報告としての表現）
- "drug_ref": 原文に明示された対象薬剤名そのまま、特定不能ならnull（本人以外の服用・薬剤には付けない）
- "kind": medication_event|symptom|explicit_request|pending_item|schedule|preference|observation|other
  medication_event は本人の薬剤の出来事だけ。本人以外（家族など）の服用・薬剤は observation とし、主体を statement に明記する
- "status": considered|planned|order_reported|execution_reported|cancelled|not_stated|conflicting
- "polarity": affirmed|negated|uncertain
- "time_text": 時間表現またはnull
- "quantity": 数量表現またはnull
- "evidence_quote": 根拠となる本文の完全一致引用（必要な範囲を省略しない）

{"facts": [ ... ]} の形のみ出力。該当なしなら {"facts": []}。

例1（薄い入力でも、出せるものは出す）:
例の本文:
【例の本文】
午前中の訪問で入浴実施。少し疲れ気味とのこと。
【例の本文終わり】
JSON:{"facts":[{"statement":"入浴を実施した","drug_ref":null,"kind":"other","status":"execution_reported","polarity":"affirmed","time_text":"午前中","quantity":null,"evidence_quote":"午前中の訪問で入浴実施"},{"statement":"疲れ気味である","drug_ref":null,"kind":"symptom","status":"not_stated","polarity":"affirmed","time_text":null,"quantity":null,"evidence_quote":"少し疲れ気味とのこと"}]}

例2（否定文脈は polarity:negated、主体の区別）:
例の本文:
【例の本文】
本人に発熱はありません。娘さんが合成解熱剤を飲んだとのことです。
【例の本文終わり】
JSON:{"facts":[{"statement":"本人に発熱はない","drug_ref":null,"kind":"symptom","status":"not_stated","polarity":"negated","time_text":null,"quantity":null,"evidence_quote":"本人に発熱はありません"},{"statement":"娘が合成解熱剤を服用した","drug_ref":null,"kind":"observation","status":"execution_reported","polarity":"affirmed","time_text":null,"quantity":null,"evidence_quote":"娘さんが合成解熱剤を飲んだとのことです"}]}

例3（依頼・予定も事実候補）:
例の本文:
【例の本文】
明日の往診で合成薬Aの増量を検討します。残薬の確認をお願いします。
【例の本文終わり】
JSON:{"facts":[{"statement":"往診で合成薬Aの増量を検討する予定である","drug_ref":"合成薬A","kind":"medication_event","status":"considered","polarity":"affirmed","time_text":"明日","quantity":null,"evidence_quote":"明日の往診で合成薬Aの増量を検討します"},{"statement":"残薬の確認が依頼されている","drug_ref":null,"kind":"explicit_request","status":"not_stated","polarity":"affirmed","time_text":null,"quantity":null,"evidence_quote":"残薬の確認をお願いします"}]}

例4（本当に何もない入力は空でよい）:
例の本文:
【例の本文】
了解しました。よろしくお願いします。
【例の本文終わり】
JSON:{"facts":[]}

本文:
<<<
%s
>>>
JSON:"""


# Canonical semantic-facts/v2 extraction prompt.  Unlike _FACT_PROMPT the
# response must adjudicate every mandatory pharmacist-rubric category, so
# an empty category is an explicit decision ("none"), never an omission.
# Keep the generation-1 literal byte-for-byte stable: it is the compatibility
# input of existing thread fingerprints, not the text to format in place.
_FACT_V2_PROMPT_GENERATION1 = """あなたは在宅医療チャット記録の原子事実抽出器です。以下の投稿本文から、
記載されている全ての臨床事実をJSONのみで列挙してください。推測・外部知識・
要約は禁止です。記載がない項目は作らず、引用は本文から一字一句そのまま
コピーしてください。別薬剤・別時点の事実を1つに混ぜないでください。

各事実のキー:
- "statement": 対象・値・否定・時制を省略せず簡潔に（報告としての表現）
- "kind": medication_event|medication_exposure|allergy_intolerance|adverse_drug_event|adherence_administration|symptom_state|vital_lab|care_event|request_pending|preference|other_observation
- "subject_role": patient|family|staff|other|null（不明ならnull）
- "subject_name": 原文の呼称そのまま、なければnull
- "polarity": affirmed|negated|uncertain|unknown
- "epistemic": asserted|reported|speculated|unknown
- "workflow_status": reported|ordered|planned|considering|in_progress|performed|done|cancelled|on_hold|pending|unknown
- "action": medication_eventのみ start|stop|increase|decrease|change|hold|restart|continue|unchanged|consider|planned|ordered|administered|cancelled|unknown
- "event_time": ISO形式の日付またはunknown
- "valid_time": 有効期間表現またはunknown
- "quantity": 数量表現またはnull
- "importance": T0（緊急）|T1（重要）|T2（通常）|T3（参考）|unknown
- "evidence_quote": 根拠となる本文の完全一致引用（必要な範囲を省略しない）
- "care_detail": kind=care_eventのとき任意。介入の開始/中断/再開/終了、
  サービス契約開始、退院前カンファレンス、退院時共同指導、サービス担当者会議、
  ケアプラン変更、モニタリング、要介護認定変更、レスパイト、施設入所/退所、
  死亡、ACP、ケア方針変更を
  {"event_type":...,"workflow_status":...,"date_text":...,"service_actor":...}で保持。
  event_type: intervention_start|intervention_pause|intervention_resume|
  intervention_end|service_contract_start|pre_discharge_conference|
  discharge_joint_guidance|care_team_conference|care_plan_change|monitoring|
  care_need_certification_change|respite|facility_entry|facility_exit|death|
  acp_discussion|care_policy_change
  date_text/service_actorは根拠となる原文の完全一致表現のみ。推測・言い換え・
  本文に無い主体/日付の補完は禁止。根拠がなければ省略する
- "patient_context": 任意。患者背景・服薬実態・副作用・観測・支援・転帰や次回確認を
  {"category":カテゴリ,"text":根拠引用中の原文,"details":[{"key":属性,"value":原文値,"evidence":属性の完全一致引用}]}で保持。
  category: demographics|diagnoses|history|course|adl|living|care_level|care_services|care_team|contacts|allergies|devices|preferences|medication_management|nutrition|cognition|adverse_events|observations|followup。
  details.key: drug_name|medication_kind|prescriber|actual_dose|actual_frequency|residual_quantity|missed_doses|symptom|onset|response|outcome|certainty|observation_name|value|unit|measured_on|condition|swallowing|self_management|supporter|support_method|followup|assignee|due_text|observed_on|last_confirmed_on|confirmed_by。
  他院処方・OTC・サプリ、実際の服用量/頻度、残薬/飲み忘れ、副作用の被疑薬・症状・発生日・対応・転帰、
  測定値/単位/測定時期/条件、服薬支援・次回担当/期限/確認者も省略しない。
  全て同じ事実のevidence_quote内の原文に限定し、測定日を投稿日で補完せず、否定・家族・予定・過去・条件を残す。
  現在の確定値・処方の同等性・薬剤との因果関係や支援効果を推測しない。

同一事実の重複説明・任意欄のnull/空配列は省略する。statement/kind/subject_role/polarity/
epistemic/workflow_status/evidence_quote/category_presenceは省略せず、不明は指定のunknown/nullで示す。

"category_presence": 本文に各カテゴリの事実が存在するかの判定。
medication|allergy_intolerance|adverse_drug_event|adherence_administration|
symptom_state|vital_lab|care_event|request_pending|preference|other_observation
の全てに none|one|multiple|ambiguous のいずれかを必ず付けること。

{"facts": [ ... ], "category_presence": { ... }} の形のみ出力。

本文:
<<<
%s
>>>
JSON:"""

# Live formatting may change without rewriting the generation-1 fingerprint input.
_FACT_V2_PROMPT = _FACT_V2_PROMPT_GENERATION1

_FACT_V2_REQUEST_FOLLOWING_PROMPT = _FACT_V2_PROMPT.rsplit("JSON:", 1)[0] + """
request_pendingのみ、次の任意項目も保持してください:
- "request_to"・"request_from": 原文の宛先・依頼者の呼称。根拠がなければunknown
- "due_text"・"condition": 期限原文・条件原文。根拠がなければunknown
- "request_kind": request|question|self_plan|unknown
追加項目の原文も同じ事実のevidence_quoteに含めてください。
相対期限を推測した日付へ変換せず、依頼者や宛先を文脈から補完しないでください。
返信・回答・受領・了承を新しい依頼や臨床対応の完了に変換しないでください。
JSON:"""

_FACT_V2_REPAIR_SUFFIX_GENERATION1 = """
前回この本文から抽出した以下の事実が監査で不合格でした:
%s
同じ本文で全事実を再抽出してください。不合格の事実は、支持されない
主張を削るか、evidenceと一致する形に修正してください。新たな事実の
推測追加は禁止。引用は本文の完全一致のみ。
{"facts": [ ... ], "category_presence": { ... }} の形のみ出力。
JSON:"""

_FACT_V2_REPAIR_SUFFIX = _FACT_V2_REPAIR_SUFFIX_GENERATION1




_CONCISE_STYLE_RULES = """文体:
- claim text は体言止めか短い常体にする。です・ます調、前置き、言い換え、繰り返しを書かない
- 1文に1つの事柄。全角40字前後を目安に、誰・何・いつ・数値・次にすることが分かる短さにする
- 数値・薬剤名・日付・単位、否定・取消・予定・伝聞・本人以外の区別は必ず残す
- 「記録なし」と「対応なし」を混同しない。未取得・取得失敗は明示する
"""

_SUMMARY_PROMPT = """あなたは在宅医療チャット記録の要約器です。対象投稿と同一スレッド文脈、
検証済み事実候補から、全セクション共通のclaim構造を持つJSONのみ出力してください。

ルール:
""" + _CONCISE_STYLE_RULES + """
- 各claimは {"section","text","claim_kind","fact_refs","status","polarity"}
- 一つのclaimは一つの対象・事象・時点。複数薬剤や複数時点は別claimに分割する
- section: medication|status|pharmacy|followup|progress|flow|other
- claim_kind: reported_fact|inference|limitation
- fact_refs: 根拠となる候補の番号(0起き)の配列 — reported_factは必須、空は不可
- reported_fact の根拠となる事実候補が一覧に無い場合、そのclaimは出力しない。
  代わりに limitations に「〜は事実候補なし」と記述する
- claimの内容は fact_refs が指す候補の statement の言い換えに留める。
  候補に無い数値・主体・時制・推測をclaimに追加しない
- 数値・単位・1回量/1日量は参照する原文の表記と対応を保つ。換算や合算を新たに推測しない
- 対象時点の情報として書く（現在の診察結果と断定しない）
- 「対応不要」を既定にしない。未記載は limitations に書く
- 依頼の確認提案は原文の依頼と分け、claim_kind="inference" とする
- 命題評価は別系統の参考信号 — そのまま断定に使わず、claimの真偽は
  必ず本文と事実候補から判断する

対象投稿:
<<<
%s
>>>
同一スレッド文脈:
<<<
%s
>>>
事実候補(番号付き):
%s
命題評価(参考):
%s

{"claims":[...], "limitations":[...]} のみ出力。
JSON:"""

_FORMAT_REPAIR_SUFFIX = """
前回の出力はJSONの形式が不正でした。形式を直して同じ入力から再生成してください。
limitations は文字列だけの配列（補足なしなら []）。object・null・数値を入れない。
claims は根拠候補に対応する主張を重複なくまとめ、必要な事実を省略しない。
原文と事実候補の内容は変えず、JSONを一度だけ出力して閉じてください。
JSON:"""

_FORMAT_REPAIR_REASON_PREFIXES = {
    "json_object_invalid": "\n前回はJSON objectとして読めませんでした。説明文・コードフェンス・途中切れを避け、objectを一度だけ閉じてください。",
    "claims_not_list": "\n前回はclaimsが配列ではありませんでした。claimsは必ず配列にし、0件なら [] にしてください。",
    "claim_not_object": "\n前回はclaimsの要素がobjectではありませんでした。各claimは規定のキーを持つobjectにしてください。",
    "claim_text_invalid": "\n前回はclaimのtextが空または文字列ではありませんでした。各claimのtextは1文字以上の文字列にしてください。",
    "limitations_not_list": "\n前回はlimitationsが配列ではありませんでした。limitationsは必ず配列にし、補足なしなら [] にしてください。",
    "limitations_item_object": "\n前回はlimitationsにobjectが入っていました。limitationsの各要素は文字列だけにしてください。",
    "limitations_item_array": "\n前回はlimitationsに配列が入っていました。limitationsの各要素は文字列だけにしてください。",
    "limitations_item_number": "\n前回はlimitationsに数値が入っていました。limitationsの各要素は文字列だけにしてください。",
    "limitations_item_boolean": "\n前回はlimitationsに真偽値が入っていました。limitationsの各要素は文字列だけにしてください。",
    "limitations_item_null": "\n前回はlimitationsにnullが入っていました。limitationsの各要素は文字列だけにしてください。",
}


def _format_repair_suffix(code=None):
    return _FORMAT_REPAIR_REASON_PREFIXES.get(code, "") + _FORMAT_REPAIR_SUFFIX

_REPAIR_SUFFIX = """
前回の出力は監査で不合格でした。修正点:
%s
同じ入力で全claimを再生成してください。原文を書き換えず、支持されない
表現を削り、落とした候補を拾ってください。
JSON:"""


def _printf_cache_head(template):
    """The fixed leading part of one %-formatted prompt template."""
    head, marker, _tail = template.partition("%s")
    if not marker or not head:
        raise RuntimeError("semantic_prompt_contract")
    return head


# Fixed leading sections shared by semantic cloud calls.  The request-following
# and repair variants keep these same heads; only the input or suffix changes.
_CLOUD_CACHE_HEADS = tuple(dict.fromkeys((
    _printf_cache_head(_FACT_PROMPT),
    _printf_cache_head(_FACT_V2_PROMPT),
    _printf_cache_head(_SUMMARY_PROMPT),
)))


def _facts_brief(facts: list) -> str:
    lines = []
    for i, f in enumerate(facts):
        lines.append(f"{i}. [{f['kind']}/{f['status']}/{f['polarity']}] "
                     f"{f['statement']}"
                     + (f"（{f['time_text']}）" if f.get("time_text") else ""))
    return "\n".join(lines) or "(なし)"


def _verdicts_brief(verdicts: dict) -> str:
    """Jev proposition verdicts rendered as a reference signal for the
    writer — advisory context, never forced truth (§15.3)."""
    lines = []
    for pid, v in (verdicts or {}).items():
        label = (jev.PROPOSITIONS.get(pid) or jev.OPTIONAL_PROPOSITIONS.get(pid)
                 or {}).get("label_ja", pid)
        lines.append(f"{pid} {label}: {v.get('verdict', '?')}")
    return "\n".join(lines) or "(なし)"


# Safety ceiling for one local-LLM prompt. Above it the model's context
# window could silently drop input — an oversize target is flagged
# input_oversize -> NEEDS_REVIEW instead of being chopped (§12.3).
# Sized for the deployed -c 49152 -np 3 layout (16384 tokens/slot):
# CJK-dense text can approach 1 token/char, so 12000 chars keeps the
# prompt under the slot window with headroom for the output budget.
PROMPT_CHAR_LIMIT = 12000
OVERSIZE_LIMITATION = "入力過大のため要約なし"
OUTPUT_OVERLONG_LIMITATION = "出力過長のため要約なし"


def attachment_limitation(count: int) -> str:
    return f"添付{count}件・内容未解析。"


def _oversize_stub(bundle: dict, target_id: int) -> dict:
    """Terminal no-claims summary for a prompt the slot context cannot
    hold — audit flags _input_oversize -> NEEDS_REVIEW, never a silent
    partial PASS."""
    return {"summary_id": f"sum_{bundle['bundle_id']}",
            "input_bundle_id": bundle["bundle_id"],
            "schema_version": SCHEMA_VERSION,
            "target_message_id": target_id,
            "claims": [],
            "limitations": [OVERSIZE_LIMITATION],
            "code_limitations": [OVERSIZE_LIMITATION],
            "audit_status": "pending", "_input_oversize": True}


def _output_overlong_stub(bundle: dict, target_id: int) -> dict:
    """Terminal no-claims summary after the bounded output budget is exhausted."""
    return {"summary_id": f"sum_{bundle['bundle_id']}",
            "input_bundle_id": bundle["bundle_id"],
            "schema_version": SCHEMA_VERSION,
            "target_message_id": target_id,
            "claims": [],
            "limitations": [OUTPUT_OVERLONG_LIMITATION],
            "code_limitations": [OUTPUT_OVERLONG_LIMITATION],
            "audit_status": "pending", "_output_overlong": True}


def summarize(llm_fn, bundle: dict, target_id: int, facts: list,
              verdicts: dict, feedback: list | None = None,
              deadline: float | None = None,
              return_reason: bool = False, *, error_out: dict | None = None,
              format_repair: bool = False):
    """Local-LLM summary in the common Claim schema. Jev verdicts are
    context for the writer, never forced truth (§15.3). The FULL target
    body and thread context are passed untruncated; if the prompt would
    exceed PROMPT_CHAR_LIMIT no model call is made and the result is a
    stub flagged _input_oversize (audit forces NEEDS_REVIEW — never a
    silent partial PASS).

    ``return_reason=True`` preserves the normal result while identifying a
    deadline/resource wait versus an unsuccessful model response.  Existing
    callers keep the original ``dict | None`` return shape by default.
    ``error_out`` receives a fixed validation code, never response content."""

    if error_out is not None:
        error_out.pop("code", None)
        error_out.pop("llm_failure", None)
        error_out.pop("llm_failure_detail", None)

    answered = [False]

    def result(value, reason: str | None = None, validation_code=None):
        if error_out is not None and validation_code is not None:
            error_out["code"] = validation_code
        if validation_code is not None and answered[0]:
            import semantic_transport
            semantic_transport.record_cloud_validation_failure(validation_code)
        return (value, reason) if return_reason else value

    target = next((m for m in bundle["members"]
                   if m["message_id"] == target_id), None)
    if target is None:
        return result(None, "invalid")
    inputs = [{"message_id": m["message_id"], "text": m["body_original"],
               "posted_at": m["posted_at"], "sender": m["sender"],
               "unparsed_attachment_count": len(m.get("attachments", []))}
              for m in bundle["members"]]
    target_input = next(m for m in inputs if m["message_id"] == target_id)
    ctx = json.dumps([m for m in inputs if m["message_id"] != target_id],
                     ensure_ascii=False)
    prompt = _SUMMARY_PROMPT % (json.dumps(target_input, ensure_ascii=False),
                                ctx, _facts_brief(facts),
                                _verdicts_brief(verdicts))
    if format_repair:
        prompt += _format_repair_suffix(format_repair if isinstance(format_repair, str) else None)
    elif feedback:
        prompt += _REPAIR_SUFFIX % "\n".join(feedback[:10])
    if deadline is not None and time.monotonic() > deadline:
        return result(None, "deadline")
    if len(prompt) > PROMPT_CHAR_LIMIT:
        return result(_oversize_stub(bundle, target_id))
    import semantic_transport
    failure_before = semantic_transport.llm_failure_state()
    try:
        kwargs = {"max_tokens": semantic_transport.LLM_SUMMARY_MAX_TOKENS} \
            if runtime.accepts_keyword(llm_fn, "max_tokens") else {}
        response = llm_fn(prompt, **kwargs)
        failure_after = semantic_transport.llm_failure_state()
        if error_out is not None and response is None \
                and failure_after[0] != failure_before[0]:
            error_out["llm_failure"] = failure_after[1]
            error_out["llm_failure_detail"] = failure_after[2]
    except runtime.LLMRejected:
        # the backend refused the prompt (context window) — same
        # terminal oversize outcome as the local char gate, reached
        # without burning a retry on an input that can never pass
        return result(_oversize_stub(bundle, target_id))
    answered[0] = isinstance(response, str)
    if deadline is not None and time.monotonic() > deadline:
        return result(None, "deadline")
    raw = json_answer_object(response)
    if raw is None:
        return result(None, "model", "json_object_invalid")
    claims_in = raw.get("claims")
    if not isinstance(claims_in, list):
        return result(None, "model", "claims_not_list")
    claims = []
    for i, c in enumerate(claims_in):
        if not isinstance(c, dict):
            return result(None, "model", "claim_not_object")
        text, section = c.get("text"), c.get("section")
        kind = c.get("claim_kind", "reported_fact")
        refs = c.get("fact_refs")
        if not isinstance(text, str) or not text.strip():
            return result(None, "model", "claim_text_invalid")
        if section not in CLAIM_SECTIONS:
            section = "other"
        if kind not in CLAIM_KINDS:
            kind = "reported_fact"
        if not isinstance(refs, list):
            refs = []
        refs = [r for r in refs
                if type(r) is int and 0 <= r < len(facts)]
        # a reported_fact without evidence is INV-07's exact failure —
        # keep it flagged so the audit can fail it, never drop silently
        ev_refs = sorted({e for r in refs
                          for e in facts[r]["evidence_refs"]})
        claims.append({
            "claim_id": f"claim_{target_id}_{i}",
            "section": section, "text": text.strip(),
            "claim_kind": kind, "fact_refs": refs,
            "evidence_refs": ev_refs,
            "status": c.get("status") if c.get("status")
                      in FACT_STATUSES else "not_stated",
            "polarity": c.get("polarity") if c.get("polarity")
                        in POLARITIES else "uncertain"})
    limitations = raw.get("limitations", [])
    if limitations is None:
        limitations = []
    elif isinstance(limitations, str):
        limitations = [limitations]  # preserve the whole supplement, never discard it
    if not isinstance(limitations, list):
        return result(None, "model", "limitations_not_list")
    for item in limitations:
        if not isinstance(item, str):
            # Fixed JSON type only; never disclose keys or values.
            code = {dict: "object", list: "array", type(None): "null",
                    bool: "boolean", int: "number", float: "number"}.get(
                        type(item), "unknown")
            return result(None, "model", f"limitations_item_{code}")
    code_limitations = []
    attachment_count = sum(len(m.get("attachments", [])) for m in bundle["members"])
    if attachment_count:
        disclosure = attachment_limitation(attachment_count)
        limitations.append(disclosure)
        code_limitations.append(disclosure)
    return result({"summary_id": f"sum_{bundle['bundle_id']}",
                   "input_bundle_id": bundle["bundle_id"],
                   "schema_version": SCHEMA_VERSION,
                   "target_message_id": target_id,
                   "claims": claims, "limitations": limitations,
                   "code_limitations": code_limitations,
                   "audit_status": "pending"})
