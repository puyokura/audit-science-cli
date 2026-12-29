# audit-science CLI

audit.science の公開監査レコードをローカル SQLite へ同期し、参考文献ファイルや単発の DOI / PMCID をローカル完結で照合する CLI ツールです。Python 3.11 以上と標準ライブラリのみで動作します。

## インストール

`uvx` で実行する場合:

```bash
uvx --from git+https://github.com/puyokura/audit-science-cli@v0.4.1 audit-science status
```

`pipx` でインストールする場合:

```bash
pipx install git+https://github.com/puyokura/audit-science-cli@v0.4.1
audit-science status
```

GitHub Release `v0.4.1` にはビルド済みの wheel と sdist も添付しています。タグを指定した上記の手順は同じ版を再現します。

ソースツリーから開発用にインストールする場合:

```bash
python -m pip install -e ".[dev]"
```

## 使い方

### 1. 公開一覧を同期する

```bash
audit-science sync-index
```

前回同期から取得件数が 20% を超えて減少した場合は上流異常とみなして中止し、旧索引を守ります。ちょうど 20% の減少は通過します。意図的な減少と確認した場合だけ `--force` を指定します。

```bash
audit-science sync-index --force
```

`--force` は件数減少ガードに加えて、並行同期による stale 適用拒否も上書きします。`last_sync_started_at` が現在時刻より 300 秒を超えて未来の場合は時計ずれの異常値として扱い、通常実行でもその値を上書きして回復します。同一論文に複数の finding がある場合の paper メタデータ集約は finding ID 順の決定的な規則で行い、上流ページ順に依存しません。同期中の SQLite スキーマ違反は `invalid_index`、ロック等の OperationalError は `index_access_error` に分類されます。

同期の通信回数は `stats` の 1 回と公開一覧のページ数分の合計で、公開件数により変動します（2026-12-29 実測では 44 ページ + stats 1 回の 45 リクエスト）。所要時間は上流の応答速度とページ数に依存します。同期結果の `counts.updated` は既存 ID に対する更新適用件数であり、内容が不変の項目や tombstone から復活した項目も含まれます。

### 2. 参考文献を照合する

```bash
audit-science check --file refs.md
audit-science check --file refs.bib --verbose
audit-science check --doi 10.1038/s41586-024-08465-y --pmcid PMC1234567
cat refs.txt | audit-science check --file -
```

`check` は Web 接続せず、ローカル索引だけを使います。出力は `hits`、`attention`、`summary` の 3 層です。`--verbose` を指定した場合だけ全チェック対象の `results` を追加します。`results` は `hits` / `attention` のエントリに加えて、どちらにも入らない未該当の `no_public_finding_as_of` も含みます。通常は完全なエントリを返しますが、総出力上限を超える場合は `identifier` / `identifier_type` / `status` だけの compact 形式に縮小します。

入力ファイルは UTF-8 と UTF-16（BOM 付き）を厳密にデコードし、UTF-8 として不正なバイト列は置換デコードして ASCII の DOI / PMCID を抽出します（Latin-1・Windows-1252・Shift_JIS などの参考文献に対応し、UTF-8 BOM 付きの同種ファイルも同様に扱います）。NUL を含むバイナリや UTF-16 BOM 付きの不正データは `invalid_input`（終了コード 2）になります。プロセス置換の FIFO も入力に使えます。`stdin` に `.buffer` がない環境でも `--file -` はテキスト読み取りへフォールバックします。

DOI 抽出は日本語の読点・句読点・括弧（`、` `【】` `《》` など）や JATS/PubMed XML タグ（`<ext-link>`、`<xref>`、閉じタグ、属性付きタグ）を境界にし、DOI 直前が英数字でないことを要求します。SICI DOI 内の `<1::...>` セグメントと `;2-4` は保持します。`https://doi.org//10...` や `doi :10...` の接頭辞、PMC 記事サブパス URL、`pmcid:PMC123`、`PMCID: PMC123` も受理します。未閉じの `[` / `<` を含む DOI は拒否します。百分率符号化は `%2F` を `/` に正規化し、生の `%` は改変せず保持し、制御文字・空白・書式文字へ復号される `%00` / `%0a` / `%20` 等は拒否します。SICI の括弧・山括弧（`%28`/`%29`/`%3C`/`%3E`）は対応が取れている場合にデコードされ、URL エンコードされた SICI DOI と生 DOI が同じ正規形になります。`%3F` / `%23` / `%5D` / `%2E%2E` は区切りや末尾句読点として解釈せず小文字 `%xx` のまま保持します。

照合対象は正規化済みの識別子（DOI / PMCID）単位で重複排除します。同じ論文でも DOI と PMCID の両方が渡された場合は別の識別子として扱い、`summary.total_checked` では 2 件として数えます。同一 DOI に複数の論文（別 paper_key）が紐づく場合は、論文ごとに hit エントリを分けてメタデータを保持します。この場合 `summary.hits_count` は hit エントリ数（識別子 × paper_key の組）なので `summary.total_checked` を超えることがあります。同じ無効 DOI / PMCID の重複も同じ値なら 1 件にまとめ、異なる無効値は別件として保持します。`--doi`・`--pmcid`・`--file` のすべてが未指定のときだけ `invalid_arguments`（終了コード 2）になります。ファイルが指定されていれば、識別子が 1 件も抽出できなくてもエラーにはせず、`total_checked: 0`・`hits: []`・`attention: []` で終了コード 0 を返します。未同期の場合はファイルを読む前に `index_not_ready`（終了コード 2）を返します。

識別子ごとの `locations` は 100 件、1 回の `check` で照合する識別子は 5,000 件が上限です。切り捨てが起きた場合は、locations を切り捨てたエントリに `locations_truncated: true`、トップレベルの `truncated` / `identifiers_truncated` / `locations_truncated` が `true` になります（切り捨てがなければ `false` です）。5,000 件を超えた場合は `summary.skipped_count` に未照合件数を追加します。

`check` の各テキストフィールドは 1,000 文字に表示制限し、切り捨て時は各エントリとトップレベルの `truncated: true`、`truncated_fields` に記録します。最終 JSON は `MAX_CHECK_OUTPUT_CHARS`（1,000,000 文字）以下に収まるよう、必要なら表示上限を動的に縮小し、`results` を compact 形式に切り替えます。

上記の例の DOI `10.1038/s41586-024-08465-y` について、公開一覧には critical な finding `9113` が含まれておらず、high の finding `10841` のみが含まれます。公開一覧は audit.science 全体の `confirmed` 集合の部分集合であるため、この差は仕様によるものです。

### 3. ローカル検索する

```bash
audit-science search "COVID-19"
audit-science search "p53-dependent" --severity high --field oncology --sort citations --limit 20
audit-science search --journal Nature --year 2020
```

`search` は Web 接続せず、ローカル FTS5 索引だけを使います。`--sort` は `relevance`、`newest`、`citations` から選びます。`--limit` の既定値は 20、上限は 100 です。

クエリ文字列を省略した場合は絞り込み条件のみで検索します。`search ""` や `search "   "`、NUL を除去すると空白のみになるクエリを明示した場合は `invalid_arguments`（終了コード 2）になります。クエリなしで `--sort relevance` を指定した場合は実際の並びが newest になるため、出力の `sort` も `newest` と表示します。

`--field` と `--journal` は Unicode の大小文字を無視した部分一致で、`%` や `_` はワイルドカードではなくリテラル文字として扱います。空白のみの `--severity` / `--field` / `--journal` は無効化され、出力 `filters` では `null` になります。`--year` は 1800〜2200 の整数を受け付け、範囲外は `invalid_arguments`（終了コード 2）です。`--limit` は 1 未満だとエラーになり、100 を超える指定は 100 に切り詰められます。

`--severity` は `critical`、`high`、`medium`、`low` を大文字小文字を無視して受け付けます。これ以外の値は `invalid_arguments`（終了コード 2）です。上流に新しい重大度が追加された場合は CLI の許容値更新が必要です。

FTS5 の tokenizer は `unicode61` 固定です。英語など空白区切りの語は検索できますが、日本語のような空白なし言語の部分文字列検索は対象外です。

`search` の各テキストフィールドも 1,000 文字に表示制限し、切り捨て時は結果エントリとトップレベルの `truncated: true`、`truncated_fields` に記録します。最終 JSON は `MAX_SEARCH_OUTPUT_CHARS`（1,000,000 文字）以下に収まるよう表示上限を動的に縮小し、`results` の件数・ID・順序・型は維持します。

### 4. finding の詳細を取得する

```bash
audit-science get 9113
audit-science get 9113 --include-script --include-evidence --max-chars 20000
```

`get` はローカルキャッシュを使い、取得時刻から 24 時間以内かつ同期後に取得したキャッシュが有効なら再利用します。未来の取得時刻、非有限数値・孤立サロゲートを含むデータ、`finding` 欠落や ID 不一致のキャッシュ、JSON ネスト深さが 256 を超えるキャッシュは無効として扱い、未来時刻のキャッシュは stale フォールバックにも使いません。キャッシュが無効なら `findings.get` を 1 回だけ呼びます。通信失敗や HTTP 429 のときに有効な古いキャッシュがあれば、`stale: true` と理由を付けて返します。

既定では `verification_script`、`verification_output`、`evidence_json` を含めません。生スクリプトや証拠が必要な場合だけオプションを指定します。長文フィールドと未知フィールドの文字列・辞書キーは `--max-chars` で切り捨て、配列・辞書の件数と入れ子の深さにも上限を設けます。`verification_sha256` は 64 桁の 16 進文字列のみ採用して小文字へ正規化し、不正値は切り捨てとは区別して `truncated` に計上せず破棄します。総量超過時は `verification_script` / `verification_output` / `evidence_json` を公平に配分して縮小し、切り捨て時は `truncated: true` を付けて、固定メタデータを含む最終 JSON を 100,000 文字以内に収めます。削除済み finding は古い要約やスクリプトを返さず、`status: "tombstoned"` だけを返しますが、tombstone 応答も `--max-chars` と 100,000 文字の総量上限を適用します（肥大化した `finding_url` 等は切り捨て）。上流取得中に finding が tombstone 化された場合も詳細キャッシュを保存せず `status: "tombstoned"` を返します。tombstone 化された finding の詳細キャッシュは同期時に削除されます。

finding ID は 1 以上 `2**63 - 1` 以下の整数のみ受け付け、`0`・負数・範囲外の値は上流へ問い合わせず `invalid_arguments`（終了コード 2）で終了します。`--max-chars` は 1 未満を指定するとエラーです。

### 5. ローカル索引の状態を確認する

```bash
audit-science status
```

`status` は Web 接続せず、未同期でも終了コード 0 で `coverage: "not_synced"` を返します。

### バージョンとヘルプ

`audit-science --version` はサブコマンドなしで実行でき、終了コード 0 で `{"ok": true, "version": "<version>"}` という単一 JSON を標準出力へ返します。サブコマンドとの併用は `invalid_arguments`（終了コード 2）です。`audit-science --help`（および各サブコマンドの `--help`）だけは例外で、人間向けのテキストを標準出力へ出力します。

## 出力と終了コード

成功時も失敗時も、標準出力へ単一の JSON オブジェクトを出力します（`--help` の人間向けテキスト出力を除く）。標準出力のエンコーディングが ASCII などの場合でも、JSON は環境に依らず出力できるよう ASCII エスケープへ切り替わります。エラーメッセージが長大な場合は上限付きで切り詰めます。進捗と人間向け警告は標準エラーへ出力します。`Ctrl-C` などで中断された場合はトレースバックを出さず、`error: "interrupted"` の単一 JSON を標準出力へ出して終了コード 1 で終了します。

| 終了コード | 意味 |
| --- | --- |
| 0 | 正常完了。finding が見つかった場合も 0 |
| 1 | 実行時エラー。ネットワーク障害、HTTP 429、5xx 枯渇、スキーマ変更、同期件数の異常減少・未取得完了、他ソフトの DB、予期しない例外、キーボード中断（`interrupted`） |
| 2 | 利用エラーまたは前提未達。引数不正、ファイル不在、バイナリ入力、サイズ超過、未同期の `index_not_ready` |

| エラーコード | 終了コード | 発生条件 |
| --- | --- | --- |
| `invalid_arguments` | 2 | 引数不正、サブコマンド未指定、`--version` とサブコマンドの併用 |
| `invalid_input` | 2 | ファイル不在、読み取り不可、NUL を含むバイナリ入力、不正 UTF-16 BOM |
| `input_too_large` | 2 | 入力が 10 MB を超過 |
| `index_not_ready` | 2 | 未同期の索引に対する `check` / `search` |
| `foreign_database` | 1 | 自ツール製でない DB、非 SQLite ファイル |
| `schema_version_mismatch` | 1 | 読み取り専用コマンドで DB のスキーマ版が不一致 |
| `invalid_index` | 1 | 必須テーブル・カラム・index欠損、余分な trigger/view/index、FTS5 定義/整合性/内容不一致、外部キー違反、件数不整合、coverage/snapshot矛盾、singleton 行欠損、`rate_limit_state` の非数値、`snapshot_as_of` の不正または未来時刻 |
| `index_access_error` | 1 | 権限・ロック・I/O による DB オープン失敗、展開できない DB パス、NUL を含む DB パス、WAL checkpoint ビジー、HTTP 排他ロックの作成失敗 |
| `schema_changed` | 1 | 上流 JSON の破損、JSON 深さ 256 超、必須項目欠損、None 以外の型逸脱、異常値、非有限数値、孤立サロゲート、ページング整合性違反、メタデータ（重大度・年・引用数・未来日時・URL scheme・userinfo・制御文字・文字列長）の異常 |
| `sync_count_drop` | 1 | 取得件数が前回比 20% 超で減少 |
| `sync_incomplete` | 1 | 取得件数と上流件数の大きな乖離、初回空一覧 |
| `sync_stale` | 1 | 並行する新しい同期が先に適用されたため、古いスナップショットの適用を中止 |
| `rate_limited` | 1 | HTTP 429 またはサーキットブレーカー開放中 |
| `network_error` | 1 | ネットワーク障害、TLS/接続例外、応答本文の期限超過、Content-Length 不一致・矛盾の再試行枯渇 |
| `upstream_http_error` | 1 | 4xx、5xx の再試行枯渇、または 204/202 など 200 以外の 2xx |
| `rpc_error` | 1 | 上記以外の RPC 通信・応答エラー |
| `invalid_base_url` | 1 | `AUDIT_SCIENCE_BASE_URL` が http/https の ASCII オリジンでない、または不正なポート・制御文字・認証情報を含む |
| `response_too_large` | 1 | 上流応答または gzip 展開後の応答が 16 MiB を超過 |
| `interrupted` | 1 | Ctrl-C などによる中断 |
| `unexpected_error` | 1 | 上記以外の予期しない例外 |

鮮度は最終同期からの経過時間で判定します。24 時間以内は `fresh`、24 時間超は `warn`、168 時間超は `stale_index: true` です。`stale_index` でも結果は隠さず、現役 finding の一致は `attention` の `stale_finding_unverified` として返します。

`check`、`search`、`status` は Web 接続しません。Web 接続するのは `sync-index` と `get` だけです。

## データ保存先と設定

既定のデータベースは OS 標準のユーザーデータ領域に置かれます。

- Windows: `%LOCALAPPDATA%\audit-science\index.db`
- macOS: `~/Library/Application Support/audit-science/index.db`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/audit-science/index.db`（`XDG_DATA_HOME` は絶対パスのみ有効で、`~` は展開しません。Windows の `LOCALAPPDATA` も同じ扱いです）

| 環境変数 | 対応フラグ | 用途 |
| --- | --- | --- |
| `AUDIT_SCIENCE_DB_PATH` | なし | ローカル SQLite 索引のパスを上書きする。NUL を含むパスは拒否する |
| `AUDIT_SCIENCE_BASE_URL` | なし | RPC 接続先を上書きする。http/https の ASCII オリジンのみ受け付け、エラー表示では認証情報を伏せる |

読み取り専用コマンド（`status` / `check` / `search`）は DB 本体を変更せず、スキーマ不一致時も自動退避しません（SQLite は書き込み可能なディレクトリで WAL モード DB を開く際に `-wal` / `-shm` sidecar を作ることがあります）。書き込みコマンドの `create=True` 経路でスキーマ不一致や必須テーブル欠損を検出した場合だけ、`PRAGMA wal_checkpoint(TRUNCATE)` のうえ `<db_path>.bak` へ 1 世代だけ退避して再作成します。`PRAGMA application_id` が自ツールの値でないファイルには触れず、`foreign_database` で終了します。

DB 検証では必須テーブル・カラム・index に加え、余分な trigger / view / 必須以外の index、`findings_fts` の FTS5 定義・構造・6 列の内容一致（`findings` / `papers` との突合、read-only 時は DB を変更しないようメモリ複製で構造検査）、`papers` との外部キー整合性、`sync_state` と `findings` / `findings_fts` の件数、coverage 列挙値（`not_synced` / `public_list_snapshot_as_of` のみ）と snapshot の整合（`not_synced` では snapshot なし・件数 0、`public_list_snapshot_as_of` では snapshot 必須）、singleton 行、`rate_limit_state` の有限数値を検証し、読み取り時は `invalid_index` とします。書き込み時の `create=True` は、findings が空で singleton 行だけが欠けている場合に限り行を復旧して続行し、それ以外の矛盾は退避・再構築します。DB パスが symlink の場合は解決後の実体パスへ統一し、init lock・権限・WAL・退避は実体側に対して行います。退避前の WAL checkpoint がビジー、または NUL を含むパスは `index_access_error` です。排他ロックは `<resolved_db_path>.init.lock` と `<resolved_db_path>.http.lock` に分かれ、POSIX では新規親ディレクトリを `0700`、DB・WAL/SHM・ロックファイルを `0600` で作成します。POSIX の `flock` にも 60 秒のタイムアウトを設けます。

通知（進捗・DB退避）は stderr が切断されている場合や CP932 等でエンコードできない文字を含む場合でも本体処理を中断せず、エンコードできない文字はバックスラッシュ置換で出力します。

読み取り専用環境で未チェックポイントの WAL や非空のロールバックジャーナル（`-journal`、ホットジャーナルを含む残留ファイル）が残っている場合は、古い・未ロールバックのスナップショットを返さず `index_access_error` で終了します。

## AI エージェントでの利用

`SKILL.md` を利用中の AI エージェントの skills ディレクトリへ配置します。例として `~/.dsh/skills/audit-science/SKILL.md` に置きます。sdist には `SKILL.md` が同梱されます。`uvx` / `pipx` で wheel を導入した場合は、GitHub の raw URL `https://raw.githubusercontent.com/puyokura/audit-science-cli/v0.4.1/SKILL.md` から取得して配置してください。スキルは、執筆・調査の最後に `check --file` を 1 回実行し、未同期や `stale_index` のときに AI が勝手に `sync-index` を実行せず、利用者へ同期の負荷（現在は約 45 リクエスト前後、所要時間はページ数と応答速度に依存）を説明して確認を行うことを定めます。

## 免責・運用方針

- 本リポジトリは監査データ本体を一切同梱・再配布しません。
- 外部アクセスは同一の `AUDIT_SCIENCE_DB_PATH` を共有する全プロセス合算で 1 秒 1 リクエスト、同時 1 本に制限します。HTTP 429 を受けた場合はサーキットブレーカーを開いて停止します。
- サーキットブレーカーの開放期間は既存の残り時間を短縮しません。`Retry-After: 0`・負値・過去日時は待機なしとして扱い、欠落・不正値は既定の 300 秒（上限 3600 秒）です。HTTP 応答は `Accept-Encoding: identity` を要求しつつ、gzip 応答は上限付きで展開します。Content-Length は複数ヘッダの一致と実受信長の一致（短すぎ・長すぎの両方）を検証します。204/202 等の 200 以外の 2xx は `upstream_http_error` です。エラーボディは 8 KiB まで、429 のボディは読まずにブレーカー処理を優先します。レスポンス全体と JSON ネスト深さ（256 上限）も検証します。
- 上流の `created_at` は 300 秒までの未来を時計ずれとして許容し、severity は大小文字を吸収します。`paper_id` が不正なら `pmcid`、`paper_doi` が不正なら `doi` / `doi_normalized` へフォールバックし、空白のみの journal / field は代替列を使います。year は 1800〜2200、impact_score は非負有限、boolean は bool / `true`/`false` / 0/1 を受け付けます。
- HTTP 排他ロックは解決済み DB パス隣の `<resolved_db_path>.http.lock` に固定し、開けない場合は一時ファイルへ切り替えず `index_access_error` で終了します。メモリ DB などファイルパスを持たない接続だけが、利用者ごとの一時ロックを固定使用します。異なる DB パスや異なるユーザー間では予約状態とロックを共有しないため、この保証は同一 DB パスを共有するプロセス群に限定されます。
- audit.science の `confirmed` は公式判定ではありません。監査レコードに未該当でも、論文が誤りでないことを意味しません。
- audit.science の運営者から利用停止・公開停止の要請があった場合は、速やかに取り下げます。

## ライセンス

AGPL-3.0-or-later. 詳細は `LICENSE` を参照してください。
