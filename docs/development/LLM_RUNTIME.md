# 推論経路と処理結果の所有者

この文書は開発候補のコードにある推論経路、状態と保存の境界を説明します。
実機の稼働状態や生成品質を保証する文書ではありません。情報の送信先と許可は
[SECURITY](../../SECURITY.md)、配置と起動引数は
[スケジューリング構成](../../deployment/launchagents/README.md#3レーン構成)、
評価の受入は[意味解析の評価](../specs/semantic-evaluation.md)と
[封印候補の昇格](../specs/SEALED_CANDIDATE_EVALUATION.md)が正本です。

## 呼出しから保存まで

| 処理 | 呼出し・入力の所有者 | 検証・保存の所有者 |
|---|---|---|
| 投稿の構造化抽出 | [extract_llm](../../mcs/extract/llm/extract_llm.py)の互換入口から[extract_llm_prepare](../../mcs/extract/llm/extract_llm_prepare.py)・[extract_llm_context](../../mcs/extract/llm/extract_llm_context.py)が原文、ルールのヒント、必要な参考文脈を構成 | [extract_validation](../../mcs/extract/llm/extract_validation.py)がschemaと原文根拠を検証し、[extract_quality](../../mcs/extract/llm/extract_quality.py)が修復・置換の可否を判断。claim・lease・失敗記録は[extract_llm_errors](../../mcs/extract/llm/extract_llm_errors.py)、carryは[extract_llm_carry](../../mcs/extract/llm/extract_llm_carry.py)、checkpoint・artifact保存は[extract_llm_store](../../mcs/extract/llm/extract_llm_store.py)で、[extract_llm_runner](../../mcs/extract/llm/extract_llm_runner.py)が1回の処理を統括 |
| 意味解析・修復 | [semantic_extraction](../../mcs/semantic/semantic_extraction.py)等が入力を構成し、[semantic_transport](../../mcs/semantic/semantic_transport.py)が形式probeと通信状態を所有 | [semantic_drain](../../mcs/semantic/semantic_drain.py)がjobのclaim・予算・保存・公開を統括。QCと候補承認は別の契約 |
| 患者コンテキスト作成 | [patient_context_refresh](../../mcs/patients/patient_context_refresh.py)が一患者の根拠と差分を選択 | 同moduleがsource/config/scanの現行性を保存直前に再確認し、患者単位のartifactを原子的に置換 |
| 推論版と全件再処理 | [inference_version](../../mcs/core/inference_version.py)が推論版を定義し、既存workerが保存済み対象を有限件ずつ列挙 | [semantic_drain](../../mcs/semantic/semantic_drain.py)が既存の予約・進捗で各段階の現行性を確認。原文消失や保留を成功へ変換しない |
| 時系列と現在状態の投影 | [patient_context_projection](../../mcs/patients/patient_context_projection.py)が根拠付きfactと依存喪失の記録を受け取る | 通信・DB書込みを行わない判断処理。保存と公開はcontext刷新・rollupの各所有者が行う |
| 根拠が失われた場合の保全 | [inference_dependency_loss](../../mcs/core/inference_dependency_loss.py)が原文・派生物の破棄前に依存を捕捉 | 呼出元の既存transactionで、本文・引用・用量を含まない記録を保存。読取りでは現在状態への誤昇格を防ぎ、削除された原典の代わりに使わない |
| 任意の意味チェック・抽出監査 | [semantic_jev](../../mcs/semantic/semantic_jev.py)が固定Jevモデルの通信・応答契約を所有し、[semantic_local_jev](../../mcs/semantic/semantic_local_jev.py)が同じ設問・応答検証のローカルopt-in実装を持つ | drainのscope・予算・pause・回路と、各評価/QCの根拠検証を通して結果を保存。外部Jev固有の認証・日次予算・回路はTypeSafeへの送信にだけ適用する |

共通のローカル通信は[local_llm](../../mcs/llm/transport/local_llm.py)、
短命子プロセスによるHTTPの期限・kill/reap・環境隔離・応答上限は
[bounded_http](../../mcs/core/bounded_http.py)が所有します。
借用したDBを通信層がcloseしたり、推論成功だけで公開済みにしたりしません。

[推論v1.0のルールと再処理契約](../specs/inference-engine-v1.md)は独立した開発候補の仕様です。合成検証、実生成の評価、全対象の再処理、公開の受入を分けて管理します。

再処理の進捗は既存の`semantic_sched`に保存します。`source_epoch`は原典・権限、`analysis_epoch`は採用した解析・患者要約・集約の証拠、`job_state_epoch`は実際のjob状態遷移を追跡します。最後の値は待機の再確認に使い、推論の意味、試行回数、通知資格を変更する世代にはしません。状態変更と値の更新は同じtransactionで行います。

走査中は上限IDとcursorを保持し、新着や解析の採用ごとに先頭へ戻しません。後続の対象は次の有限範囲で処理します。同じ入力で評価済みのjobは、患者全体の完了証拠が不足するだけで再投入しません。入力と進捗が同じ待機中は全件を再走査せず、保留・停止・失敗・復元不能な根拠の不足を理由別に保持します。新着が無限に続く条件で全体完了を保証するものではありません。

## レーンとadmissionは別の契約

レーン1/2/3は`local_llm.LANES`のwire `id_slot` 0/1/2です。
背景レーン2/3は1つのturn lockで交代します。処理順、plistとwrapperの正本は
[3レーン構成](../../deployment/launchagents/README.md#3レーン構成)を参照してください。

共有brokerは `config.json` の `local_llm.admission: true`（または従来の環境変数 `MCS_LLM_ADMISSION`）によるopt-inです。
受付を再開する`open_epoch`の呼出元が本番コードにまだないため、有効にすると全推論が待機したままになります。
それまでは`mcs_setup check`が有効化をエラーとして報告します。
[llm_admission.DEFAULT_ROUTES](../../mcs/llm/admission/llm_admission.py)では、MCSのextract・semantic・患者コンテキスト・QC・benchは
`BACKLOG`、Hermes対話等は`RT`へ束縛されます。レーン1という名前からbrokerの`RT`や有効状態を推測しません。
送信後のtimeoutや`unknown`はbackendの終了証拠と区別し、permitを無条件に再利用しません。

## 生成と再試行の上限

以下はコードの既定値であり、各呼出しはjob全体の残予算でも制限されます。

| 呼出し | timeout | 出力上限 | 正本 |
|---|---|---|---|
| 投稿抽出の単発 | 300秒 | 1600 tokens | `extract_llm.TIMEOUT / MAX_TOKENS` |
| semanticの通常呼出し | 600秒 | 4096 tokens | `semantic_transport.LLM_TIMEOUT / LLM_MAX_TOKENS` |
| 患者コンテキストの一呼出し | 300秒 | 1600 tokens | `patient_context_refresh.CALL_SECONDS`と呼出し引数 |

モデル・endpointは呼出元の設定と`local_llm.resolve()`から解決します。
`temperature=0`だけで実生成が完全に決定的になるとは扱いません。
長文は全区間をchunkで処理し、参考contextを原文evidenceへ付け替えません。

投稿抽出は`json_schema → json_object → plain`、semanticは`json_object → plain`の
形式probe・降格経路を持ちます。probeのbusyを形式拒否として固定しません。
投稿抽出の`--batch`既定は0（単発）です。明示した`--batch K`では条件を満たす入力をまとめますが、
各itemの原文照合を省かず、欠落や無効itemは既存の残予算内で単発処理します。
schemaの正本は[extract_schema](../../mcs/extract/llm/extract_schema.py)です。

修復・再抽出は品質判断と回数・残予算の上限を持ちます。原文が裏付ける否定や他者情報を
失う置換は`held_prior`で止めます。この保留は、抽出世代・患者コンテキスト版・推論エンジン版か、手で上げる `extract_llm_source_contract.HOLD_EPOCH` が変わると解除され、それ以外の更新では残ります。抽出結果を決める実装（`_HOLD_SOURCES`）を変更したときは、保留した投稿の結果が変わり得る場合だけ `HOLD_EPOCH` を上げます（`tests/extract/test_attachment_contract_generation.py` が変更ごとに判断を求めます）。保存ロック待ちの完成結果はclaimと世代へ束縛して保持し、
原文変更・lease喪失時は解放します。患者コンテキストは終日処理で、JST 00:00が作業日の境界です。日付をまたぐ処理も単位の期限内で継続します。

## Jevと評価の境界

通常の意味チェック・監査は`semantic.mode`とscopeを満たした場合に呼び出します。既定の`semantic.judge=jev`では認証・施設の確認・日次予算等も条件です。`semantic.judge=local`は同じ設問形と応答検証をローカルLLMで行うopt-inで、TypeSafeへは送らず、実モデルでのJev同等性が確認されるまで既定ではありません。
`semantic.extract_qc="annotate"`は抽出結果へ注記し、裏付け不足等の後続再抽出は1回目をローカル1回行います。
その結果の再監査でも指摘が残る投稿は、処理先に関係ない共通の段で2回目の自動再抽出を行います。通常の抽出処理はローカルで行い、保存済み投稿の再抽出の再開期間中だけ、既存の`reextract`経路と
その送信条件（費用上限・停止・施設の確認・scope・履歴範囲・`held_prior`・QCの60日範囲）を満たす場合はクラウドでも行えます。
クラウドへ送る場合の上限はAPI要求1回ではなく本文（`content_hash`）1つにつき1回で、分割chunkと修正要求も同じ1回に含まれます。通常の再抽出としてその本文をクラウドへ送ったことがある場合は2回目をクラウドへは送らず、共通の段でローカルが行います。
2回目をクラウドへ送る場合は有料の要求（chunk・修正要求）ごとに、その送信予約と同じtransaction（`usage_reserver`の`on_reserved_tx`）で`extract_cloud_attempt_v1`（`state:"open"`、監査された抽出のid・source revision・契約・`reservation_id`を束縛）を記録し、その記録を含めて2回目の条件（`_qc_cloud_followup_sql`: 最新の監査が1回目の結果を指摘し続け、人の誤り報告がなく、本文のクラウド送信枠が残っている）・現在の本文hash・QCの60日範囲・契約の一致を満たさなければ予約ごと取り消します。
保留（`held_prior`）・error retry等のレーンの他の条件はselectionとclaimの`cloud_lane_sql`だけが判定し、予約ごとには再判定しません（列は`_selection_sql`の計算列で、予約のtransactionへ持ち込むと選択の問い合わせ全体を繰り返すため）。
最初の予約の前に上限等で止まった場合は記録が残らず、次の機会にはそのときの選択で始めます。
採用・保留は抽出の書込みと同じtransactionで、送信後の既知の失敗（`cloud_validation_failed`等）は単独で`state:"closed"`を追記します（開いた記録がない2回目は閉じません）。
上限・停止による送信前の拒否で止まった回は開いたまま残り、保存済みchunkを再利用して続きだけを送ります（送信済み・結果不明の要求は会計側の重複防止で再送しません）。
契約は`cloud_profile_contract.route_contract`（送信先と、`backlog`・`quality_repair`の各profileのmodel・effort・profile・max_tokens）で、再開・送信の可否は`cloud_profile_contract.resolve_contract`だけが決めます。
設定自体の誤りは`cloud_config`だけで判定し、`auto`がいま選ぶ送信先（とそのmodelの適合）では判定しません。どちらもprofileを契約の送信先自身の設定から読みます（`_contract_config`: 分割したprovider設定では実行時の設定が自動選択した送信先のprofileしか持たないため、`load_config_checked(provider=...)`でその送信先の検証済み設定を組み立てます。読めない・代替の設定は`waiting`）。
`usable`ならその送信先のsettings・key・selectionを返し、`CloudInferenceUnit(pin=...)`はclient作成・送信前guard・`request_send_block_reason`・予約のすべてでそれを使い、`provider_order`の順位や予算による切替をしません（修正要求のchildも同じ契約の`quality_repair`で送ります）。
pinしたunitのscope（`scope_generation(cfg, pin)`）は送信先の選択の代わりに契約を含むので、優先順位を変えても保存済み応答の束縛は変わりません。
`waiting`（設定・施設の確認記録・鍵fileの読取り不能、読めない設定の代わりの`{}`や`provider_unavailable`の設定（`config_unavailable`）、確認待ちの記録、mode、送信先の誤りが費用上限の欠落（`cost_limit_required`）だけの設定（下記の`gone`に当たればそちらが優先）、prepareでは期間・停止・circuit・価格・上限）では送らずに開いたまま待ちます。
各記録は監査の指摘内容の digest（`notes`、`_qc_notes_digest`）も束縛します。保存済みの有料応答は送ったpromptで証明され、promptは指摘内容を含むので、新しい監査が指摘内容を変えた回は送らず（prepareと予約時のhookが拒否）、抽出のpassが閉じて確認候補にします。同じ指摘内容の再監査では続行します。
`gone`は読み取れた設定・確認記録・鍵fileが契約を提供しなくなったとき（別の送信先の明示、`provider_order`からの除外、記録した施設の確認からの除外、鍵の削除、profileの変更）で、prepareは送らず、抽出のpassごと（cloudのon/offやcloud workerの有無に関係なく）`_end_withdrawn_cloud_attempts`が回を閉じて確認候補にします（投稿がQCの60日範囲を出て選択が再開しなくなった回も同じく閉じます。検証できた設定`load_config_checked(wait=False)`でだけ判定し、読めない・更新中のpassでは待たずに閉じません。run lockを取った後、書込みtransactionの前に設定・確認記録・監査を読み直して判定し直し、各transactionの中ではまだ開いているかの確認と書込みだけを行います。見つけたときだけstale GCと同じ短い待ち時間でwrite lock・SQLiteの書込み待ち・SQLを区切り、取れなければ次のpassへ回します）（保存済みchunkと支払済み応答は契約に束縛されるため、別モデルでは再度支払うことになる）。
pinしないunitの送信先の選択は従来どおりです。ただし`provider: auto`で、選んだ送信先が認証・支払いで停止している（`cloud_provider_stop`、`model`列に送信先名、`cloud-llm resume`だけが閉じる）か、範囲が不明な失敗からアカウント全体の停止とみて一時停止している（同じ行の`failure_class:"account_suspected"`、期限付き）ときは、`resolve_profile(ordered=True, ledger)`が`provider_order`の他の送信先を`route_contract`と`resolve_contract(wait=False)`で順に判定し、最初の`usable`のselectionを返します（鍵・施設の確認・mode・停止・上限は既存の判定だけで決まり、中立のcloud_circuit行・停止スイッチ・上限では切り替えません）。`CloudInferenceUnit`はsettingsと違う送信先のselectionを受け取ると、その送信先の`route_contract`をpinとしてpinの経路で送ります。送信中のpinしないunitは別送信先のselectionを採用しません。確認済みの成功応答は、応答した送信先に今の設定が割り当てる契約（`cloud_profile_contract.answer_current`。送信先のmodelとeffort）が変わったときだけ再処理の例外にし、そのときは新しい処理を受け持つ送信先で送ります。順序・停止・切替だけでは例外にしません（`repeat_success`）。添付ページの保存済み応答（`attachment_extraction.stored`）も同じ関数で判定します。書込み待ちで残した支払済み応答の記録（`attachment_paid_results.replay`）は、契約が変わっても応答を処分せずに記録します（処分した要求は同じpromptで二度と送れないため）。処分するのは、ページの元データが変わったときと、そのページが対象から外れたときだけです。ただし、順序・停止・切替で再送も待ちも起こさないのは保存済みの応答だけです。支払済みで保存前の応答の回収（`cloud_usage_record.recover_response`と`attachment_cloud_identity.recovery_rows`）はscopeの完全一致を求め、送信中のpinしないunitは`provider_order`を含む`scope_generation`で`changed_scope`を判定します。そのため、送信中・保存前に`scope_generation`のキー（`provider_order`や`project_ids`の追加を含む）を変えると、その添付は待ち続けます。二重払いや予算の迂回は起きず、設定を戻せば保存前の応答は回収されます。処分済みの応答は戻りません。モデル・effortの変更で再処理するのは添付だけで、投稿の抽出は`cloud_completion_any`がどの対応契約の結果も完了とみなすため再処理しません。患者コンテキストは別送信先の応答も`provider`を経路の送信先のまま保存し、実際の送信先を`sent_provider`に残すので、署名・`route_accepts`・`cloud_summary_needed`は変わりません。
修正要求は開始（`started`）をcheckpointへ保存してから送り、再開した処理は`started`のchunkへ修正を送り直しません（`extract_llm_engine`）。
修正の応答を保存した直後に中断した回は、その応答を採用せずchunkの最初の応答を`dispatch_unknown`（要確認）として確定し、修正は二重に支払いません。
通常の再抽出も採用・保留・送信後の既知の失敗で`purpose:"backlog"`の閉じた記録を残します。記録は会計の保存期間（`CLOUD_USAGE_KEEP_S`）と無関係に削除されません。
本文が同じ記録が1つでもあれば（開いた回は同じ抽出・同じrevisionのときだけ続行）、記録が`reservation_id`で指さない`reextract`送信予約（記録を残さない送信。予約した時点の本文がいまの本文だったもの、つまり本文をA→B→Aと戻した場合の以前のAの期間の予約を含む）とともに送信済みとみなします（`cloud_attempt_spent_sql`、claim時も`cloud_lane_sql`を再適用）。
投稿者名等だけのsource更新は本文を変えないので再送しません。
現在の世代で`qc_fix`を持つ投稿は通常の再抽出として送りません。人の報告と世代更新の再抽出は対象外です。
`meta.qc_fix.attempt`はローカル・クラウドどちらの2回目でも`2`を記録し、記録のない既存の`qc_fix`は1回目として扱います。ローカルの2回目が失敗した場合も、従来の1回目と同じく監査された抽出へ`attempt:2`・`applied:false`を記録して確定します。
クラウドの2回目で送信後に失敗した場合はローカルで再実行せず、抽出を書き直さないので現在の監査がその抽出を指したまま残り、終了した`extract_cloud_attempt_v1`を証拠に`mcs view qc`の確認候補に出します。
コードの既定の外部Jevモデルは`jev-1.14.0`で、応答モデル不一致を拒否します。使う外部モデルは`semantic_jev.resolve_model`が`semantic.model`から1か所で決め、Jevへの要求・`policy_fingerprint`（したがって`execution_generation`）・`candidate_fingerprint`・手動の診断（`live_client`の既定）・成果物と利用記録の`model`がその値（`semantic_jev.model_in_use(scfg)`）を使います。`semantic.judge=local`では`model_in_use`が`local-jev/`にローカルモデル名を連ねた識別値を返し、外部Jevの成果物と混ぜません。`semantic.model`がない、既定と同じ、または以前の版が固定していたID（`JEV_RETIRED_PINS`）なら既定を使い、別の固定版ID（`jev-X.Y.Z`）ならその版を使います。`latest`などの別名や形式の違うIDは設定誤りとして意味解析を止めます。モデルは自動で切り替えません（AT-064）。`mcs_setup.py check`は外部Jevを使う設定では1日1回までJevのモデル一覧を取得して（日次上限に数えます。`jev_available`の条件を予約後の送信直前にも確かめます。`semantic.judge=local`では取得しません）、使用中より新しい固定版を「情報」に表示します。一覧が固定版IDを返すことは未確認の提供元仕様なので、固定版IDがない・取得失敗のときは「確認できませんでした」と表示します。切替は`mcs_setup.py jev-model --to <版> --confirm-human --reason`だけで、合成データの検出確認（`semantic_bench.detection_probe`）に合格したときに、前提（変更前の版）と変更後の版を持つ承認記録`ops.jev_model_set`を先にcommitし、その後で`config_edit.apply`が設定を保存します（`external_transfer`と同じ順）。保存できなかった承認記録は同じ`command_id`の再実行（`replay_tx`）が、最新の切替記録で設定がまだ変更前の版のときだけ保存します。`fact_source=canonical`の間は切り替えません。切り替えると`policy_fingerprint`が変わり、完了済みの意味解析が新しいモデルで再投入されます。患者情報の照合の質問キーはコードの既定の名前で計画し、使うモデルは評価方針（`policy_fingerprint`）が結び付けます。`bundle_fingerprint`は本文と文脈の識別子で、`model`引数は既定のままです（モデルは`policy_fingerprint`が区別します）。抽出監査は旧モデルの結果を抽出が変わるまで有効とし、新しい監査から新モデルを使います。
429/5xx/transportのretryはjobの残予算内、401/403はretryしません。

評価CLIには、通常のmodeとは別に実LLM/Jevを呼ぶ入口もあります。
Jevの実通信は手動評価・モデル一覧の取得・再試行も同じ日次上限へ数えます。
キーによる自動有効化と上限の設定は[Jev・Anthropic・OpenAIの設定](../guides/CLOUD_LLM.md)を参照してください。
`eval/`や`local_only`という名前だけでofflineとは判断せず、引数と呼出先を確認してください。
`extract_bench --mock-ok`はfixtureとvalidatorの整合検査であり、実生成の精度や速度の証明ではありません。
通常テストは[隔離runner](DEVELOPMENT.md#検証)で合成DB・通信スタブを使います。
実推論の比較には、別途許可された専用環境と固定入力が必要です。

## 変更時の確認先

schema・prompt・検証・品質・意味判定の実装を動かす場合は、
`extract_llm._LOADED_SOURCE_DIGESTS`と`semantic_candidate`の定義module収集の両方を確認します。
挙動を保つ移動でも候補指紋は変わり、旧候補や保留receiptの再判定が必要になることがあります。
hashを固定して通す方法や、単なる再exportで変更検知から外す方法は使いません。

測定値は観測できた範囲だけを扱います。`probe_runs`は形式検出処理の巡回数で、HTTP要求数ではありません。
`cache_hit_ratio`は両fieldを観測した呼出しの`Σcache_n / (Σcache_n + Σprompt_n)`で、欠測はnullです。
非streaming経路のTTFTや、取得していないtoken数を推定値で埋めません。

`local_llm.bounded_request`は、ローカルLLMへの生成要求（`messages`を持つPOST）を受けるたびに、`event=local_llm_call`の1行JSONを`mcs.log`へ記録します。
項目は`ts`・`route`（呼出し元の固定名）・`seconds`・`status`・`prompt_n`・`cache_n`・`predicted_n`・`prompt_ms`・`predicted_ms`・`finish_reason`と、失敗時の`error`だけで、本文・プロンプト・モデル出力は含みません。
`error`は`not_sent`（期限切れで送っていない）・`unreachable`（接続の拒否）・`invalid`（送る前の検証で拒否）・`transport`（それ以外の通信の失敗）を区別し、失敗した呼出しのtoken数と`prompt_ms`・`predicted_ms`はnullです。
`/slots`・`/models`の確認は生成ではないので記録しません。
