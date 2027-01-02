"""アップロードの保存と validator 呼び出し。web server から呼ばれ、validator を子プロセスで実行する。

validator は別コンテナでも良い（config.VALIDATOR_CMD を `podman exec ...` にする）。
各 validator CLI は `-o <run_dir>`（出力先）と `-j`（result.json）に対応済み。
"""
import json
import logging
import subprocess
from pathlib import Path

from apps.webapi import config
from common import run_event
from common.record_keys import carries

logger = logging.getLogger(__name__)

# 受け付けるアップロードのロール（フィールド名）。ruby validator のカテゴリに対応。
# CLI のサブコマンド表（main.py KNOWN_COMMANDS）とは別物（ここは HTTP ロール名 → CLI 引数の変換）。
# app を増やすときは main.py 側と apps/webapi/definitions.py の DBS も揃える。
UPLOAD_ROLES = (
    "biosample", "bioproject",
    "dra_submission", "dra_experiment", "dra_run", "dra_analysis",
    "gea_idf", "gea_sdrf",
    "metabobank_idf", "metabobank_sdrf",
    "ddbj_record",
    "ddbj_annotation",
)

# ロール既定の拡張子（アップロードがファイル名を持たないとき用）。ddbj_record / ddbj_annotation 以外は XML。
_ROLE_SUFFIX = {"ddbj_record": ".json", "ddbj_annotation": ".ann"}

# ddbj の CLI が受け付ける .ann の拡張子（apps/ddbj/preprocessor.ANN_EXTENSIONS と同じ）
_ANN_EXTENSIONS = (".ann", ".annt.tsv", ".ann.txt")


# validator が出力先（run_dir）直下に作るディレクトリ。同じ名前のアップロードがあると作れずに落ちる。
# （ddbj の biosample/ は入れない: `biosample` は D-way が XML に付けてくる名前で、plan がそれと見分ける）
_CLI_OUTPUT_DIRS = ("reports", "fixed", "aa", "record")


def save_upload(rdir, role, filename, data):
    """アップロードを run_dir 直下に元ファイル名で保存してパスを返す（例 biosample=SSUB000000.xml）。

    D-way は biosample の SSUB XML を SSUB id 名（例 SSUB000000.xml）で送る想定。run_dir 直下に置くことで
    autofix 出力（validator が `<out>/fixed/<同名>` に書く）とレイアウトが揃う。ファイル名が空なら role 名で代替。

    ファイル名は呼び出し側から来るので、run 自身の出力（result.json / status.json / validation.log）と
    同名で送られ得る。そのまま保存すると入力が検証結果として読み出される（`result.json` を入力にすると
    GET /validation/{uuid} がその中身を返す）ので、ぶつかる名前はロール名を前置して避ける。
    validator が作るディレクトリの名前（`reports`、`record` など）も同じ。"""
    dest_dir = Path(rdir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = Path(filename or f"{role}{_ROLE_SUFFIX.get(role, '.xml')}").name
    if role == "ddbj_annotation" and not safe.lower().endswith(_ANN_EXTENSIONS):
        # ddbj の CLI は拡張子で .ann を見分けるので、付いていなければ足す
        safe += ".ann"
    if run_event.is_run_output(safe) or safe in _CLI_OUTPUT_DIRS:
        safe = f"{role}_{safe}"
    dest = dest_dir / safe
    dest.write_bytes(data)
    return dest


def plan(saved, params):
    """保存済みファイル（role→Path）から validator サブコマンド＋引数を決める。
    どの validator かはアップロードされたロールの有無で判定する（ruby と同様）。
    決められなければ None を返す（呼び出し側が入力エラーにする）。"""
    if "ddbj_record" in saved:
        return _plan_record(saved["ddbj_record"], params)
    if "ddbj_annotation" in saved:
        # 塩基配列（.ann）は COMMON（scope=source なら COMMON と source）だけを検証し、submission type を返す。
        # エントリ部全体・FASTA の検証は大きなアップロードを伴うので web api では行わない。
        # source は autofix を全部当てて fixed/ に .ann を書く（対話はできないので -f）
        scope = normalise_ddbj_scope(params.get("scope")) or "common"
        args = ["ddbj", "--scope", scope, str(saved["ddbj_annotation"])]
        if scope == "source":
            args.append("-f")
        return args
    if "biosample" in saved:
        f = saved["biosample"]
        # 拡張子 .xml、または D-way 由来の拡張子なしフォールバック名 "biosample" は XML と決め打ち。
        # （D-way は今後 <SSUB>.xml で送る。TSV はファイル名 SSUBxxxx.<Package>.txt を期待する。）
        flag = "-x" if (f.suffix.lower() == ".xml" or f.name == "biosample") else "-t"
        args = ["biosample", flag, str(f)]
        if params.get("submission_id"):
            args += ["-s", params["submission_id"]]
        if params.get("package"):
            args += ["-p", params["package"]]
        if params.get("profile"):   # 次期 BioSample（BS_R0061 で allow_multiple 属性の多値を許す）
            args += ["--profile", params["profile"]]
        return args
    if "bioproject" in saved:
        return ["bioproject", "-x", str(saved["bioproject"])]
    dra_map = {"dra_submission": "--sub", "dra_experiment": "--exp",
               "dra_run": "--run", "dra_analysis": "--ana"}
    if any(r in saved for r in dra_map):
        args = ["dra"]
        for role, flag in dra_map.items():
            if role in saved:
                args += [flag, str(saved[role])]
        if params.get("submission_id"):
            # 省略時は CLI が submission の alias から導く（account の導出にも使う）。
            args += ["-s", params["submission_id"]]
        return args
    if "gea_idf" in saved or "gea_sdrf" in saved:
        args = ["gea"]
        if "gea_idf" in saved:
            args += ["--idf", str(saved["gea_idf"])]
        if "gea_sdrf" in saved:
            args += ["--sdrf", str(saved["gea_sdrf"])]
        return args
    if "metabobank_idf" in saved or "metabobank_sdrf" in saved:
        args = ["metabobank"]
        if "metabobank_idf" in saved:
            args += ["--idf", str(saved["metabobank_idf"])]
        if "metabobank_sdrf" in saved:
            args += ["--sdrf", str(saved["metabobank_sdrf"])]
        return args
    return None


_FAILURE_DETAIL_MAX = 500


def _failure_message(proc):
    """レポートが出なかった run の理由。validator の最後の出力を添える。

    呼び出し側は status の message しか見られない（validation.log を取得する口が無い）ので、
    「なぜ落ちたか」をここに持ってくる。長さは status.json が肥大しないよう頭打ちにする。
    """
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
    detail = tail[-1].strip() if tail else "no output"
    if len(detail) > _FAILURE_DETAIL_MAX:
        detail = detail[:_FAILURE_DETAIL_MAX] + "..."
    return f"validator finished without a report (exit={proc.returncode}): {detail}"


# DDBJ Record を「どの validator に渡すか」。値は、指定が無いときに top-level から
# 推測するためのキーでもある（サブコマンド名 -> そのサブコマンドが読む top-level キー）。
# DRA は submission も読むが、submission は他の DB の record にもあるので推測には使わない。
# trad（塩基配列）だけはサブコマンドの名前が違う（_RECORD_COMMAND）。
RECORD_DB_KEYS = {
    "bioproject": ("projects",),
    "biosample":  ("samples",),
    "dra":        ("experiments", "runs", "analyses"),
    "trad":       ("sequences",),
}

# record_db がサブコマンド名でないもの。塩基配列は Record の側では trad、CLI は ddbj
_RECORD_COMMAND = {"trad": "ddbj"}


# D-way の submission id 接頭辞。同じ record を DB ごとに 2 回投げるようになったので、
# 片方の id をもう片方の実行に付けたままにする間違いが現実的になった。
# DRA の submission id は account 名に連番を付けたもの（例 amr_ddbj-0104）で、決まった
# 接頭辞が無い。
_SUBMISSION_ID_PREFIX = {"bioproject": "PSUB", "biosample": "SSUB"}


def submission_id_mismatch(db, submission_id):
    """`record_db` と `submission_id` の接頭辞が食い違っていればその説明、無ければ None。

    自分自身を除外するために使う id なので（BP_R0004 / BS_R0091）、他の DB の id を
    渡すと**除外が効かず、再検証した submission が自分自身と衝突していると報告される**。
    CLI は id をそのまま受け取るだけで、この食い違いはどこにも現れない。DRA では account の
    導出にも使うので、PSUB / SSUB を渡すと account 依存のルールが別の account で動く。

    接頭辞が既知のものでなければ何も言わない。将来 id の体系が変わったときに、
    正しい入力を拒む側へ倒れないようにする。
    """
    if not db or not submission_id:
        return None
    if db == "trad":
        # ddbj の CLI に submission id を受ける口は無い（-s は FASTA）。黙って捨てると、
        # 指定した id で検証されたと読まれる
        return "submission_id は record_db が trad の ddbj_record には指定できません。"
    mine   = _SUBMISSION_ID_PREFIX.get(db)
    theirs = {p: d for d, p in _SUBMISSION_ID_PREFIX.items() if d != db}
    for prefix, other_db in theirs.items():
        if submission_id.upper().startswith(prefix) and not (mine and submission_id.upper().startswith(mine)):
            expected = f"{mine} から始まる id" if mine else f"{db} の submission id"
            return (f"submission_id {submission_id!r} は {other_db} のものに見えますが "
                    f"record_db は {db} です。{expected}を指定してください。")
    return None


# ddbj_annotation で選べる検証範囲（ddbj の --scope。all は FASTA が要るので受けない）
DDBJ_SCOPES = ("common", "source")


def normalise_ddbj_scope(value):
    """`scope` フォームの値を正規化する。空/未指定は None、未知の値は ValueError。"""
    v = (value or "").strip().lower()
    if not v:
        return None
    if v not in DDBJ_SCOPES:
        raise ValueError(f"scope に指定できるのは {' / '.join(DDBJ_SCOPES)} です: {value!r}")
    return v


def normalise_record_db(value):
    """`record_db` フォームの値を正規化する。空/未指定は None、未知の値は ValueError。

    app.py が受付時に呼ぶ。ここで弾かないと、呼び出し側の入力ミスが background task の
    例外になり、`202 accepted` を返したあとの `404` として届く（本文にしか理由が無く、
    素朴な client には「知らない uuid」と区別が付かない）。
    """
    db = (value or "").strip().lower()
    if not db:
        return None
    if db not in RECORD_DB_KEYS:
        raise ValueError(
            f"record_db に指定できるのは {' / '.join(sorted(RECORD_DB_KEYS))} です: {value!r}")
    return db


def _plan_record(path, params):
    """DDBJ Record（v3 JSON）の振り分け。

    Record は 1 ファイルに projects / samples / experiments … が同居し得るので、他ロールと
    違って「そのファイルがある＝この validator」とは決まらない。`record_db` で指定して
    もらうのが本筋で、無ければ top-level から推測する。

    **同居する record 自体は不正ではない。** 登録は DB ごとに行い、BioProject として登録
    するときに読まれるのは projects、BioSample として登録するときは samples、DRA として
    登録するときは submission / experiments / runs / analyses だけなので、自分の担当だけを
    検証するのは正しい振る舞いになる。不正なのは「どれとして検証するのか分からないまま
    1 つを選ぶ」ことだけで、それは `record_db` があれば起きない。
    """
    db = normalise_record_db(params.get("record_db")) or _sniff_record_db(path)
    # app.py は `record_db` が指定されたときだけ受付時に確かめられる。推測したときはここで。
    mismatch = submission_id_mismatch(db, params.get("submission_id"))
    if mismatch:
        raise ValueError(mismatch)
    args = [_RECORD_COMMAND.get(db, db), "-r", str(path)]
    if params.get("submission_id"):
        # BP_R0004 の自己除外・BS_R0091 の自己重複除外に使う。record は submission id を
        # 持たず、web api の一時ファイル名も PSUB / SSUB を含まない（CLI はファイル名から拾う）。
        # DRA は submission の alias から導くが、渡されればそちらを使う。
        args += ["-s", params["submission_id"]]
    if db == "biosample" and params.get("profile"):
        # XML と同じく次期 BioSample の検証にする。profile は BioSample の CLI にしか無い。
        args += ["--profile", params["profile"]]
    return args


def _sniff_record_db(path):
    """`record_db` 指定が無いときだけ、record の top-level から DB を決める。

    top-level を知るためだけに全文をパースしている。10 万 sample の record では数百 MB の
    一時オブジェクトが web プロセスに載るので、呼び出し側は `record_db` を渡すほうがよい。
    塩基配列（trad）の record は配列ごと載るので、なおさら。

    渡すかどうかで**壊れた入力の見え方が変わる**ことに注意。JSON として読めないものを
    `ddbj_record` として送ると、`record_db` があれば CLI まで届いて BP_R0001 / BS_R0097 /
    DRA_R0001 のレポートになり、無ければここで落ちてレポートの無い `error` になる。推測できない
    ものは振り分けようが無いので避けられない差で、`record_db` を渡す側が良い。
    """
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"DDBJ Record を読めません: {e}") from e
    if not isinstance(record, dict):
        raise ValueError("DDBJ Record が JSON オブジェクトではありません")

    present = sorted(db for db, keys in RECORD_DB_KEYS.items()
                     if any(carries(record, key) for key in keys))

    if len(present) > 1:
        raise ValueError(
            f"{' と '.join(present)} の分が同居する DDBJ Record は、どれとして検証するのかを"
            "推測できません。record_db フォームフィールドに "
            f"{' / '.join(sorted(RECORD_DB_KEYS))} のいずれかを指定してください。")
    if not present:
        keys = [key for db_keys in RECORD_DB_KEYS.values() for key in db_keys]
        raise ValueError(f"DDBJ Record に {' / '.join(keys)} のどれもありません")
    return present[0]


def run_validation(rdir, saved, params):
    """validator を子プロセス実行し、result.json を run_dir 直下へ集約する。

    status.json（running→finished/error）を更新し、実行ログは run_dir/validation.log へ集約する。
    """
    rdir = Path(rdir)
    start = params.get("start_time") or run_event.timestamp()
    with run_event.run_logger(rdir):
        try:
            base_args = plan(saved, params)
            if base_args is None:
                raise ValueError("有効な入力がありません（対応ロールのファイルが無い）")

            args = list(base_args)
            if args[0] == "ddbj":
                # ddbj の CLI は既定が内部 DB モードで、-d は --dir、-j は --jobs（JSON は --json）
                args += ["--json", "-o", str(rdir)]
            else:
                args += [config.MODE_FLAG_DB, "-j", "-o", str(rdir)]   # web api は内部 DB モード固定（-d）
            if params.get("account"):
                args += ["--account", params["account"]]

            cmd = config.VALIDATOR_CMD + args
            logger.info("run validation: %s", " ".join(cmd))
            run_event.write_status(rdir, uuid=rdir.name, status=run_event.RUNNING,
                                   start_time=start)
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=config.RUN_TIMEOUT)
            if proc.stdout:
                logger.info("validator stdout:\n%s", proc.stdout)
            if proc.stderr:
                logger.info("validator stderr:\n%s", proc.stderr)

            # result.json を run_dir 直下へ（ruby の契約に合わせる）。
            # 公開は原子的に行う（コピー途中を GET /validation/{uuid} に読ませない）。
            report = rdir / "reports" / "validation_report.json"
            if report.exists():
                run_event.publish_result(rdir, report)

            result = run_event.read_result(rdir)
            message = None
            # **レポートが無ければ検証は成立していない。** 終了コードでは分けられない:
            # CLI の 1 は「error 級の検証結果あり」（プロセスとしては正常）だが、
            # 未捕捉例外も 1 で落ちるため両者を区別できず、クラッシュが finished に化けていた。
            # レポートの有無で判定し、理由は message に載せる（validation.log を取る口が無く、
            # 呼び出し側からは status の message しか見えないため）。
            if result is None:
                final = run_event.ERROR
                message = _failure_message(proc)
                logger.error("validation produced no report: %s", message)
            elif result.get("status") == "error":
                final = run_event.ERROR
            else:
                final = run_event.FINISHED
        except Exception as e:   # noqa: BLE001 - 失敗は status に残して握る
            logger.exception("validation failed")
            final = run_event.ERROR
            run_event.write_status(rdir, uuid=rdir.name, status=final,
                                   start_time=start, end_time=run_event.timestamp(),
                                   message=str(e))
            return final
        fields = {"uuid": rdir.name, "status": final, "start_time": start,
                  "end_time": run_event.timestamp()}
        if message:
            fields["message"] = message
        run_event.write_status(rdir, **fields)
        return final
