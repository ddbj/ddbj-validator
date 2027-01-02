# DDBJ Validator

DDBJ Validator は、DDBJ (DNA Data Bank of Japan) に登録するアノテーションファイル（`.ann`）と塩基配列 FASTA ファイル（`.fasta`）の構文や整合性を検証・自動修正するためのコマンドラインツールです。

本ツールはローカルでのフォーマットチェックに加え、NCBI Taxonomy API と連携し、登録前の詳細なバリデーション（Taxonomy に依存した整合性確認など）を行うことができます。

DDBJ の既存チェックツールである [jParser](https://www.ddbj.nig.ac.jp/ddbj/parser.html) による構文チェック、[transChecker](https://www.ddbj.nig.ac.jp/ddbj/transchecker.html) による CDS アミノ酸翻訳機能に加え、Taxonomy に依存した確認や [INSDC Minimal Specifications](https://www.insdc.org/insdc-minimal-specifications/) で定められた要件を検証する機能を提供しています。

## ベータ版リリース

2026年5月18日、本ツールをベータ版としてリリースいたしました。  
いずれは正式版の公開を目指して開発を進めておりますが、現在は初期段階であり、一部に不具合が含まれている可能性がございます。今後の品質向上のため、広くユーザの皆様からのフィードバックを募集しております。  
不具合の報告や改善のご要望などは [GitHub Issues](https://github.com/ddbj/ddbj-validator/issues) や [DDBJ Validator フォーム](https://docs.google.com/forms/d/e/1FAIpQLSeNybDSYLbS3oMHruheAtaXQOArsT_s7ezjJr-Q5r_YWENZIA/viewform?usp=header)よりお寄せください。

## ルールリスト

現在適用されているバリデーションルールの詳細については、スプレッドシート [Validation rules](https://docs.google.com/spreadsheets/d/1Bb4yG0UeC5Y-oem7cMZFHhL1PtvuXG73tqQs5_tr-sw/edit?gid=0#gid=0)を参照してください。

## Docker を使った方法

### インストール

本ツールを実行するには、Docker がインストールされている必要があります。

* Windows/macOS: [Docker Desktop](https://www.docker.com/products/docker-desktop/) をインストールしてください。
* Linux: [Docker Engine](https://docs.docker.com/engine/install/) をインストールしてください。

以下のコマンドで最新のイメージを取得します。

```bash
docker pull ghcr.io/ddbj/ddbj-validator:latest

```

### 使い方

#### A. ラッパースクリプトを使用する（推奨）

リポジトリに含まれるスクリプトを使用すると、複雑な Docker コマンドを入力せずに実行できます。

**macOS/Linux (Unix 系)** `ddbj-validator-seq.sh` があるディレクトリで実行します。

```bash
# 実行権限を付与（初回のみ）
chmod +x ddbj-validator-seq.sh

# 実行（カレントディレクトリのファイルを検証）
./ddbj-validator-seq.sh [オプション] [検証対象ディレクトリ]

```

対象ディレクトリを省略した場合、カレントディレクトリが対象となります。

**Windows** コマンドプロンプトまたは PowerShell で `ddbj-validator-seq.bat` を実行します。

```bash
ddbj-validator-seq.bat [オプション] [検証対象ディレクトリ]

```

#### B. Docker コマンドを直接実行する

直接 `docker run` で実行する場合の基本構造は以下の通りです。カレントディレクトリをコンテナの /data にマウントし、そこを作業ディレクトリとして実行します。不正フォーマットなどの自動修正（Autofix）を行う際、対話式でキーボード入力を受け付けるために `-it` オプションを指定します。

```bash
# macOS/Linux
docker run -it --rm -v $(pwd):/data -w /data ghcr.io/ddbj/ddbj-validator:latest [オプション] target_directory

# Windows (PowerShell)
docker run -it --rm -v "${PWD}:/data" -w /data ghcr.io/ddbj/ddbj-validator:latest [オプション] target_directory

```

## pip を使った方法

システムの Python 環境への影響を避けるため、仮想環境（`venv` など）の利用を推奨します。（前提条件: Python 3.x, Git）

### インストール

1. リポジトリをクローンし、プロジェクトのディレクトリに移動します。

```bash
git clone https://github.com/ddbj/ddbj-validator
cd ddbj-validator

```

2. Pythonの仮想環境を作成し、アクティベートします。

```bash
# macOS/Linux (Unix 系)
python -m venv .venv
source .venv/bin/activate

# Windows (コマンドプロンプト/PowerShell)
python -m venv .venv
.venv\Scripts\activate

```

3. `pip` を使用してパッケージをインストールします。

```bash
pip install .

```

### 使い方

インストール後は、専用のコマンドラインツールとして実行できます。
仮想環境がアクティベートされている状態（コマンドプロンプトの先頭に (.venv) などが表示されている状態）であれば、直接 ddbj-validator コマンドを使用できます。

```bash
# 基本的な実行（対象ディレクトリ内のファイルを検証）
ddbj-validator [オプション] [検証対象ディレクトリ]

```

仮想環境をアクティベートしていない状態から実行する場合は、実行ファイルのパスを直接指定してください。

```bash
# 仮想環境をアクティベートしていない場合 (macOS/Linux の例)
.venv/bin/ddbj-validator [オプション] [検証対象ディレクトリ]

```

## 主要なコマンドラインオプション

* `-o`, `--out-dir` レポート結果（Summary, Details）や自動修正済みファイルの出力先ディレクトリを指定します。
* `-n`, `--ncbi-api` (推奨) NCBI API を利用して Taxonomy の検証を行います。DDBJ のデータベースへの接続はスキップされます。
* `-l`, `--local` 完全にローカルな環境で動作します。DB および API へのアクセスをスキップし、ファイルのチェックのみを行います。
* `-f`, `--force-fix` フォーマットエラーや修正事項（Autofix）が見つかった際、対話プロンプトでの確認をスキップしてすべて自動適用します。
* `-j`, `--jobs` 並列処理するプロセス数を指定します。指定しない場合は環境に合わせて自動設定されます（最大8）。`0` を指定すると、利用可能なすべての CPU コアを使用します。
* `--clean` 実行の前に、出力ディレクトリの `fixed/`・`aa/`・`reports/` の中身を消します。指定しない場合は、同じ名前のファイルを上書きするだけで、ほかのファイルは残ります。これらのディレクトリに自分のファイルを置いている場合は、付けないでください。
* `--scope {common,source,all}` 検証する範囲を選びます。`common` は COMMON だけ（`--common-only` と同じ）、`source` は COMMON と各エントリの source feature だけ、`all`（既定）はすべてです。`common` と `source` は FASTA を読みません。下の「検証する範囲を絞る」を参照してください。
* `--common-only` `--scope common` と同じです（後方互換）。アノテーションファイルの COMMON エントリだけを検証します（SUBMITTER / REFERENCE / DBLINK / ST_COMMENT / KEYWORD / DATATYPE / DIVISION など）。エントリ部と FASTA は読まないため、大きなファイルでもすぐに終わり、FASTA が無くても実行できます。レポートだけを出力し、自動修正（`fixed/`）は行いません（`-f` は無視されます）。エントリ部が無いと判定できないチェック（DBLINK や organism がファイル内のどこにも無い、など）は行いません。
* `--summary-table` 複数のファイルをまとめて見るための表を `reports/` に追加で出力します。`validation_report_table.txt` には、rule id ごとに何ファイル・何件出たかと、同じ出方をしたファイルをまとめた一覧（全 entry に出た rule は `all entries`）を書きます。`validation_report_table.tsv` は、ファイル × rule id の件数の表です（Excel で開けます）。
* `--ncbi-api-key` NCBI API へのリクエスト制限を緩和するための API キーを指定します。
* `--help` 利用可能なすべてのオプションと詳細を確認します。

#### 実行例

NCBI API（`-n`）を利用し、結果を output（`-o`）フォルダに出力し、並列数4（`-j 4`）で実行する場合：

**Docker (ラッパースクリプト) の場合:**

```bash
./ddbj-validator-seq.sh -n -o output_directory -j 4 target_directory

```

**pip (直接コマンド実行) の場合:**

```bash
ddbj-validator -n -o output_directory -j 4 target_directory

```

### COMMON だけを検証する（`--common-only`）

アノテーションファイル（`.ann`）の COMMON エントリだけを検証します。エントリ部が大きいファイルでも数秒で終わるので、配列やエントリ部のアノテーションを用意する前に、登録者情報・文献・DBLINK などを先に確認したいときに使います。

```bash
# Docker (ラッパースクリプト)
./ddbj-validator-seq.sh --common-only target_directory

# pip
ddbj-validator --common-only target_directory

# .ann ファイルを直接指定（FASTA は不要）
ddbj-validator --common-only submission.ann
```

- **検証する項目**: COMMON に書かれた SUBMITTER、REFERENCE、DBLINK、ST_COMMENT、KEYWORD、DATATYPE、DIVISION、DATE、TOPOLOGY など
  - 書式や管理語彙のチェックをします。
  - DATATYPE に必要な KEYWORD、ST_COMMENT、DBLINK がそろっているかを確かめます。
  - 内部 DB を使う既定モードでは、DBLINK の BioProject / BioSample / DRR が登録されているかと、その状態を確かめます。`-n` では NCBI/EBI の accession が公開されているかだけを確かめます。
  - 内部 DB を使う既定モードでは、連絡先が BioSample の登録者と一致するかも確かめます。
- **読まないもの**
  - `.ann` は最初のエントリ（COMMON 以外）の行で読むのをやめます。
  - FASTA は読みません。`.ann` だけのディレクトリやファイルでも実行できます。
- **行わないこと**
  - エントリや配列のチェックは行いません。source の organism、feature とその location、翻訳、Taxonomy の照合も含みます。
  - エントリ部が無いと判定できないチェックも行いません。例: ファイル内のどこにも DBLINK や organism が無い場合の警告。
    - 例えば DBLINK をエントリ側に書いた登録では、COMMON に無くても警告しません。
  - COMMON テンプレート（COMMON に書いた source などをエントリへ展開する書き方）の feature は検証しません。
- **出力**
  - `reports/` のレポートだけを出力します。ヘッダーに `Scope: COMMON only (entries and sequences were not validated)` と書かれます。`--json` では `"scope": "common_only"` が付きます。
  - submission type（WGS、TSA、EST など）も出力します。推定はせず、COMMON の DATATYPE と DIVISION の申告から決めます（TPA と WGS を分けて書いた場合は `TPA-WGS`）。ヘッダーに `Submission Type: WGS` と書かれ、`--json` では `"submission_type"`（全ファイルで同じならその値、ばらつけば `null`）と、ファイルごとの `"submission_types"`（`datatypes`、`divisions`、`keywords`、`candidates`）が付きます。申告が無いときや KEYWORD と合わないときは、KEYWORD から逆引きした type を `candidates` に入れます。
  - 自動修正は行わず、`fixed/` と `aa/` は作りません。`-f` は無視されます。
- `-n`、`-l`、`-o`、`--json` などのほかのオプションと一緒に使えます。

エントリ部まで含めた最終確認は、`--common-only` を付けない通常の実行で行ってください。

### COMMON と source だけを検証する（`--scope source`）

COMMON と、各エントリの source feature（とエントリに書いた DBLINK などのメタデータ）だけを検証します。CDS などほかの feature と FASTA は読まないので、大きな登録でも短時間で終わります。生物名・採取地・採取日などのサンプル情報を先に確認したいときに使います。

```bash
ddbj-validator --scope source target_directory
ddbj-validator --scope source -f submission.ann   # FASTA は不要
```

- **検証する項目**: `--common-only` の項目に加えて、source の qualifier（organism、mol_type、collection_date、geo_loc_name、lat_lon、strain など）、Taxonomy の照合、BioSample との突合、DATATYPE ごとに必要な source qualifier と mol_type。ファイル内のどこにも organism や DBLINK が無い場合の警告も出します。
- **行わないこと**: source 以外の feature（CDS、gene など）とその location、翻訳、配列のチェック、ann と FASTA のエントリの突合。
  - COMMON テンプレート（COMMON に書いた `source 1..E` を FASTA の各エントリへ展開する書き方）の source は、展開先のエントリが FASTA にしか無いので検証しません。
- **出力**
  - ヘッダーに `Scope: COMMON and source features (other features and sequences were not validated)` と書かれ、`--json` では `"scope": "common_source"` が付きます。submission type も `--common-only` と同じ形で出力します。
  - 自動修正（`-f` または対話）は行い、`fixed/` に修正済みの `.ann` を書きます。`.ann` は全行を出力します（読み飛ばした CDS なども元のまま残ります）。FASTA は読まないので、`fixed/` の FASTA と `aa/` は作りません。
  - `-b` は無視されます。

最終確認は `--scope` を付けない通常の実行で行ってください。

### submission type を返す（`--scope common` / `--scope source`）

`--scope common`（`--common-only`）と `--scope source` では、検証結果と一緒に submission type（WGS、TSA、EST など）を返します。COMMON だけで決まるので、大きな登録でもすぐに分かります。通常の実行（`--scope all`）では返しません。

- **決め方**: 推定はせず、COMMON に書かれた申告から決めます。
  - DATATYPE（WGS、TSA、TLS、TPA、MGA、TPA-WGS など）を優先します。TPA と WGS を別々に書いた場合は `TPA-WGS` にまとめます。
  - DATATYPE が無ければ、type にあたる DIVISION（CON、ENV、EST、GSS、HTC、HTG、STS、SYN、TSA）を使います。
  - どちらも無ければ `null`（テキストでは `not declared`）です。
  - 申告が無いときや KEYWORD と合わないときは、KEYWORD から逆引きした type を `candidates` に入れます（例: KEYWORD `WGS` があるのに DATATYPE が無い → `["WGS"]`）。
- **テキスト**: ヘッダーとコンソールに `Submission Type: WGS` と出ます。複数ファイルならファイルごとに `[ファイル名]` を付けた行になります。
- **JSON（`--json`）**:

```json
{
  "scope": "common_only",
  "submission_type": "WGS",
  "submission_types": [
    {"file": "a.ann", "submission_type": "WGS", "datatypes": ["WGS"], "divisions": [],
     "keywords": ["WGS", "STANDARD_DRAFT"], "candidates": []}
  ],
  "validity": true, "stats": {"...": 0}, "messages": []
}
```

  - `submission_type` は全ファイルで同じならその値、ばらつけば `null` です。ファイルごとの値は `submission_types` を見てください。
  - `scope` は `--scope source` のとき `"common_source"` です。
- **Web API**: `ddbj_annotation` ロールに `.ann` を送ると、同じ形で `result` に入ります。`scope` フォームで `common`（既定）か `source` を選べます。

### DDBJ Record（v3 JSON）を検証する（`-r`）

```bash
# DDBJ Record 入力（v3 JSON。record の sequences.entries と features を検証する）
ddbj-validator ddbj -r record.json --json
```

`.ann` と FASTA の代わりに、塩基配列（Trad）の DDBJ Record を検証します。検証は、前処理から
レポートまで `.ann` と FASTA のファイルを前提にしているので、Record を同じ内容の `.ann` / FASTA に
書き出してから、そのまま通します（出力先の `record/`。検証のための一時ファイルで、登録に使う
ものではありません）。Record のどこを `.ann` の何に書くかは `apps/ddbj/record_reader.py` の
docstring にまとめてあります。要点:

- **結果には Record の場所が付きます。** JSON レポートの `messages[].record_path`（JSON Pointer。
  例 `/features/4529/qualifiers/transl_except/0`）です。feature についての結果は feature を、
  qualifier を名指す結果はその（最初の）値を指します。`line_number` は書き出した `.ann` の行です。
  テキストのレポートでは `Line[N]` の代わりに出ます。
- record のもの（`submission.submitters`、`sequences.publications`、`sequences.keywords` など）は
  COMMON に、entry のものはその entry の下に書きます。`common_source` は entry の主たる source に
  重ねて書きます（COMMON のテンプレートにはしません）。
- **`DATATYPE` は Record に無いので、`sequences.keywords`（無ければ `provenance.submission_category`）
  から決めます。** `WGS` / `TLS` / `TPA…` / `MGA`。TSA は `DIVISION` です（entry が別の division を
  言わない限り）。`DIVISION` は COMMON に 1 つなので、entry の division は全部が同じときだけ書きます。
- **`.ann` に書けないものは検証されません。** taxonomy_id、accession、GFF 由来の項目などです。
  書くと意味が変わるものは、書かずに reader の結果として報告します: `sequence_id` がどの entry も
  指さない・type の無い feature（`RCD0010`）、sequence の無い・書くものの無い entry（`RCD0020`）、
  contig の entry（`RCD0030`）、record と entry の両方にある keywords / structured_comments の
  entry 側（`RCD0040`）、そのほか（`RCD0050`: entry ごとに違う division、どの entry も指さない
  relation、形の違う qualifier）。
- `.ann` の約束に収まらない値（非 ASCII、値の中の `"`、1 万字を超える値など）は直さずに書くので、
  `.ann` のときと同じルールが指摘します。行や列を割る文字（改行・タブ）だけは空白にします。
- autofix はしません（`fixed/`・`aa/` を作りません）。Record は書き換えません。前処理が `.ann` に
  対してする掃除（前後の空白や `"`、連続する空白）は Record には及ばないので、auto-cleanup ではなく
  warning として出します。
- entry が object でない、alias が文字列でない・空・重複する Record は、検証を始めずに断ります。
  スキーマ検証（`ddbj-record`）はまだ通していません。
- Record を丸ごとメモリに読みます。大きなセットには向きません。
- reader 自身の結果のうち error（`RCD0010`・`RCD0020`）は ignore できません（JSON の `external` が
  `false`）。検証されなかったものがある、という報告のためです。warning は ignore できます。
- Web API では `ddbj_record` に `record_db=trad` を付けて送ります（下の Web API の節）。

### NCBI API の設定（推奨）

`-n` オプションで NCBI API（E-utilities）を利用する場合、NCBI の利用ガイドラインに沿って
実行ディレクトリに `.env` を作成し、以下のいずれかを設定することを推奨します（ツールが自動で読み込みます）。

NCBI からの推奨は「**API キーが望ましい。無ければ最低限メールアドレス**」です。

```ini
# 推奨: API キー（NCBI アカウントで取得。レート制限が 3→10 req/s に緩和され、利用がアカウントに紐づく）
NCBI_API_KEY=あなたの_NCBI_API_KEY文字列

# API キーが無い場合は、連絡先メールアドレスの設定を推奨
#（過剰アクセス時に NCBI から事前連絡を受けられ、予告なしのブロックを避けやすい）
NCBI_API_EMAIL=あなたのメールアドレス
```

- **API キーも メールアドレスも未設定**でも動作しますが、レート制限は 3 req/s（IP 単位）で、
  超過時に一時ブロックされる可能性があります。頻繁に利用する場合は `NCBI_API_KEY` の取得を推奨します。
- API キーは [こちら](https://www.ncbi.nlm.nih.gov/books/NBK25497/#chapter2.Usage_Guidelines_and_Requiremen#chapter2.API_Keys)から取得できます。

## メモリ使用量

`ddbj` は、登録ファイルの組（`.ann` と FASTA）を 1 組ずつ 1 つのプロセスで検証します。`-j` を指定すると、その数の組を同時に検証するので、必要なメモリは**同時に検証する組のメモリの合計**になります。メモリ不足（OOM）で強制終了しないよう、下の目安で `-j` を決めてください。

【1 組あたりのメモリの目安】

```
FASTA のサイズ ＋ 最も長い配列の長さ × 2 ＋ .ann のサイズ × 10 ＋ 約 0.1 GB
```

* 配列はすべてメモリに載るので、FASTA のサイズ分は必ず使います。
* 配列を読み込むとき、一時的に「最も長い配列の 2 本分」を使います（染色体レベルのアセンブリで効きます）。
* `.ann` の feature が多い（数十万〜数百万行）と、`.ann` のサイズのおよそ 10 倍を使います。

【実測値】（`-j 1`。1 組の検証の最大使用量）

| データ | FASTA | 最長の配列 | .ann | メモリ |
|---|---|---|---|---|
| 配列 300 本（各 6.3 Mb） | 1.9 GB | 6.3 Mb | 0.7 MB | 2.1 GB |
| 染色体 4 本（各約 400 Mb） | 1.6 GB | 400 Mb | 0.4 MB | 2.5 GB |
| assembly_gap 100 万個 | 0.4 GB | 0.4 Mb | 111 MB | 1.7 GB |

【`-j` の決め方】

* 同時に検証される組のメモリの合計がマシンのメモリに収まるようにします。たとえば上の「染色体 4 本」と同じ大きさの組が 4 つあるとき、`-j 4` で約 10 GB 使います。
* 数 GB の FASTA（ヒトなど真核生物のゲノム）を複数検証するときは、大きい組の数だけ `-j` を上げるとメモリが足りなくなることがあります。メモリが足りなければ `-j` を下げてください。
* `-j` を指定しないときは、CPU の数に合わせて自動で決まります（最大 8）。

## 動作の仕組みと出力結果

ツールを実行すると、指定したディレクトリ内の `*.ann` と `*.fasta` のペアを自動的に検索し、検証を行います。
検証が完了すると、出力ディレクトリ（指定がない場合は対象ファイルと同じディレクトリ）に以下のフォルダ群が生成されます。

* `reports/` 検証結果の各種レポートテキストが格納されます。
    * `validation_report_summary.txt`: エラー（ERROR/FATAL）や警告（WARNING）のサマリー です。ルールごとの発生件数を確認できます。
    * `validation_report_details.txt`: エラーや警告が発生した行番号やメッセージの全リストです。
    * `autofix_confirmation_summary.txt`: Autofix（自動修正）の提案一覧です。
* `fixed/` 承認された Autofix（または、`-f` オプションで自動適用された修正）が反映されたファイルが格納されます。
* `aa/` CDS feature から翻訳されたアミノ酸配列（FASTA 形式）が格納されます。

再実行すると、同じ名前のファイルは上書きされますが、それ以外の前回のファイルは残ります（登録ファイルの名前を変えて再実行した場合など）。今回の実行で書かれなかったファイルが `fixed/` や `aa/` にあると、実行の最後に警告を表示します。前回の出力を消してから実行するには `--clean` を付けてください。

# 各データベースの検証（サブコマンド）

本ツールは塩基配列アノテーション（`ddbj`）以外にも、DDBJ の各データベースの登録データを
サブコマンドで検証できます。第 1 引数がサブコマンド名でない場合は暗黙的に `ddbj` が補完されるため、
`ddbj` サブコマンドは省略できます（上記「使い方」はこの `ddbj` の説明です）。

| サブコマンド | 対象 | 入力 |
|---|---|---|
| `ddbj`（省略可・既定） | 塩基配列アノテーション | `.ann` ＋ FASTA のペア（ディレクトリ） / DDBJ Record（v3 JSON） |
| `bioproject` | BioProject | XML / DDBJ Record（v3 JSON） |
| `biosample` | BioSample | XML / TSV / DDBJ Record（v3 JSON） |
| `dra` | DRA（Sequence Read Archive） | Submission/Experiment/Run/Analysis XML / DDBJ Record（v3 JSON） |
| `gea` | GEA（Genomic Expression Archive） | MAGE-TAB（IDF/SDRF） |
| `metabobank`（`mb`） | MetaboBank | MAGE-TAB（IDF/SDRF） |

## 共通事項

- **実行モード**（`ddbj` 以外の 5 サブコマンド共通）
  - 既定（フラグ無し）: **NCBI API モード**（内部 DB・権限検証をスキップ、Taxonomy は NCBI API で確認。一般ユーザ向け）
  - `-l`, `--local`: 完全ローカル（DB・API アクセスなし）
  - `-n`, `--ncbi-api`: NCBI API モード（明示。既定と同じ）
  - `-d`, `--internal-db`: 内部 DDBJ DB を使う **curator モード**（権限検証あり）
  - 環境変数 **`DDBJ_VALIDATOR_INTERNAL_DB=1`** で、フラグ無しの既定を curator（内部 DB）モードにできます（`.env` 可）。`-l`/`-n`/`-d` は常に優先。
  - `--account <submitter_id>` は **内部 DB モードでのみ有効**（他モードと併用するとエラー終了）。
- **出力**: `-o`/`--out-dir` 指定先（省略時は入力ファイルの親）に `reports/` を作成し、
  `validation_report_summary.txt` と `validation_report_details.txt` を出力します。
  `-j`/`--json` を付けると代わりに `validation_report.json` を出力します。
  - 注: `-j` の意味はサブコマンドで異なります。**`ddbj` のみ `-j` は並列数**（JSON は `--json`）。
    それ以外（`bioproject`/`biosample`/`dra`/`gea`/`metabobank`）は **`-j`/`--json` が JSON 出力**です。

## Web API（`apps/webapi`）

`POST /validation` にアップロードして非同期に検証し、`GET /validation/{uuid}/status` で
状態を、`GET /validation/{uuid}` で結果を取ります。**どの validator を動かすかは
アップロードのフィールド名（ロール）で決まります**。

| ロール | 中身 |
|---|---|
| `biosample` | BioSample XML（`.xml`）または TSV |
| `bioproject` | BioProject XML |
| `dra_submission` / `dra_experiment` / `dra_run` / `dra_analysis` | DRA XML |
| `gea_idf` / `gea_sdrf`、`metabobank_idf` / `metabobank_sdrf` | IDF / SDRF |
| `ddbj_record` | DDBJ Record（v3 JSON） |
| `ddbj_annotation` | 塩基配列のアノテーションファイル（`.ann`）。**COMMON（`scope=source` なら COMMON と source）だけを検証**し（`ddbj --scope`）、結果に `submission_type` / `submission_types` が付きます。FASTA は受け付けません |

同時に送れるフォームフィールド:

| フィールド | 対象 | 意味 |
|---|---|---|
| `submitter_id` | 全部 | 権限系ルールが使う account。内部 DB モードでのみ効きます |
| `submission_id` | `record_db` が `trad` の `ddbj_record` 以外 | 自分自身を除外するために使う（`BP_R0004` / `BS_R0091`）。DRA の `ddbj_record` では submission id（省略時は submission の alias から導く）。`record_db` と接頭辞が食い違えば 400（`record_db` を省略したときは推測した DB と比べ、食い違えば run が `error`） |
| `package` | `biosample` の XML / TSV | TSV の package。**`ddbj_record` と併用すると 400**（record は sample ごとに package を持つため） |
| `record_db` | `ddbj_record` | `bioproject` / `biosample` / `dra` / `trad`（塩基配列。`ddbj -r` で検証する）。省略時は record の top-level から推測 |
| `scope` | `ddbj_annotation` | `common`（既定）/ `source`。`source` は自動修正を全部当て、修正済みの `.ann` を `GET /validation/{uuid}/fixed` で取れます。ほかの値や、`ddbj_annotation` 以外と併用すると 400 |

**`ddbj_record` だけはロールで validator が決まりません。** DDBJ Record は 1 ドキュメントに
projects と samples（と DRA の experiments / runs / analyses）を同居させられるためで、
`record_db` で指定します。省略した場合は top-level（`projects` → `bioproject`、`samples` →
`biosample`、`experiments` / `runs` / `analyses` → `dra`、`sequences` → `trad`）を見て決めますが、同居していると
決められないので断ります。塩基配列の record は `projects`（locus_tag の prefix）を持つことがあるので、
`record_db=trad` を付けて送ってください。SRA の STUDY / SAMPLE から来た projects / samples を持つ DRA の
record もこれに当たります。指定すると振り分けの
ために全文をパースしなくて済むので、サンプル数の多い record では指定するほうが軽くなります。

受付時に分かる入力の誤り（未知の `record_db`、ロールと合わないフィールド）は `400` で
返します。ファイルを読んで初めて分かる誤りは `202` のあと `GET /validation/{uuid}` の
`404`＋本文で返ります。

## BioProject（`bioproject`）

BioProject 登録データ（XML または DDBJ Record）を検証します。

```bash
# XML 入力
ddbj-validator bioproject -x PSUB012060.xml

# DDBJ Record 入力（v3 JSON。record の projects[] を検証する）
ddbj-validator bioproject -r PSUB012060.json
```

- 入力: `-x`, `--xml` または `-r`, `--record`（どちらか必須）。
- モード: 既定 NCBI API。内部 DB モード（`-d`）では umbrella/locus_tag/重複チェック用のメタ情報を取得します。
- サンプル: `docs/bioproject/PSUB003313.xml` ほか。

### DDBJ Record（v3 JSON）入力について

BioSample と同じ考え方で、`record_reader` が XML と同じ内部モデルを組みます。対応関係は
`apps/bioproject/record_reader.py` の docstring にまとめてあります。要点:

- **`projects[]` のみを見ます。** `projects` が無い（空の）record は「指摘ゼロ」ではなく
  入力エラーとして落とします。XML と同じく 1 登録 = 1 project で、2 つ以上あれば
  `BP_R0037` です（v3 の `projects` が list なのは SRA の study なども載せるため）。
- **`projects` と `samples` が同居していても `projects` だけを読みます。** 登録は DB ごとに
  行い、BioProject として登録するときに読まれるのは `projects` だけなので、片方だけを
  検証するのが正しい振る舞いです。読まなかったことは **`level: info` の結果として
  レポートに出します**（`validity` にも error/warning 数にも影響しません）。
  web api では**どちらとして検証するかが決まらない**ので、`record_db` フォーム
  フィールド（`bioproject` / `biosample`）で指定してください。省略時は top-level から
  推測し、同居していれば「推測できない」として断ります。空の list は無いのと同じですが、
  list でない値（`"samples": {}` など）は形が違うだけで在るものとして数えます。
- スキーマ検証はドキュメント全体にかけますが、**担当外（`samples` 側）の違反は
  `warning`** にします。v3 モデルは `extra="forbid"` なので `samples` 側の独自キー 1 つで
  ドキュメント全体が invalid になり、それを error にすると BioProject の curator が
  直せない瑕疵で BioProject の `validity` が false になるためです。
  なお **`[record]` extra が入っていない環境ではスキーマ検証そのものが動きません**
  （`_shape_errors` は `projects` しか見ないので、壊れた `samples` は何も報告されません）。
- **同一ドキュメント内の相互参照は解決されません。** `BP_R0021` は locus_tag prefix と
  BioSample の組を **BioSample DB に問い合わせて**確かめ、`BP_R0022` は accession の形を
  見ます。同居する sample を `locus_tag_prefix[].biosample_id` から指しても accession は
  登録後にしか存在しないので通りません。実際にはそういう書き方は起こりません
  （参照先は必ず登録済み）が、落ちるときは黙って通らず error になります。
- 語彙は XML と同じ e- 接頭辞付き（`eOther` / `eMonoisolate`）。変換表は置いていません。
- **v3 が XML を表現しきれず、評価できないルールが 3 つあります。**
  `BP_R0016`（umbrella の member を表す関係が v3 で未確定 — 該当する record では
  `level: info` の結果としてレポートに「評価できなかった」と出します。`validity` にも
  error/warning 数にも影響しません）、
  `BP_R0040`（`ProjectTypeTopSingleOrganism` を表現できない）、
  `BP_R0015`（Publication の自由記述 reference にあたる slot が無い）。
  `apps/bioproject/tests/run_record_parity_test.py` の `_KNOWN_GAPS` に理由付きで
  列挙してあり、埋まったらテストが落ちて表から消せと言います。
- `locus_tag_prefix` は `{prefix, biosample_id}` の対である必要があります
  （v3 の途中まで `list[str]` でした。古い形は `BP_R0002` で弾きます）。
- `-s`, `--submission-id`: PSUB id。省略時はファイル名から拾いますが、Record は
  ファイル名に PSUB を含まないので、`BP_R0004`（既提出 project との重複）の自己除外を
  効かせたい場合は明示的に渡します。

## BioSample（`biosample`）

BioSample 登録データ（XML / TSV / DDBJ Record）を検証します。

```bash
# XML 入力
ddbj-validator biosample -x SSUB045342.xml

# TSV 入力（submission id / package はファイル名 SSUBxxxx.<Package>.txt から補完。-s/-p で明示指定可）
ddbj-validator biosample -t SSUB045342.Human.txt [-s SSUB045342] [-p Human]

# DDBJ Record 入力（v3 JSON。record の samples[] を検証する）
ddbj-validator biosample -r SSUB045342.json [-s SSUB045342]
```

- 入力: `-x`, `--xml` / `-t`, `--tsv` / `-r`, `--record`（いずれか 1 つ必須）。TSV は内部で XML に変換して検証します。
- `-s`, `--submission-id` / `-p`, `--package`: TSV の submission id / package。省略時はファイル名（`SSUBxxxx.<Package>.txt`）から補完。
  Record は submission id を持たないため `-s` で渡します（`-p` は Record では使えません。package は
  `samples[].package` から取るため、併用するとエラーになります）。
- autofix は常に自動適用され、修正済みファイルを `fixed/` に出力します。**形式は入力に従います**
  （XML/TSV 入力なら XML、Record 入力なら Record）。`reports/` には autofix 確認ファイルも出力します。
- モード: 既定 NCBI API。`-d` で内部 DB（account / BioProject / 登録済み locus_tag_prefix の取得）。
- サンプル: `docs/biosample/SSUB045342.xml` / `SSUB045342.txt` ほか。

### DDBJ Record（v3 JSON）入力について

[ddbj/ddbj-record-specifications](https://github.com/ddbj/ddbj-record-specifications) の v3 レコードを
そのまま入力にできます。検証ルールは XML/TSV と同じものが同じように動きます（`record_reader` が
XML と同じ内部モデルを組むため、ルールは入力形式を区別しません）。

対応関係と、v3 に無いために呼び出し側から渡す必要があるものは `apps/biosample/record_reader.py`
の docstring にまとめてあります。要点:

- **`samples[]` のみを見ます。** `projects` が同居していても読みません（BioProject として
  検証したいときは `bioproject` サブコマンド、web api なら `record_db=bioproject`）。
  読まなかったことは `level: info` の結果としてレポートに出します。
  `samples` が無い record は「指摘ゼロ」ではなく入力エラーとして落とします。
- BioProject 側と同じく、**スキーマ検証はドキュメント全体にかけ、担当外（`projects` 側）の
  違反は `warning`** にします。`[record]` extra が無ければスキーマ検証は動きません
  （`_shape_errors` は `samples` しか見ません）。
- `submission_id` は record が持たないので `-s` で渡します。**省略すると `BS_R0091` が
  そのサブミッション自身の locus_tag_prefix を重複として報告します**（警告を出します）。
  `--account` も同様に record からは取れず、省略すると権限系ルール（`BS_R0006` 等）は動きません。
- 値が typed slot（`organism` / `title` / …）と属性バッグのどちらに載っていても拾います。
  値は XML 入力と同じく全て strip します。
- **`organism` / `taxonomy_id` は typed slot へ引き上げたあと属性バッグから外します。**
  BioSample の XML はこの 2 つを `Description/Organism` に置き `<Attributes>` には残さないためで、
  バッグにも残すと属性を総なめするルールが余分な行を見ます（`BS_R0024` が、organism だけが
  違う 2 サンプルを「区別情報あり」と見なして警告を出さなくなります）。ルール側はこの 2 つを
  属性としては読んでいないので、外して失われる判定はありません。typed slot と属性の値が
  食い違う場合は typed slot を採り、その旨を stderr に警告します。
- **`attributes[].unit` は見ていません。** BioSample の XML/TSV に単位の概念が無く、ルールも
  単位を見ないためです。単位付きの値をどう扱うかは未決で、現状は値だけを検証します。
- スキーマ検証（`BS_R0098`）は `ddbj-record` パッケージを使います（`[record]` extra。
  Docker イメージには同梱済み）。入っていない場合でも reader が前提とする形の検査は行い、
  スキーマ検証を行わなかったことを stderr に警告します。
- autofix は typed slot と属性バッグの両方を揃えて書き戻します（片方だけ直すと、
  直したはずの record を再検証したときに同じ指摘が出なくなるため）。

## DRA（`dra`）

1 セッション分の DRA XML 群（Submission / Experiment / Run / Analysis）を検証します。

```bash
# ディレクトリ指定（中の *.xml をルート要素で役割自動判定）
ddbj-validator dra docs/dra/dradev-0062/

# ファイルを個別指定（--ana は任意）
ddbj-validator dra --sub xxx_submission.xml --exp xxx_experiment.xml --run xxx_run.xml [--ana xxx_analysis.xml]
```

- 入力: positional でディレクトリ、または `--sub`/`--exp`/`--run`/`--ana`（各複数指定可）で個別に。両者併用可。
  DDBJ Record は `-r`, `--record`（XML の指定とは併用不可）。
- `-s`, `--submission-id`: submission id。省略時は submission の alias から導きます（例 `amr_ddbj-0104_Submission`
  → `amr_ddbj-0104`）。`--account` が無ければ account もここから導きます。
- モード: 既定 NCBI API。`-d` で内部 DB（account・DB 依存ルール用メタ取得）。
- サンプル: `docs/dra/dradev-0062/`（analysis 無し）、`docs/dra/amr_ddbj-0104/`（analysis 有り）。

### DDBJ Record（v3 JSON）入力について

```bash
# DDBJ Record 入力（v3 JSON。record の submission / experiments / runs / analyses を検証する）
ddbj-validator dra -r DRA000001.json
```

BioProject / BioSample と同じ考え方で、`record_reader` が XML と同じ内部モデルを組みます。
SRA XML の各要素が v3 のどこに載るかは spec の対応表（ddbj-record-specifications の
`tests/fixtures/v3/mapping/sra.yml`）が正本で、読み方は `apps/dra/record_reader.py` の
docstring にまとめてあります。要点:

- **参照（`STUDY_REF` / `SAMPLE_DESCRIPTOR` / `EXPERIMENT_REF` / Analysis の `TARGET`）は
  object の中でなく、ルートの `relations` に書きます。** `source` がその object（accession で、
  無ければ alias で。同じ alias が複数あれば、その中での位置を `index` に）、`target.db` が相手の
  種類（`project` / `sample` / `experiment` / `run`）です。experiment → project / sample と
  run → experiment は `part_of`、analysis → project は `part_of`、analysis → sample / run は
  `derived_from` です。
- `library.layout` は要素名を小文字にした値（`single` / `paired`）です。それ以外は `DRA_R0002`。
- `submission.hold_date` を公開予定日として読みます（`DRA_R0006`）。XML 入力も同じ規則
  （`@target` の無い `HOLD` と `RELEASE` のうち最後のもの）で決めています。
- **XML では XSD が止めていたが v3 のスキーマは止めないもの**は、reader が `DRA_R0002` の
  error として報告します: `source` が record の中の何も指さない relation、XML では 1 つしか
  書けない参照（`STUDY_REF` など）が 2 つある object、未知の `library.layout`。
- `submission` の無い record に experiments / runs / analyses があれば `DRA_R0032` です。
  experiments / runs / analyses のどれも無い record は「指摘ゼロ」ではなく入力エラーとして落とします
  （submission だけでは数えません。BioProject / BioSample の record も submission を持つためです）。
- **`projects` / `samples` が同居していても読みません**（BioProject / BioSample として別に検証します）。
  読まなかったことは `level: info` の結果としてレポートに出し（テキストのレポートでは `[ INFO ]` 節）、
  そちら側のスキーマ違反は `warning` にします。
- XML との同値性は `apps/dra/tests/run_record_parity_test.py` がシナリオ全件で確かめています
  （`run_tests.py --record` で一緒に走ります）。

### DDBJ Record のテスト

DDBJ Record 入力のテストは、**既定では走りません**。ルールは XML を前提に足し・変えていくので、
XML 側の変更で Record の結果がずれても、XML 側の開発がその追随を待たずに進められるようにして
あります。ずれた分は Record 側（DDBJ Record 入力を担当する系統）が追随します。

```bash
# unit: Record のテストだけ。スキーマ（ddbj-record）が要るものは、入っていなければ skip
.venv/bin/python -m pytest -m record

# unit: XML も Record も全部
.venv/bin/python -m pytest -m "record or not record"

# E2E: XML の fixture に加えて、Record の fixture（.json / record.json）と XML との parity
.venv/bin/python apps/bioproject/tests/run_tests.py --record
.venv/bin/python apps/biosample/tests/run_tests.py --record
.venv/bin/python apps/dra/tests/run_tests.py --record
```

## GEA（`gea`）

GEA の MAGE-TAB（IDF / SDRF）を検証します。

```bash
# ディレクトリ指定（*.idf.txt / *.sdrf.txt を自動検出）
ddbj-validator gea docs/gea/magetab/E-GEAD-1103/

# ファイルを個別指定
ddbj-validator gea --idf E-GEAD-1103.idf.txt --sdrf E-GEAD-1103.sdrf.txt
```

- 入力: positional でディレクトリ、または `--idf` / `--sdrf`。
- モード: 既定 NCBI API。`-d` で内部 DB（BioSample 属性突合 `GEA_BS0001-0003`、参照先の登録確認 `GEA_REF`）。
- autofix: `-f`, `--force-fix` で全適用、または対話（提案ごとにキー入力）。日付 `/`→`-`、非推奨 null→`missing`、Experimental Factor Type の補完などを `fixed/` に出力。
- **BioSample ↔ SDRF 同期の autofix**（`GEA_BS0003` の値不一致）は双方向:
    - 既定（`[y]` / `-f`）= **BioSample → SDRF**（`fixed/` の SDRF を BS 値へ修正。入力 SDRF は変更しません）。
    - `-b`, `--biosample`（内部 DB 必須）併用時のみ **SDRF → BioSample**（`[b]`）を選べ、`biosample/` に SSUB 単位の BioSample 更新 TSV を出力します。
    - autofix の確認内容は `reports/autofix_confirmation_summary.txt` に出力されます。
- MetaboBank の MAGE-TAB など GEA 以外の入力を検出した場合はエラーで中断します。
- サンプル: `docs/gea/magetab/E-GEAD-1103/` ほか。

## MetaboBank（`metabobank` / `mb`）

MetaboBank の MAGE-TAB（IDF / SDRF）を検証します。`mb` は `metabobank` の別名です。

```bash
# ディレクトリ指定（*.idf.txt / *.sdrf.txt を自動検出）
ddbj-validator mb docs/mb/magatab/MTBKS231/

# ファイルを個別指定
ddbj-validator metabobank --idf MTBKS231.idf.txt --sdrf MTBKS231.sdrf.txt
```

- 入力: positional でディレクトリ、または `--idf` / `--sdrf`。
- モード: 既定 NCBI API。`-d` で内部 DB（BioSample 属性突合 `MB_SR0021-0023`。SDRF の全 Characteristics 属性を BioSample と突合）。
- autofix: `-f`, `--force-fix` で全適用、または対話（提案ごとにキー入力）。日付 `/`→`-`〔MB_IR0013〕、非推奨 null→`missing`〔MB_IR0021〕を `fixed/` に出力。
- **BioSample ↔ SDRF 同期の autofix**（`MB_SR0023` の値不一致。MetaboBank の SDRF は BioSample の引き写しのため双方向）:
    - 既定（`[y]` / `-f`）= **BioSample → SDRF**（`fixed/` の SDRF を BS 値へ修正。入力 SDRF は変更しません）。
    - `-b`, `--biosample`（内部 DB 必須）併用時のみ **SDRF → BioSample**（`[b]`）を選べ、`biosample/` に SSUB 単位の BioSample 更新 TSV を出力します。
    - autofix の確認内容は `reports/autofix_confirmation_summary.txt` に出力されます。
- GEA の MAGE-TAB など MetaboBank 以外の入力を検出した場合はエラーで中断します。
- サンプル: `docs/mb/magatab/MTBKS231/` ほか。

# DDBJ Validator

The DDBJ Validator is a command-line tool to validate and automatically fix the syntax and consistency of annotation files (`.ann`) and nucleotide sequence FASTA files (`.fasta`) for submission to the DDBJ (DNA Data Bank of Japan).

In addition to format validation, this tool uses the NCBI Taxonomy API to perform detailed validation such as taxonomy-dependent checks before submission.

Alongside the syntax validation by DDBJ's existing tool [jParser](https://www.ddbj.nig.ac.jp/ddbj/parser-e.html) and the CDS amino acid translation features of [transChecker](https://www.ddbj.nig.ac.jp/ddbj/transchecker-e.html), this tool provides taxonomy-dependent validations and checks required by the [INSDC Minimal Specifications](https://www.insdc.org/insdc-minimal-specifications/).

## Beta Release

On May 18, 2026, we released the tool as a beta version.  
While we are developing with the goal of an official release in the future, it is currently in its early stages and may contain some bugs. To help us improve the tool, we are actively seeking feedback from our users.   
Please submit bug reports, feature requests, or any other feedback via [GitHub Issues](https://github.com/ddbj/ddbj-validator/issues) or the [DDBJ Validator Form](https://docs.google.com/forms/d/e/1FAIpQLSeNybDSYLbS3oMHruheAtaXQOArsT_s7ezjJr-Q5r_YWENZIA/viewform?usp=header).

## Rule List

For details on the validation rules, please refer to the spreadsheet [Validation rules](https://docs.google.com/spreadsheets/d/1Bb4yG0UeC5Y-oem7cMZFHhL1PtvuXG73tqQs5_tr-sw/edit?gid=0#gid=0).

## Using Docker

### Installation

Docker must be installed to run this tool.

* Windows/macOS: Please install [Docker Desktop](https://www.docker.com/products/docker-desktop/).
* Linux: Please install [Docker Engine](https://docs.docker.com/engine/install/).

Download the latest image using the following command:

```bash
docker pull ghcr.io/ddbj/ddbj-validator:latest

```

### Usage

#### A. Using the Wrapper Script (Recommended)

You can execute the tool without entering complex Docker commands by using the scripts included in the repository.

**macOS/Linux (Unix-like)** Execute the script in the directory where `ddbj-validator-seq.sh` is located.

```bash
# Grant execution permission (first time only)
chmod +x ddbj-validator-seq.sh

# Execute (validates files in the current directory)
./ddbj-validator-seq.sh [Options] [Target Directory]

```

If the target directory is omitted, the current directory will be validated.

**Windows** Execute `ddbj-validator-seq.bat` in the Command Prompt or PowerShell.

```bash
ddbj-validator-seq.bat [Options] [Target Directory]

```

#### B. Running Docker Commands Directly

The basic structure for executing the tool directly via `docker run` is as follows. Mount the directory containing the files you want to validate to `/data` inside the container.

```bash
# macOS/Linux
docker run -it --rm -v $(pwd):/data -w /data ghcr.io/ddbj/ddbj-validator:latest [Options] target_directory

# Windows (PowerShell)
docker run -it --rm -v "${PWD}:/data" -w /data ghcr.io/ddbj/ddbj-validator:latest [Options] target_directory

```

## Using pip

To avoid affecting your system's Python environment, we recommend using a virtual environment (e.g., `venv`). (Prerequisites: Python 3.x, Git)

### Installation

1. Clone the repository and navigate to the project directory.

```bash
git clone https://github.com/ddbj/ddbj-validator
cd ddbj-validator

```

2. Create and activate a Python virtual environment.

```bash
# macOS/Linux (Unix-like)
python -m venv .venv
source .venv/bin/activate

# Windows (Command Prompt/PowerShell)
python -m venv .venv
.venv\Scripts\activate

```

3. Install the package using `pip`.

```bash
pip install .

```

### Usage

After installation, the tool can be run as a command-line tool. 
If your virtual environment is activated (typically indicated by (.venv) at the beginning of your command prompt), you can run the ddbj-validator command directly.

```bash
# Basic execution (validates files in the target directory)
ddbj-validator [Options] [Target Directory]

```

If the virtual environment is not activated, you must specify the direct path to the executable.

```bash
# When the virtual environment is not activated (Example for macOS/Linux)
.venv/bin/ddbj-validator [Options] [Target Directory]

```

## Main Command-Line Options (Common)

* `-o`, `--out-dir`: Specifies the output directory for the report files (summary, details) and auto-fixed files.
* `-n`, `--ncbi-api`: (Recommended) Uses the NCBI API for Taxonomy validation. Skips access to the DDBJ databases.
* `-l`, `--local`: Runs in a completely local environment. Skips access to databases and APIs, performing only file checks.
* `-f`, `--force-fix`: Automatically applies all fixes (Autofix) found, skipping the interactive confirmation prompt.
* `-j`, `--jobs`: Specifies the number of parallel processes. If not specified, it is automatically set according to the environment (maximum of 8). If `0` is specified, all available CPU cores will be used.
* `--clean`: Empties `fixed/`, `aa/` and `reports/` in the output directory before running. Without it, only files with the same names are overwritten and other files remain. Do not use it if you keep your own files in these directories.
* `--scope {common,source,all}`: Selects what to validate. `common` is the COMMON entry only (same as `--common-only`), `source` is COMMON and the source feature of each entry, and `all` (default) is everything. `common` and `source` do not read FASTA files. See "Narrowing the scope" below.
* `--common-only`: Same as `--scope common` (kept for backward compatibility). Validates only the COMMON entry of the annotation files (SUBMITTER, REFERENCE, DBLINK, ST_COMMENT, KEYWORD, DATATYPE, DIVISION, etc.). Entries and FASTA files are not read, so it finishes quickly even for large files and runs without FASTA files. Only reports are written; no auto-fix is applied (`-f` is ignored). Checks that need the entries, such as a DBLINK or organism missing from the whole file, are not run.
* `--summary-table`: Also writes tables for looking at many files at once to `reports/`. `validation_report_table.txt` gives, for each rule id, the number of files and messages, and lists the files that got the same pattern of messages together (a rule reported in every entry is shown as `all entries`). `validation_report_table.tsv` is a table of message counts by file and rule id, for spreadsheets.
* `--ncbi-api-key`: Specifies an API key to ease request limits to the NCBI API.
* `--help`: Displays all available options and details.

#### Execution Example

When using the NCBI API (`-n`), outputting results to an `output_directory` (`-o`), and using 4 parallel processes (`-j 4`):

**For Docker (Wrapper script):**

```bash
./ddbj-validator-seq.sh -n -o output_directory -j 4 target_directory

```

**For pip (Direct command):**

```bash
ddbj-validator -n -o output_directory -j 4 target_directory

```

### Validating only COMMON (`--common-only`)

Validates only the COMMON entry of the annotation files (`.ann`). It finishes in seconds even when the entries are large. Use it to check the submitter, reference and DBLINK information before the sequences and entry annotations are ready.

```bash
# Docker (wrapper script)
./ddbj-validator-seq.sh --common-only target_directory

# pip
ddbj-validator --common-only target_directory

# Specify an .ann file directly (no FASTA needed)
ddbj-validator --common-only submission.ann
```

- **What is checked**: the SUBMITTER, REFERENCE, DBLINK, ST_COMMENT, KEYWORD, DATATYPE, DIVISION, DATE, TOPOLOGY and other fields written in COMMON.
  - Format and controlled vocabularies.
  - The KEYWORD, ST_COMMENT and DBLINK values required for the DATATYPE.
  - In the default mode, which uses the internal DB, whether the BioProject, BioSample and DRR accessions in DBLINK are registered and what their status is. With `-n`, only whether NCBI/EBI accessions are public.
  - In the default mode, also whether the contact matches the BioSample submitters.
- **What is not read**
  - The `.ann` file is read only up to the first line of a non-COMMON entry.
  - FASTA files are not read. A directory or file with only `.ann` files can be validated.
- **What is not done**
  - Entries and sequences are not checked. This includes the source organism, features and their locations, translation and Taxonomy lookups.
  - Checks that need the entries are not run. An example is the warning for a DBLINK or organism missing from the whole file.
    - So if a submission writes DBLINK in the entries, nothing is reported when it is missing from COMMON.
  - Features of a COMMON template (a source or other feature written in COMMON and copied into the entries) are not validated.
- **Output**
  - Only the reports in `reports/` are written. The header contains `Scope: COMMON only (entries and sequences were not validated)`, and `--json` adds `"scope": "common_only"`.
  - The submission type (WGS, TSA, EST, etc.) is also reported. It is not inferred: it comes from DATATYPE and DIVISION declared in COMMON (TPA and WGS written separately become `TPA-WGS`). The header contains `Submission Type: WGS`, and `--json` adds `"submission_type"` (the value when all files agree, otherwise `null`) and per-file `"submission_types"` (`datatypes`, `divisions`, `keywords`, `candidates`). When nothing is declared, or the KEYWORDs disagree, the types implied by the KEYWORDs are listed in `candidates`.
  - No auto-fix is applied and `fixed/` and `aa/` are not created. `-f` is ignored.
- It can be combined with `-n`, `-l`, `-o`, `--json` and the other options.

For the final check including the entries, run the validator without `--common-only`.

### Validating only COMMON and source (`--scope source`)

Validates COMMON and the source feature of each entry (plus metadata such as DBLINK written in entries). Other features such as CDS, and FASTA files, are not read, so it finishes quickly even for large submissions. Use it to check sample information (organism, place and date of collection, etc.) first.

```bash
ddbj-validator --scope source target_directory
ddbj-validator --scope source -f submission.ann   # no FASTA needed
```

- **Checked**: everything `--common-only` checks, plus the source qualifiers (organism, mol_type, collection_date, geo_loc_name, lat_lon, strain, etc.), the Taxonomy lookup, the comparison with BioSample, and the source qualifiers and mol_type required by each DATATYPE. A missing organism or DBLINK in the whole file is also reported.
- **Not done**: features other than source (CDS, gene, etc.) and their locations, translation, sequence checks, and matching the entries of the .ann and FASTA files.
  - The source of a COMMON template (`source 1..E` in COMMON, expanded to every FASTA entry) is not validated, because the entries it expands to exist only in the FASTA file.
- **Output**
  - The header contains `Scope: COMMON and source features (other features and sequences were not validated)`, and `--json` adds `"scope": "common_source"`. The submission type is reported as with `--common-only`.
  - Auto-fix (`-f` or interactive) is applied and the fixed `.ann` is written to `fixed/`. All lines are written, including the CDS and other lines that were skipped. FASTA files are not read, so no FASTA in `fixed/` and no `aa/` are written.
  - `-b` is ignored.

For the final check, run the validator without `--scope`.

### Getting the submission type (`--scope common` / `--scope source`)

With `--scope common` (`--common-only`) and `--scope source`, the submission type (WGS, TSA, EST, etc.) is returned together with the validation results. It is determined by COMMON alone, so it is available quickly even for large submissions. It is not returned in a normal run (`--scope all`).

- **How it is determined**: it is not inferred; it comes from what COMMON declares.
  - DATATYPE (WGS, TSA, TLS, TPA, MGA, TPA-WGS, etc.) comes first. TPA and WGS written separately become `TPA-WGS`.
  - Without DATATYPE, a DIVISION that denotes a type (CON, ENV, EST, GSS, HTC, HTG, STS, SYN, TSA) is used.
  - Otherwise it is `null` (`not declared` in the text report).
  - When nothing is declared, or the KEYWORDs disagree, the types implied by the KEYWORDs are listed in `candidates` (e.g. KEYWORD `WGS` without DATATYPE → `["WGS"]`).
- **Text**: the header and the console show `Submission Type: WGS`; with several files, one line per file with `[file name]`.
- **JSON (`--json`)**:

```json
{
  "scope": "common_only",
  "submission_type": "WGS",
  "submission_types": [
    {"file": "a.ann", "submission_type": "WGS", "datatypes": ["WGS"], "divisions": [],
     "keywords": ["WGS", "STANDARD_DRAFT"], "candidates": []}
  ],
  "validity": true, "stats": {"...": 0}, "messages": []
}
```

  - `submission_type` is the value when all files agree, otherwise `null`; see `submission_types` for each file.
  - `scope` is `"common_source"` with `--scope source`.
- **Web API**: sending an `.ann` as the `ddbj_annotation` role returns the same fields in `result`. The `scope` form field selects `common` (default) or `source`.

### Setting up the NCBI API (Recommended)

When using the NCBI API (E-utilities) via the `-n` option, following NCBI's usage guidelines,
create a `.env` file in your working directory and set one of the following (the tool loads it automatically).

NCBI recommends: **an API key is preferred; otherwise, at least an email address.**

```ini
# Recommended: API key (obtained from your NCBI account; relaxes the rate limit 3 -> 10 req/s and ties usage to your account)
NCBI_API_KEY=your_ncbi_api_key_string_here

# If you do not have an API key, setting a contact email is recommended
# (lets NCBI contact you before blocking on excessive use, avoiding sudden blocks).
NCBI_API_EMAIL=your_email_address
```

- It works even with **neither the API key nor the email set**, but the rate limit is 3 req/s (per IP)
  and you may be temporarily blocked when exceeding it. For frequent use, obtaining an `NCBI_API_KEY` is recommended.
- Get an API key [here](https://www.ncbi.nlm.nih.gov/books/NBK25497/#chapter2.Usage_Guidelines_and_Requiremen#chapter2.API_Keys).

## Memory Usage

`ddbj` validates each pair of submission files (`.ann` and FASTA) in one process. With `-j`, that many pairs are validated at the same time, so the memory you need is the **total for the pairs validated at the same time**. To avoid being killed for running out of memory (OOM), choose `-j` with the estimates below.

[Estimated memory per pair]

```
FASTA size + length of the longest sequence x 2 + .ann size x 10 + about 0.1 GB
```

* All sequences are held in memory, so the FASTA size is always needed.
* While reading the sequences, memory for two copies of the longest sequence is used for a moment (this matters for chromosome-level assemblies).
* If the `.ann` has many features (hundreds of thousands to millions of lines), it takes about 10 times the `.ann` size.

[Measured] (`-j 1`; the peak for validating one pair)

| Data | FASTA | Longest sequence | .ann | Memory |
|---|---|---|---|---|
| 300 sequences (6.3 Mb each) | 1.9 GB | 6.3 Mb | 0.7 MB | 2.1 GB |
| 4 chromosomes (about 400 Mb each) | 1.6 GB | 400 Mb | 0.4 MB | 2.5 GB |
| 1 million assembly_gap features | 0.4 GB | 0.4 Mb | 111 MB | 1.7 GB |

[Choosing `-j`]

* Keep the total for the pairs validated at the same time within the machine's memory. For example, with four pairs the size of "4 chromosomes" above, `-j 4` uses about 10 GB.
* When validating several multi-gigabyte FASTA files (eukaryotic genomes such as human), raising `-j` to the number of large pairs can run out of memory. Lower `-j` if memory is short.
* Without `-j`, the number is set from the number of CPUs (at most 8).

## How It Works and Output Results

When the tool is executed, it automatically searches for and validates `*.ann` and `*.fasta` file pairs in the specified directory. Once validation is complete, the following directory structure is generated in the output directory (or in the same directory as the target files if no output directory is specified).

* `reports/`: Stores text reports of the validation results.
    * `validation_report_summary.txt`: A summary of errors (ERROR/FATAL) and warnings (WARNING). You can check the number of occurrences per rule.
    * `validation_report_details.txt`: A full list of messages and line numbers where errors or warnings occurred.
    * `autofix_confirmation_summary.txt`: A list of proposed automatic fixes (Autofix).
* `fixed/`: Stores files reflecting the approved Autofixes (or those automatically applied via the `-f` option).
* `aa/`: Stores amino acid sequences (FASTA format) translated from CDS features.

When you run the tool again, files with the same names are overwritten, but other files from the previous run remain (for example, after renaming the submission files). If `fixed/` or `aa/` contains files that were not written by this run, a warning is shown at the end. To empty the previous outputs before running, add `--clean`.

## Acknowledgments

This project is built using the following open-source software. We deeply thank all developers and contributors to each of these projects.

* annotated-types
* anyio
* biopython
* certifi
* cffi
* charset-normalizer
* cryptography
* defusedxml
* distro
* geopandas
* google-auth
* google-genai
* h11
* httpcore
* httpx
* idna
* intervaltree
* numpy
* packaging
* pandas
* psycopg2-binary
* pyarrow
* pyasn1
* pyasn1_modules
* pycparser
* pydantic
* pydantic_core
* pyogrio
* pyproj
* python-dateutil
* python-dotenv
* requests
* shapely
* six
* sniffio
* sortedcontainers
* tenacity
* toml
* typing-inspection
* typing_extensions
* urllib3
* websockets