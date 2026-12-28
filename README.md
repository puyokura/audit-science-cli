# audit-science CLI

audit.science の公開監査レコードをローカル SQLite へ同期し、参考文献ファイルや単発の DOI / PMCID をローカル完結で照合する CLI ツールです。Python 3.11 以上と標準ライブラリのみで動作します。

## インストール

`uvx` で実行する場合:

```bash
uvx --from git+https://github.com/puyokura/audit-science-cli audit-science status
```

`pipx` でインストールする場合:

```bash
pipx install git+https://github.com/puyokura/audit-science-cli
audit-science status
```

ソースツリーから開発用にインストールする場合:

```bash
python -m pip install -e ".[dev]"
```

## 使い方

### 1. 公開一覧を同期する

```bash
audit-science sync-index
```

前回同期から取得件数が 20% 以上減少した場合は上流異常とみなして中止し、旧索引を守ります。意図的な減少と確認した場合だけ `--force` を指定します。

```bash
audit-science sync-index --force
```

同期の通信回数は `stats` の 1 回と公開一覧のページ数分の合計で、公開件数により変動します（現在は約 44 リクエスト前後）。所要時間は上流の応答速度とページ数に依存します。同期結果の `counts.updated` は既存 ID に対する更新適用件数であり、内容が不変の項目や tombstone から復活した項目も含まれます。

### 2. 参考文献を照合する

```bash
audit-science check --file refs.md
audit-science check --file refs.bib --verbose
audit-science check --doi 10.1038/s41586-024-08465-y --pmcid PMC1234567
cat refs.txt | audit-science check --file -
```

`check` は Web 接続せず、ローカル索引だけを使います。出力は `hits`、`attention`、`summary` の 3 層です。`--verbose` を指定した場合だけ全チェック対象の `results` を追加します。

照合対象は正規化済みの識別子（DOI / PMCID）単位で重複排除します。同じ論文でも DOI と PMCID の両方が渡された場合は別の識別子として扱い、`summary.total_checked` では 2 件として数えます。`--doi`・`--pmcid`・`--file` のすべてが未指定のときだけ `invalid_arguments`（終了コード 2）になります。ファイルが指定されていれば、識別子が 1 件も抽出できなくてもエラーにはせず、`total_checked: 0`・`hits: []`・`attention: []` で終了コード 0 を返します（未同期の場合は `index_not_ready`）。

上記の例の DOI `10.1038/s41586-024-08465-y` について、公開一覧には critical な finding `9113` が含まれておらず、high の finding `10841` のみが含まれます。公開一覧は audit.science 全体の `confirmed` 集合の部分集合であるため、この差は仕様によるものです。

### 3. ローカル検索する

```bash
audit-science search "COVID-19"
audit-science search "p53-dependent" --severity high --field oncology --sort citations --limit 20
audit-science search --journal Nature --year 2020
```

`search` は Web 接続せず、ローカル FTS5 索引だけを使います。`--sort` は `relevance`、`newest`、`citations` から選びます。`--limit` の既定値は 20、上限は 100 です。

`--field` と `--journal` は大文字小文字を無視した部分一致で、`%` や `_` はワイルドカードではなくリテラル文字として扱います。`--year` は 1800〜2200 の整数を受け付け、範囲外は `invalid_arguments`（終了コード 2）です。`--limit` は 1 未満だとエラーになり、100 を超える指定は 100 に切り詰められます。

FTS5 の tokenizer は `unicode61` 固定です。英語など空白区切りの語は検索できますが、日本語のような空白なし言語の部分文字列検索は対象外です。

### 4. finding の詳細を取得する

```bash
audit-science get 9113
audit-science get 9113 --include-script --include-evidence --max-chars 20000
```

`get` はローカルキャッシュを使い、24 時間以内かつ同期後に取得したキャッシュが有効なら再利用します。キャッシュが無効なら `findings.get` を 1 回だけ呼びます。通信失敗や HTTP 429 のときに古いキャッシュがあれば、`stale: true` と理由を付けて返します。

既定では `verification_script`、`verification_output`、`evidence_json` を含めません。生スクリプトや証拠が必要な場合だけオプションを指定します。長文フィールドは `--max-chars` で切り捨て、`truncated: true` を付けます。削除済み finding は古い要約やスクリプトを返さず、`status: "tombstoned"` だけを返します。

finding ID は 1 以上 `2**63 - 1` 以下の整数のみ受け付け、`0`・負数・範囲外の値は上流へ問い合わせず `invalid_arguments`（終了コード 2）で終了します。`--max-chars` は 1 未満を指定するとエラーです。

### 5. ローカル索引の状態を確認する

```bash
audit-science status
```

`status` は Web 接続せず、未同期でも終了コード 0 で `coverage: "not_synced"` を返します。

### バージョンとヘルプ

`audit-science --version` はサブコマンドなしで実行でき、終了コード 0 で `{"ok": true, "version": "<version>"}` という単一 JSON を標準出力へ返します。`audit-science --help`（および各サブコマンドの `--help`）だけは例外で、人間向けのテキストを標準出力へ出力します。

## 出力と終了コード

成功時も失敗時も、標準出力へ単一の JSON オブジェクトを出力します（`--help` の人間向けテキスト出力を除く）。進捗と人間向け警告は標準エラーへ出力します。`Ctrl-C` などで中断された場合はトレースバックを出さず、`error: "interrupted"` の単一 JSON を標準出力へ出して終了コード 1 で終了します。

| 終了コード | 意味 |
| --- | --- |
| 0 | 正常完了。finding が見つかった場合も 0 |
| 1 | 実行時エラー。ネットワーク障害、HTTP 429、5xx 枯渇、スキーマ変更、同期件数の異常減少・未取得完了、他ソフトの DB、予期しない例外、キーボード中断（`interrupted`） |
| 2 | 利用エラーまたは前提未達。引数不正、ファイル不在、バイナリ入力、サイズ超過、未同期の `index_not_ready` |

鮮度は最終同期からの経過時間で判定します。24 時間以内は `fresh`、24 時間超は `warn`、168 時間超は `stale_index: true` です。`stale_index` でも結果は隠さず、現役 finding の一致は `attention` の `stale_finding_unverified` として返します。

`check`、`search`、`status` は Web 接続しません。Web 接続するのは `sync-index` と `get` だけです。

## データ保存先と設定

既定のデータベースは OS 標準のユーザーデータ領域に置かれます。

- Windows: `%LOCALAPPDATA%\audit-science\index.db`
- macOS: `~/Library/Application Support/audit-science/index.db`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/audit-science/index.db`

| 環境変数 | 対応フラグ | 用途 |
| --- | --- | --- |
| `AUDIT_SCIENCE_DB_PATH` | なし | ローカル SQLite 索引のパスを上書きする |
| `AUDIT_SCIENCE_BASE_URL` | なし | RPC 接続先を上書きする。テスト用 |

DB スキーマのバージョンが一致しない場合は、既存 DB を `<db_path>.bak` へ 1 世代だけ退避してから再作成します。`PRAGMA application_id` が自ツールの値でないファイルには一切触れず、`foreign_database` で終了します。

## AI エージェントでの利用

`SKILL.md` を利用中の AI エージェントの skills ディレクトリへ配置します。例として `~/.dsh/skills/audit-science/SKILL.md` に置きます。スキルは、執筆・調査の最後に `check --file` を 1 回実行し、未同期や `stale_index` のときに AI が勝手に `sync-index` を実行せず、利用者へ同期の負荷（現在は約 44 リクエスト前後、所要時間はページ数と応答速度に依存）を説明して確認を行うことを定めます。

## 免責・運用方針

- 本リポジトリは監査データ本体を一切同梱・再配布しません。
- 外部アクセスは全プロセス合算で 1 秒 1 リクエスト、同時 1 本に厳格制限します。HTTP 429 を受けた場合はサーキットブレーカーを開いて停止します。
- audit.science の `confirmed` は公式判定ではありません。監査レコードに未該当でも、論文が誤りでないことを意味しません。
- audit.science の運営者から利用停止・公開停止の要請があった場合は、速やかに取り下げます。

## ライセンス

AGPL-3.0-or-later. 詳細は `LICENSE` を参照してください。
