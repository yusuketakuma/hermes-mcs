"""解析結果の採用方法（fact-source）と Jev 追加解析の評価（jev-value）の設定コマンド。"""
from __future__ import annotations

import json
import math
import os

import mcs_util
from mcs_config import validate_config
from mcs_util import REPO
from safe_io import read_regular_nofollow
import semantic_transport
from setup_config_snapshot import (
    _init_split_changes,
    _init_split_snapshot,
    _locked_current_state,
    _publish_split_config,
)

G6_CRITERIA_PATH = os.path.join(REPO, "evaluation", "g6-criteria-v2.json")
EVALUATION_INPUT_BYTES = 8 * 1024 * 1024


def _evaluation_input(path) -> bytes:
    """Read one complete bounded evaluation file without following links or FIFOs."""
    raw = read_regular_nofollow(path, EVALUATION_INPUT_BYTES, ValueError)
    if len(raw) > EVALUATION_INPUT_BYTES:
        raise ValueError("evaluation_input_too_large")
    return raw


def _shipped_g6_criteria() -> tuple[dict, str]:
    """The shipped G6 criteria, normalized and hashed exactly as
    semantic_evaluation embeds them in a report (criteria_sha256)."""
    import semantic_evaluation
    import semantic_evaluation_records
    with open(G6_CRITERIA_PATH, encoding="utf-8") as f:
        criteria = semantic_evaluation_records.validate_criteria(json.load(f))
    return criteria, semantic_evaluation.criteria_sha256(criteria)


def cmd_fact_source(args, *, conf_path) -> int:
    """Set semantic.fact_source with an evidence gate for ``canonical``.

    Production promotion is pinned: ``--gate-evidence`` must be a
    semantic_evaluation report scored against the shipped G6 criteria
    (criteria_sha256 match) whose gate passed with no reasons on at
    least min_human_labels human-labelled cases.  Synthetic, failing or
    foreign-criteria reports can never mint the token, and the written
    config is validated fail-closed before it lands.
    """
    import config_edit
    import safe_io
    split_initial = None
    try:
        if mcs_util._provider_config_active(conf_path):
            cfg, split_initial = _init_split_snapshot()
            base = None
        else:
            try:
                os.lstat(conf_path)
            except FileNotFoundError:
                base, cfg = None, {}
            else:
                raw_config, base = config_edit._snapshot(conf_path)
                cfg = config_edit._parse(raw_config)
            if mcs_util._provider_config_active(conf_path):
                raise config_edit.ConfigConflict('config_changed')
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        print("解析結果の採用方法: config.json を読み取れないため保存していません。設定を確認してください")
        return 1
    existing_sem = cfg.get("semantic")
    if existing_sem is not None and not isinstance(existing_sem, dict):
        print("解析結果の採用方法: config.jsonのsemanticの形式が不正です。"
              "変更前にファイルを修正してください")
        return 1
    sem = cfg.setdefault("semantic", {})
    source = args.fact_source
    if source == "canonical":
        if not args.gate_evidence:
            print("検証済み解析結果の採用には--gate-evidenceが必要です "
                  "（人が正解を付けた評価で合格した"
                  "semantic_evaluationレポート）")
            return 1
        try:
            raw = _evaluation_input(args.gate_evidence)
            from semantic_candidate import strict_json
            report = strict_json(raw)
        except (OSError, ValueError, RecursionError) as e:
            print(f"評価証拠を読み取れません。指定ファイルを確認してください（{type(e).__name__}）")
            return 1
        gate = report.get("gate") if isinstance(report, dict) else None
        provenance = report.get("label_provenance") \
            if isinstance(report, dict) else None
        human = provenance.get("human", 0) \
            if isinstance(provenance, dict) else 0
        if not isinstance(report, dict) \
                or not report.get("schema_version") \
                or not isinstance(gate, dict) or gate.get("pass") is not True \
                or gate.get("g6_eligible") is not True \
                or type(human) is not int or human < 1:
            print("人が正解を付けたデータでの評価に合格していません。採用条件を満たす評価証拠が必要です")
            return 1
        try:
            criteria, criteria_sha = _shipped_g6_criteria()
        except Exception as e:
            # the gate cannot be judged without its criteria — fail closed
            print(f"配布されているG6評価基準を読み取れません "
                  f"({type(e).__name__}: {e})")
            return 1
        reasons = gate.get("reasons")
        problem = None
        if report.get("criteria_sha256") != criteria_sha \
                or report.get("criteria_version") != criteria["version"]:
            problem = ("配布されているG6評価基準での採点ではありません "
                       f"({os.path.relpath(G6_CRITERIA_PATH, REPO)})")
        elif human < criteria["min_human_labels"]:
            problem = (f"人が正解を付けたデータは{human}件で、必要件数に達していません。必要件数: "
                       f"{criteria['min_human_labels']}")
        elif not isinstance(reasons, list) or reasons:
            problem = "評価の不合格理由が残っています"
        if problem:
            print(f"評価証拠を受け付けられません。評価条件を確認してください（詳細: {problem}）")
            return 1
        from semantic_candidate import promotion_problem, token, record_approval
        sem["fact_source"] = source
        try:
            problem = promotion_problem(cfg, report)
        except (ValueError, TypeError, KeyError, OSError, AttributeError):
            problem = "invalid_report"
        if problem:
            print(f"評価証拠を受け付けられません。評価条件を確認してください（詳細: {problem}）")
            return 1
        if (getattr(args, 'confirm_human', False) is not True
                or getattr(args, 'reason', None) != 'reviewed_sealed_holdout'):
            print('人による確認と理由の指定が必要です: --confirm-human --reason reviewed_sealed_holdout')
            return 1
        sem["fact_source_evidence"] = report
        sem["fact_source_gate"] = token(cfg, report)
    else:
        sem.pop("fact_source_gate", None)
        sem.pop("fact_source_evidence", None)
        sem.pop("fact_source_approval", None)
    sem["fact_source"] = source
    approval_attempted = False
    publication_started = False
    try:
        # Match the former writer's ability to create a missing parent directory.
        os.makedirs(os.path.dirname(conf_path) or ".", exist_ok=True)
        with config_edit._edit_lock(conf_path) as lock_fd:
            current_state = _locked_current_state(split_initial, base)
            current_state()
            if source == "canonical":
                approval_attempted = True
                try:
                    sem['fact_source_approval'] = record_approval(cfg, report)
                except (OSError, ValueError, TypeError, RecursionError):
                    print("承認記録の保存結果を確認できません。設定は保存していません。"
                          "承認記録を確認してください")
                    return 1
            # The canonical validator requires the separate approval receipt.
            errors, _ = validate_config(cfg)
            sem_errors = [e for e in errors
                          if e.startswith(("config: semantic", "semantic:"))]
            if sem_errors:
                print("意味解析の設定に誤りがあるため設定は保存していません。修正してください: "
                      + "; ".join(sem_errors)
                      + ("。承認記録が保存された可能性があります" if approval_attempted else ""))
                return 1
            body = json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n'
            if len(body.encode("utf-8")) > mcs_util.CONFIG_MAX_BYTES:
                raise ValueError("config_too_large")
            current = current_state()
            if split_initial is not None:
                prepared = _init_split_changes(split_initial[1], cfg)
                publication_started = True
                _publish_split_config(current, prepared, lock_fd, origin='setup_fact_source')
            elif base is None:
                publication_started = True
                safe_io.publish_new_bytes(conf_path, body.encode("utf-8"))
            else:
                def write_checked(handle):
                    handle.write(body)
                    current_state()
                publication_started = True
                safe_io.atomic_write(conf_path, write_checked, 0o600,
                                     tmp_prefix=".svc.", makedirs=False)
    except config_edit.ConfigConflict:
        print("設定が変更されたか、別の設定保存が進行中のため設定は保存していません。"
              + ("承認記録が保存された可能性があります。" if approval_attempted else "")
              + "設定を確認してから再実行してください")
        return 1
    except (OSError, ValueError, TypeError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        print(("設定の保存結果を確認できません。" if publication_started else "設定は保存していません。")
              + ("承認記録が保存された可能性があります。" if approval_attempted else "")
              + "設定を確認してから再実行してください")
        return 1
    print(f"解析結果の採用方法を保存しました: semantic.fact_source = {source}"
          + (f"（評価証拠の識別子: {sem['fact_source_gate']}）"
             if source == "canonical" else ""))
    return 0


def cmd_jev_value(args, *, home) -> int:
    """Run the Jev incremental-value evaluation over a labelled bench
    corpus and write the evidence report.

    The run uses the configured local LLM for extraction and a real Jev
    client when TYPESAFE_API_KEY is set; without it the audit cannot be
    evaluated and the report honestly records evaluated=False — never a
    synthetic pass."""
    import semantic_jev as jev
    import semantic_evaluation
    if not math.isfinite(args.deadline) or args.deadline <= 0:
        print("追加解析の評価: 制限時間は0より大きい有限の数値で指定してください")
        return 1
    try:
        raw = _evaluation_input(args.cases)
        payload = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        print("追加解析の評価: 評価ケースを読み取れません。指定ファイルを確認してください")
        return 1
    cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(cases, list) or not cases:
        print("追加解析の評価: ファイルにcasesのリストがありません")
        return 1
    if not semantic_evaluation.bundled_synthetic_cases(cases):
        print("追加解析の評価: 配布されている完全合成の評価ケースを使用してください")
        return 1
    from contextlib import nullcontext
    key = jev.api_key(home)
    context = (jev.live_client(key, operation="jev_value", root=home) if key else nullcontext(None))
    try:
        with context as jev_client:
            report = semantic_evaluation.evaluate_jev_incremental(
                cases, semantic_transport.llm_chat, jev_client, deadline_s=args.deadline)
    except jev.JevError as error:
        print("追加解析の評価: Jevの利用条件を確認してください（" + error.kind + "）")
        return 2
    report["cases_source"] = os.path.basename(args.cases)
    report["label_provenance"] = {"human": 0,
                                  "synthetic": len(cases)}
    try:
        semantic_evaluation.write_report(args.out, report)
    except OSError as e:
        print(f"追加解析の評価: レポートを保存できません。保存先を確認してください（{e}）")
        return 1
    audit = report["audit"]
    print(f"追加解析の評価: ケース数={report['cases']} "
          f"評価済み={report['evaluated']} "
          f"ルールで検出={audit['deterministic_findings']} "
          f"Jevで追加検出={audit['jev_incremental_findings']} "
          f"-> {args.out}")
    return 0 if report["evaluated"] else 2
