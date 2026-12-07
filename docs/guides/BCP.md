# 事業継続計画（BCP）

> 現時点では、暗号化バックアップの外部保存先を選ぶための確認記録だけを収める最小構成です。
> 停止時の連絡手順、復旧目標、責任者承認欄、3省2ガイドラインとの対応表は別途作成します。
> この文書は法的助言ではありません。最終判断は施設の責任者・所有者が行います。

## 外部保存先の確認（2026-12-07）

### 前提と判断の境界

- 送るのは Mac 上で暗号化した `.mcsb` だけで、復号鍵は保存先事業者へ渡しません。暗号化は不正アクセスに対する防衛になりますが、保存先へ外国法が及ぶ可能性や、個人情報保護法・安全管理ガイドライン上の契約確認をなくすものではありません。
- 個人情報保護委員会 Q&A 7-53 は、クラウド事業者が「サーバに保存された個人データを取り扱わない」ことが契約条項で定められ、適切にアクセス制御されている場合には、第三者提供・委託に当たらないと説明しています（[PPC Q&A 7-53][ppc-q7-53]）。
- ただし issue #806 の再レビューにあるとおり、厚生労働省の安全管理ガイドライン第7.0版（企画管理編7）では、外部保存は委託先として確認します。したがって Q&A 7-53 の「取り扱わない」に該当するかとは別に、提供事業者向けガイドライン第2.0版への対応、認証、所在地、国外法、返却・削除を確認します（[厚労省 第7.0版][mhlw-gl7]、[経産省 第2.0版][meti-gl2]）。
- 公開資料の確認日は、個別に別記しない限りすべて **2026-12-07** です。料金は税抜き・公開価格で、為替・契約割引・操作回数を含めた総額ではありません。
- 「公開資料で確認できない」は、非適合や未取得の断定ではありません。営業・契約で確認する項目です。

### 候補ごとの確認項目（1行）

| 候補 | 保存機器の所在・国外法（7-⑤・7-⑥ h/i） | 提供GL第2.0版・ISMS/ISMAP/SOC2（7-⑥ g ほか） | 契約上の個人データ扱いとアクセス制御（Q&A 7-53） | S3 API・不変保持・write-only/削除不可鍵 | 料金・最低保存期間・egress | 終了時の返却・削除 |
| --- | --- | --- | --- | --- | --- | --- |
| **Wasabi Hot Cloud Storage（東京）** | 東京 `ap-northeast-1`（NTT DOCOMO BUSINESS TK10）と大阪を選択可能。ただし Wasabi は米国拠点で、管理・支援は主に米国、米国法への服従を公式に説明（[地域][wasabi-region]、[米国からのアクセス][wasabi-us-access]）。国内設置でも国外法リスクは残る | 会社の ISO/IEC 27001:2022 は確認。データセンターは SOC 2・ISO 27001・PCI-DSS と説明。ISMAP登録と提供GL第2.0版向け SDS は公開確認できず（[ISO][wasabi-iso]、[Trust Center][wasabi-trust]、[METI 第2.0版][meti-gl2]） | コンテンツ自体にはサービス提供のためアクセスしないと説明する一方、利用・請求・支援データやオブジェクトサイズ等のメタデータにはアクセスし得る。公開DPAは処理者型で、Q&A 7-53 の文言どおり「個人データを取り扱わない」と確認できる公開条項は未確認（[アクセス説明][wasabi-us-access]、[DPA][wasabi-dpa]） | S3/IAM API 互換と明記。Object Lock の compliance mode は誰でも期限前に変更・削除不可。`WasabiWriteOnlyAccess` がある（[S3 API][wasabi-s3]、[Object Lock][wasabi-lock]、[IAM][wasabi-iam]） | APACは $7.99/TB-month（$0.0078/GB-month）。API・ingress は無料、egress は月間 egress が active storage 以下なら無料で、超過時は reasonable use policy により制限・停止され得る。pay-as-you-go は1TB月額最低、90日最低保存期間（[料金FAQ][wasabi-pricing]、[製品条件][wasabi-product-terms]） | 契約終了後の猶予や移行期間はなく、期限切れ後すぐ削除され得ると説明。返却は終了前の利用者側 export が前提。削除証明書の公開様式は未確認（[auto-renew][wasabi-autorenew]、[account deletion][wasabi-delete-account]） |
| **AWS S3（東京）** | 東京リージョンがあり、利用者が選択したリージョンに保存され、同意なく他リージョンへ移さない。ただし契約では法または政府機関の拘束力ある命令への対応が例外とされ、国外法リスクは残る（[東京リージョン][aws-tokyo]、[data privacy][aws-privacy]、[Customer Agreement][aws-agreement]） | S3 は ISMAP 範囲に掲載。ISO 27001等と SOC 等の第三者監査も公開。医療向け公開資料は2024年時点の解説で、第2.0版向け SDS は公開確認できず（[ISMAP/S3][aws-ismap]、[ISO][aws-iso]、[S3 compliance][aws-s3-compliance]、[医療解説][aws-medical]） | コンテンツにはサービス維持・提供または法令対応に必要な場合以外アクセスしない。DPA は処理者型で、Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[Customer Agreement][aws-agreement]、[Service Terms][aws-service-terms]） | S3 native。Object Lock compliance mode は期限前削除を防ぎ、削除には `s3:DeleteObject`/`s3:DeleteObjectVersion` が必要なので、`s3:PutObject` だけの鍵は作れる（[Object Lock][aws-lock]、[権限][aws-permissions]） | 東京 Standard 最初の50TBは $0.025/GB-month。Standard は取り出し料金・最低保存期間なし。request料金はPUT/COPY/POST/LISTが $0.0047/1,000件、GETほかが $0.0037/10,000件。internet egress は100GB/monthまで無料、超過分は課金（[料金][aws-price]、[公式price list][aws-price-json]、[storage classes][aws-classes]） | 終了後30日は、未払いがなければ取得可能。30日後の削除手順や削除証明書の公開様式は未確認（[Customer Agreement 5.3][aws-agreement]） |
| **Google Cloud Storage（東京）** | 東京 `asia-northeast1` があり、data residency 対象サービスでは選択リージョンまたは同一国内へ複製される。政府要求への対応方針があり、国外法リスクは残る（[東京][gcp-tokyo]、[data residency][gcp-data-residency]、[政府要求][gcp-gov]） | Google Cloud は ISMAP 登録。Cloud Storage単体が登録サービス範囲に入るかは契約時に登録一覧で再確認。ISO/SOC は Trust Centerで確認。医療向け資料は第6.0版・第1.1版に対応した公開内容で、第2.0版向け SDS は公開確認できず（[ISMAP][gcp-ismap]、[Trust Center][gcp-trust]、[3省2GL資料][gcp-medical]） | Cloud Data Processing Addendum は処理者型。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[DPA][gcp-dpa]） | XML API は一部の S3 工具・ライブラリと相互運用可能だが完全な drop-in 互換とは公開資料から断定しない。Object Retention Lock は XML API で `GOVERNANCE`/`COMPLIANCE`、Bucket Lock もある。`roles/storage.objectCreator` は閲覧・削除・上書きなしで作成可能（[相互運用][gcp-s3]、[object retention][gcp-lock]、[Bucket Lock][gcp-bucket-lock]、[IAM role][gcp-creator]） | 東京 Standard は $0.023/GiB-month。Standard は最低保存期間なし・取り出し処理料金 $0。Class A操作は $0.005/1,000件、Class B操作は $0.0004/1,000件（flat namespace）。internet向け一般 egress はアジア向け（中国除く）最初の10TiB/monthが $0.12/GiB。入転送は無料（[料金][gcp-price]） | 契約終了時は残存データ削除が指示されたものとみなされ、最大30日の回復期間後、原則180日以内に削除（[DPA 6][gcp-dpa]、[削除手順][gcp-delete]） |
| **Microsoft Azure Blob Storage（Japan East）** | Japan East（埼玉）と Japan West（大阪）がある。選択 geography 内でのデータ residency を説明するが、Microsoft は政府要求への対応方針を公開しており国外法リスクは残る（[Japan East][azure-japan]、[data residency][azure-residency]、[政府要求][azure-gov]） | Azure は ISMAP で東日本・西日本を含む。SOC 2 Type 2 と ISO 等の監査範囲を公開。医療向けセキュリティリファレンスは2024年度版で、第2.0版向け SDS は公開確認できず（[ISMAP][azure-ismap]、[SOC2][azure-soc2]、[医療リファレンス][azure-medical]） | DPA は個人データを処理する処理者型。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[privacy/DPA][azure-privacy]） | Azure Blob は native API で、S3 API を native にはサポートしない。immutable storage の time-based retention は1〜146000日でWORM。locked policyにすると縮小・削除はできない。SASでは delete 権限を外した write 権限を作れるが、write には update も含まれるため immutable policy と併用する。native API移行が必要（[S3非対応][azure-s3]、[immutable][azure-immutable]、[保持期間][azure-retention]、[SAS][azure-sas]） | Japan East Hot LRS は最初の段階で $0.02/GB-month。Hot では data retrieval メーターは cool/cold/archive だけ。Hot LRS Write操作は $0.05/10,000件、Read操作は $0.004/10,000件。最低保存期間は Hot では N/A と明示され、internet egress はアジア発で100GB/monthまで無料、次の10TBは Premium routingで $0.12/GB（[Retail Prices API][azure-price-api]、[価格表][azure-price-page]、[cost meters][azure-cost]、[access tiers][azure-tiers]、[帯域][azure-bandwidth]） | 契約終了・期限切れ後90日は limited-function accountで取出し可能、その後アカウントを無効化し、対象サービスでは retention period 終了後90日以内に削除（[data management][azure-data-management]） |
| **Backblaze B2** | 選択できるのは US East・US West・EU Central・Canada East で、日本リージョンはない。米国の valid legal processへの対応を公開し、国外法リスクが直接残る（[データセンター][b2-regions]、[法執行][b2-law]） | Backblaze 自体の SOC 2 Type 2 を確認。ISO 27001 は主として利用データセンターの認証と説明。ISMAP登録と提供GL第2.0版向け SDS は公開確認できず（[compliance][b2-compliance]） | EEA/EU向けDPAはファイル中の個人データを処理する処理者型。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[DPA][b2-dpa]） | S3 compatible API。Object Lock は1〜3000日、governance/complianceをS3互換APIで利用可能。app key は capability・bucket・prefixで制限でき、delete capabilityを外せる。compliance modeでは誰でも削除不可（[Object Lock][b2-lock]、[S3 Object Lock][b2-s3-lock]、[app keys][b2-keys]） | $6.95/TB-month。最低ファイルサイズ・最低保存期間なし、Class A/B/C API呼出しはpay-as-you-goで無料、Class Dは $0.004/10,000件（2,500件/dayまで無料）、egressは月平均保存量の3倍まで無料、超過は $0.01/GB（[料金][b2-pricing]） | DPAでは終了後に返却または削除を選択できるとし、返却は終了前に要求する形。削除証明書の公開様式は未確認（[DPA][b2-dpa]） |
| **Cloudflare R2** | 既定は automatic、Location Hint は best effort で保証なし。Jurisdictional Restrictions の公開 endpoint は EU・FedRAMP・USで、日本を保証する選択肢は確認できない（[data location][r2-location]、[token endpoints][r2-tokens]） | Cloudflare は ISO 27001・SOC 2 Type II を公開。ISMAP は「Cloudflare for Government-Japan」としての登録で、通常のR2契約へそのまま適用されるとは確認できない。提供GL第2.0版向け SDS は公開確認できず（[compliance][cf-compliance]、[ISMAP][cf-ismap]） | DPA は処理者型。終了後に返却または削除を選択できる。Q&A 7-53 の「取り扱わない」に該当すると読める公開条項は未確認（[DPA][cf-dpa]） | S3 API互換だが、`GetObjectLockConfiguration`/`PutObjectLockConfiguration` は未実装。bucket lock は Cloudflare API専用で、rule自体は管理者が削除できるため compliance mode 相当ではない。token permissionは Object Read & Write / Object Read only で、write-onlyの公開区分はない（[S3 compatibility][r2-s3]、[bucket locks][r2-lock]、[tokens][r2-tokens]） | Standard は $0.015/GB-month、最低保存期間なし、取り出し処理料金なし、egress無料。Class A操作は $4.50/100万件、Class B操作は $0.36/100万件（[料金][r2-pricing]） | DPAでは終了後に返却または削除を選択できる。削除証明書の公開様式は未確認（[DPA][cf-dpa]） |

### 確認項目 a〜i で残るもの

公開資料だけでは、企画管理編7-⑥の全項目を完結できません。SDS はサービス仕様適合開示書です。少なくとも次は契約・調達時に証跡が必要です。

1. **a 基本方針、b 取扱規程、c バックアップ管理、d 実施体制**：各社の公開する security/compliance資料で一部は推測できるが、医療情報外部保存の受託者として第2.0版へ適合すると示す SDS または同等開示書は、今回確認した6社では公開確認できませんでした。
2. **e 信用度、f 経営の健全性**：SOC2/ISMAP/ISOは技術・運用管理能力の一部の証拠になりますが、実績・苦情・財務諸表の審査を代替しません。所有者が調達時に確認します。
3. **g 認証、h 設置国、i 国外法**：上表のとおり公開資料でかなり確認できますが、通常契約のサービス名・リージョンが認証範囲に入るかは契約時に再確認します。
4. **Q&A 7-53**：確認した公開約款はいずれも処理者型またはクラウドサービス一般条項で、「保存された個人データを取り扱わない」旨の契約条項と読める公開文言は確認できませんでした。暗号化済みでも、7-53へ当てはめるかは所有者・法務確認が必要です。

### 世代保持と料金・復旧可能性の緊張関係

日次の暗号化フルバックアップを、すべて区別なく compliance mode で1年間保持すると、理屈の上では365日モデルで365個の日次オブジェクトが課金対象かつ復元可能なまま残ります。いわゆる 30 daily / 12 weekly / 12 monthly の世代構成を、重複しない保存対象として単純計算すると54個なので、同じサイズのフルバックアップならオブジェクト数は約6.8倍です。実際の容量はデータ増減・圧縮・multipart課金単位で変わるため、ここでは倍率を料金見積に使わず、設計上の上限として扱います。

この問題は保存先事業者の選択とは別に、**daily / weekly / monthly のどの世代を何日間 immutable にするか**を決める必要があります。たとえば daily を短く、weekly・monthlyを長くする等の per-class retention は #816 の設計判断であり、この文書では決めません。compliance mode で保持した期間中は、患者単位の削除要求・契約終了・誤って長すぎる期限を設定した場合でも、事業者の一般的な削除約款どおりには消せない点を、世代設計へ必ず反映します。

### 推奨案（所有者決定前）

1. **第一候補は Wasabi（東京 `ap-northeast-1`）** とします。理由は、東京リージョンを選択でき、S3 API・Object Lock compliance mode・write-only IAM が公開資料で確認でき、長期保持の単価と egress 条件が AWS/GCP/Azure より小さいためです。ただし、**米国法が及ぶ可能性を所有者が受け入れること、90日最低保存期間と1TB月額最低を許容すること、提供GL第2.0版への対応とQ&A 7-53の扱いを契約書面で確認すること、終了前 export を運用義務にできること**が条件です。これらが満たせなければ採用できません。
2. **保証重視の代替は AWS S3（東京）** です。S3がISMAP範囲に明示され、S3 nativeのObject Lockと細かいIAMを利用できます。一方で、保存単価と egress 課金、request課金を含めた1年保持の総額が Wasabi より大きくなり得ます。提供GL第2.0版とQ&A 7-53の契約確認は同じく必要です。
3. Google Cloud Storage（東京）も、東京・ISMAP・Object Retention Lock・write-only roleを確認できますが、S3相互運用は一部の工具・ライブラリ向けで、標準S3 Object Lock APIそのままの実装可否を個別検証するまで第一候補にしません。
4. Azure BlobはISMAPとimmutable storageを確認できますが、S3 APIを native では使えないため、S3互換の実装方針には合いません。Backblaze B2は技術適合と料金は良好でも日本リージョンがありません。Cloudflare R2は料金面で魅力的でも、日本保存保証、S3 Object Lock API、write-only権限を確認できません。

### 所有者が決める項目

- 保存先候補の最終決定と、外国法リスクの受容または国内事業者を追加調査する判断。
- 施設ごとの自前契約にするか。**推奨案は施設ごとの自前契約**です。hermes-mcs側がアカウントを用意して提供すると、提供事業者としての義務を負う構造になり得るためです。最終決定ではありません。
- アカウント名義、管理者、二要素認証、請求先、契約書面の保管場所。
- Q&A 7-53に当てはめるか、当てはめず外部保存の委託先管理として運用するかの法務判断。
- 提供GL第2.0版への適合を示す SDS・サービス仕様適合開示書または同等資料の版と確認日。
- immutable retention の世代別日数（#816）、患者から利用停止・消去の求めがあった場合の説明文。
- 契約終了時の export 実施者、削除証跡として何を保存するか。

## 出典

[ppc-q7-53]: https://www.ppc.go.jp/all_faq_index/faq1-q7-53/
[mhlw-gl7]: https://www.mhlw.go.jp/stf/shingi/0000516275_00006.html
[meti-gl2]: https://www.meti.go.jp/policy/mono_info_service/healthcare/teikyoujigyousyagl.html
[wasabi-region]: https://docs.wasabi.com/docs/where-is-my-data-stored-and-how-are-wasabis-storage-regions-secured
[wasabi-us-access]: https://docs.wasabi.com/docs/data-access-restrictions-in-the-usa-for-wasabi-users
[wasabi-iso]: https://docs.wasabi.com/docs/iso-27001-compliance
[wasabi-trust]: https://wasabi.com/company/trust-center
[wasabi-dpa]: https://wasabi.com/legal/data-processing-agreement
[wasabi-s3]: https://docs.wasabi.com/apidocs/wasabi-api
[wasabi-lock]: https://docs.wasabi.com/docs/object-locking
[wasabi-iam]: https://docs.wasabi.com/apidocs/iam-and-sts-support
[wasabi-pricing]: https://wasabi.com/pricing/faq
[wasabi-product-terms]: https://wasabi.com/product-terms
[wasabi-autorenew]: https://docs.wasabi.com/docs/auto-renew
[wasabi-delete-account]: https://docs.wasabi.com/docs/deleting-an-account
[aws-tokyo]: https://aws.amazon.com/about-aws/whats-new/2011/03/02/announcing-asia-pacific-tokyo-region/
[aws-privacy]: https://aws.amazon.com/compliance/data-privacy-faq/
[aws-agreement]: https://aws.amazon.com/agreement/
[aws-ismap]: https://aws.amazon.com/compliance/services-in-scope/ISMAP/
[aws-iso]: https://aws.amazon.com/compliance/iso-certified/
[aws-s3-compliance]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-compliance.html
[aws-medical]: https://aws.amazon.com/jp/blogs/news/japan-security-guideline-for-medical-infromation-systems-2024-practice-02/
[aws-service-terms]: https://aws.amazon.com/service-terms/
[aws-lock]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html
[aws-permissions]: https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html
[aws-price]: https://aws.amazon.com/s3/pricing/
[aws-price-json]: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/ap-northeast-1/index.json
[aws-classes]: https://aws.amazon.com/s3/storage-classes/
[gcp-tokyo]: https://cloud.google.com/blog/topics/inside-google-cloud/google-cloud-platform-tokyo-region-now-open-for-business
[gcp-data-residency]: https://cloud.google.com/terms/service-terms
[gcp-gov]: https://docs.cloud.google.com/assured-workloads/access-transparency/docs/overview
[gcp-ismap]: https://cloud.google.com/security/compliance/ismap
[gcp-trust]: https://cloud.google.com/trust-center
[gcp-medical]: https://cloud.google.com/security/compliance/2g3m-japan?hl=ja
[gcp-dpa]: https://cloud.google.com/terms/data-processing-addendum
[gcp-s3]: https://docs.cloud.google.com/storage/docs/interoperability
[gcp-lock]: https://cloud.google.com/storage/docs/using-object-lock
[gcp-bucket-lock]: https://docs.cloud.google.com/storage/docs/bucket-lock
[gcp-creator]: https://docs.cloud.google.com/storage/docs/access-control/iam-roles
[gcp-price]: https://cloud.google.com/storage/pricing?hl=ja
[gcp-delete]: https://docs.cloud.google.com/docs/security/deletion
[azure-japan]: https://azure.microsoft.com/en-us/updates/new-azure-datacenters-available-in-japan
[azure-residency]: https://azure.microsoft.com/en-us/explore/global-infrastructure/data-residency
[azure-gov]: https://www.microsoft.com/en-us/corporate-responsibility/reports/government-requests/customer-data
[azure-ismap]: https://learn.microsoft.com/ja-jp/compliance/regulatory/offering-ismap
[azure-soc2]: https://learn.microsoft.com/en-us/azure/compliance/offerings/offering-soc-2
[azure-medical]: https://www.microsoft.com/ja-jp/microsoft-cloud/blog/health/2024/10/16/microsoft_cloud_healthcare2024/
[azure-privacy]: https://learn.microsoft.com/en-us/compliance/assurance/assurance-privacy
[azure-s3]: https://learn.microsoft.com/en-us/azure/storage/common/storage-migration-target-selection
[azure-immutable]: https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-storage-overview
[azure-retention]: https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-policy-configure-container-scope
[azure-sas]: https://learn.microsoft.com/en-us/rest/api/storageservices/create-account-sas
[azure-price-api]: https://prices.azure.com/api/retail/prices
[azure-price-page]: https://azure.microsoft.com/ja-jp/pricing/details/storage/blobs/
[azure-cost]: https://learn.microsoft.com/en-us/azure/storage/common/storage-plan-manage-costs
[azure-tiers]: https://learn.microsoft.com/en-us/azure/storage/blobs/access-tiers-overview
[azure-bandwidth]: https://azure.microsoft.com/ja-jp/pricing/details/bandwidth/
[azure-data-management]: https://www.microsoft.com/en-us/trust-center/privacy/data-management
[b2-regions]: https://www.backblaze.com/docs/cloud-storage-data-regions
[b2-law]: https://www.backblaze.com/company/policy/law-enforcement-requests
[b2-compliance]: https://www.backblaze.com/cloud-storage/compliance
[b2-dpa]: https://www.backblaze.com/company/policy/dpa-for-eea-eu-residents
[b2-lock]: https://www.backblaze.com/docs/cloud-storage-object-lock
[b2-s3-lock]: https://www.backblaze.com/docs/cloud-storage-enable-object-lock-with-the-s3-compatible-api
[b2-keys]: https://www.backblaze.com/docs/cloud-storage-application-key-capabilities
[b2-pricing]: https://www.backblaze.com/cloud-storage/pricing
[r2-location]: https://developers.cloudflare.com/r2/reference/data-location/
[r2-tokens]: https://developers.cloudflare.com/r2/api/tokens/
[cf-compliance]: https://www.cloudflare.com/trust-hub/compliance-resources/
[cf-ismap]: https://www.cloudflare.com/trust-hub/compliance-resources/ismap/
[cf-dpa]: https://www.cloudflare.com/cloudflare-customer-dpa/
[r2-s3]: https://developers.cloudflare.com/r2/api/s3/api/
[r2-lock]: https://developers.cloudflare.com/r2/buckets/bucket-locks/
[r2-pricing]: https://developers.cloudflare.com/r2/pricing/
