# prod デプロイ後のブラウザチェック（本番 D-way での validator API の動作確認）

**位置付け:** ルールの正しさは E2E ハーネス（`apps/*/tests/run_tests.py`）で確かめている。ここは
**prod（a011:13101）に val deploy した後、念のため本番の登録システム（D-way）から validator API が呼ばれ、
期待どおりの error / warning が画面に出るか**を見る動作確認。Windows のデスクトップのブラウザで手で行う。
（2026-12-31 決定。ブラウザ操作の自動化はしていない。）

## ファイル

| ファイル | 内容 |
|---|---|
| `SSUB052395_browser_test.txt` | D-way に上げる BioSample TSV（Omics パッケージ）。1 行で 1 ルールを狙った 26 サンプル |
| `SSUB052395_browser_test.expected.tsv` | 期待される `level / rule_id / sample_name`（内部 DB モード ＋ テスト account で実測。error 18・warning 9 の 27 件） |
| `make_fixture.py` | TSV の作り方（`python3 make_fixture.py Omics_template.txt SSUB052395_browser_test.txt`） |
| `Omics_template.txt` | D-way からダウンロードした Omics パッケージのテンプレート（ヘッダの元） |

## 手順（Windows のブラウザで）

1. `SSUB052395_browser_test.txt` と `SSUB052395_browser_test.expected.tsv` を手元に用意する
   （GitHub の `main` の `deploy/browser-check/` から。prod に載っている版と同じ main のもの）
2. https://trace.ddbj.nig.ac.jp/D-way/contents/bs/bs_attribute に、validator のテスト account
   （validator dev の `.env` の `ACCOUNT_A`、パスワードは `ACCOUNT_A_PASS`）でログインする
   - 開いた画面が **Session Expired**（「Your session has expired. Please login again here.」）なら、
     **here** を押してログイン画面（`/D-way/login_form`）を出し、そこでログインする
     （前回のログインが切れているとこうなる。Claude in Chrome で進めるときは、ログイン画面まで Claude が出し、
     ID・パスワードの確認と Login はユーザが行う。2027-01-02）
3. https://trace.ddbj.nig.ac.jp/D-way/contents/bs/bs_submission_detail?submission_id=SSUB052395 を開く
4. ATTRIBUTES タブに**前回のファイルが添付済み**（ファイル名の横に **Delete**）なら、先に **Delete** で外す。
   同じ SSUB を使い回すので前回のファイルが残っている。外さずに上げ直しても差し替わらず、検証の画面に進まなかった
   （2027-01-01 に踏んだ）。外すと「ファイルを選択」が出る
5. 「ファイルを選択」で `SSUB052395_browser_test.txt` を選び、**Continue**
6. 画面に出た error / warning を `SSUB052395_browser_test.expected.tsv` と突き合わせる
   - 全部出ていれば OK。**submit はしない**（Continue での検証まで。下の「注意」）
   - 出ないもの・余計なものがあれば、validator prod の版（`make deploy-check`）と画面を控えて報告する

## ルールを足した・変えたとき

そのルールが出る行を `make_fixture.py` に足し、TSV と期待値を作り直して commit する（dev で。main にはリリースで入る）:

```bash
cd ~/ddbj-validator-dev/deploy/browser-check
python3 make_fixture.py Omics_template.txt SSUB052395_browser_test.txt
(set -a; . ../../.env; set +a; ../../.venv/bin/python ../../main.py biosample -t SSUB052395_browser_test.txt \
  -s SSUB052395 -p Omics -d --account "$ACCOUNT_A" -o ~/tmp/bsb-out)
```

`~/tmp/bsb-out/reports/validation_report_details.txt` から `level / rule_id / sample_name` を抜いて
`SSUB052395_browser_test.expected.tsv` を更新する。`-s SSUB052395` は要る（無いとファイル名から SSUB を読んで失敗する）。

## 注意

- **submit しない。** 一度 submit すると `BS_R0028`（account 内での sample name の重複）が出るようになり、期待値が変わる。
- **account 名・パスワードはここに書かない**（公開リポジトリ）。`.env` の `ACCOUNT_A` / `ACCOUNT_A_PASS` を見る。
- **期待値の 27 件はすべて D-way の画面に出る**（2027-01-01、1.1.11 を prod に載せた後に確認。2027-01-02、1.1.12・1.1.13 でも同じ。画面の件数は「18 errors / 9 warnings」）。
  bt19 の値は画面で `cafÃ©` と文字化けして見えるが、D-way の表示の問題で、判定は期待どおり BS_R0058。
- **sample_name の重複（BS_R0143）は入れていない。** D-way がファイル内の重複を先に見て
  `Duplicated sample_name : …` と断り、validator を呼ばないため（BS_R0143 は D-way の画面では確かめられない）。
- `BS_R0006`（BioProject が account に無い）は `PRJDB` という壊れた値で出している（`PRJDB1` は出なかった）。
- 狙ったが出なかったので行から外したもの: `BS_R0135`（isolate の `environmental`。Omics では対象外らしい）。
