"""GEA validator の CLI（サブコマンド gea）。

入力: `--idf X.idf.txt --sdrf Y.sdrf.txt`、またはディレクトリ（*.idf.txt / *.sdrf.txt を自動検出）。
モード: -l ローカル / -n NCBI / -d 内部DB。-j/--json で JSON 出力。-o 出力先（reports/ ＋ fixed/）。
autofix は fixed/ に IDF/SDRF を書き出す（-f で全適用）。BioSample 整合（GEA_BS0003）は BS 値へ寄せる。
"""
import argparse
import datetime
import re
import sys

from common import cli_modes, record_api
from pathlib import Path

from apps.gea.context import ValidationContext
from apps.gea import reader
from apps.gea.validator import Validator
from apps.gea.reporter import (
    build_summary, build_details, write_text_reports, write_json_report,
)

_JST = datetime.timezone(datetime.timedelta(hours=9))


def _build_parser():
    p = argparse.ArgumentParser(prog="ddbj-validator gea", description="GEA Validator")
    p.add_argument("target", nargs="?", default=None, help="入力ディレクトリ（*.idf.txt / *.sdrf.txt を自動検出）")
    p.add_argument("--idf", default=None, help="IDF ファイル")
    p.add_argument("--sdrf", default=None, help="SDRF ファイル")
    p.add_argument("--account", default=None, help="Submitter id")
    p.add_argument("-o", "--out-dir", default=None, help="出力ディレクトリ（既定: 入力の親）")
    p.add_argument("-l", "--local", action="store_true", help="Local mode (skip DB/NCBI)")
    p.add_argument("-n", "--ncbi-api", action="store_true", help="Use NCBI API, skip internal DB")
    p.add_argument("-d", "--internal-db", action="store_true", help="内部 DDBJ DB を使う")
    p.add_argument("-j", "--json", action="store_true", help="出力を JSON にする")
    p.add_argument("-f", "--force-fix", action="store_true", help="autofix を全適用（fixed/ に出力）")
    p.add_argument("-b", "--biosample", action="store_true",
                   help="SDRF->BioSample の autofix を SSUB 更新 TSV として biosample/ に出力（内部 DB 必須）")
    p.add_argument("--biosample-apply", choices=["bs2sdrf", "sdrf2bs"], default="bs2sdrf",
                   help=argparse.SUPPRESS)
    return p


def _tool_version():
    return cli_modes.tool_version("apps.gea")


def _env_internal_db():
    return cli_modes.env_internal_db()


def _resolve_modes(args):
    return cli_modes.resolve_modes(args)


def _resolve_inputs(args):
    idf, sdrf = args.idf, args.sdrf
    if args.target:
        d = Path(args.target)
        if d.is_dir():
            for p in sorted(d.glob("*.idf.txt")):
                idf = idf or str(p)
            for p in sorted(d.glob("*.sdrf.txt")):
                sdrf = sdrf or str(p)
    return idf, sdrf


def _gea_accession(sub, path):
    """ESUB/E-GEAD を IDF Comment[GEA Accession] 優先、無ければファイル名から取得（account 自動導出用）。"""
    if sub is not None and sub.idf:
        for v in sub.idf.get("Comment[GEA Accession]"):
            if v and v.strip():
                return v.strip()
    m = re.search(r"(E-GEAD-\d+|ESUB\d+)", Path(path or "").name, re.IGNORECASE)
    return m.group(1) if m else None


def _account_from_gea_accession(egead):
    """ESUB/E-GEAD から submitter_id（account）を内部 GEA DB(dordb) で解決。失敗時 None。"""
    if not egead:
        return None
    # record API（/api/id/{id}/submitter）を既定にする。取れなければ直接 SQL に戻す
    # （直接 SQL を使わないモードでは戻さない）。
    if record_api.enabled():
        acct = record_api.fetch_account(egead)
        if acct or record_api.only():
            return acct
    elif record_api.only():
        return None
    try:
        from common.db_manager import DatabaseManager
        from apps.gea import db_meta as gea_db
        return gea_db.fetch_submitter_by_accession(DatabaseManager().get_gea_conn(), egead)
    except Exception as e:
        print(f"[WARN] gea account auto-derivation from {egead} failed: {e}", file=sys.stderr)
        return None


def _fetch_db_submission_type(context, sub, gea_accession):
    """IDF に `Comment[Submission Type]` が無いとき、dordb の数値 submission type から補う。

    既存 submission の IDF はこの項目を持たない（移行で付与する）ため、DB の値を判定根拠にする。
    数値 → CV 値の対応は `definitions.json` の `db_submission_type_map`。
    対応が無い数値（現状 3 / 4）は補わない＝`other` 扱いのままにする。
    """
    if sub is None or not gea_accession:
        return
    try:
        if sub.idf and (sub.idf.first("Comment[Submission Type]") or "").strip():
            return                                   # IDF の値があればそちらが優先
        # record API（/status の detail.submission_type_id）を既定にする（2026-12-30）
        num = record_api.gea_submission_type(gea_accession) if record_api.enabled() else record_api._MISSING
        if num is record_api._MISSING:
            if record_api.only():
                return
            from common.db_manager import DatabaseManager
            from apps.gea import db_meta as gea_db
            num = gea_db.fetch_submission_type(DatabaseManager().get_gea_conn(), gea_accession)
        if num is None:
            return
        mapping = (context.definitions or {}).get("db_submission_type_map", {})
        context.db_submission_type = mapping.get(str(num))
    except Exception as e:
        print(f"[WARN] gea submission type fetch from DB failed: {e}", file=sys.stderr)


def _fetch_biosample_attrs(context, sub, account):
    """参照 SAMD の BioSample 属性を内部 DB から取得（GEA_BS0001/0002/0003 用）。core は common/magetab/biosample。

    account が確定していれば allowed（account 所有∪permit）でゲートし、account 外の SAMD は突合/autofix しない。
    allowed は GEA_REF0002 用の account_biosamples とも共有する（同一参照集合・再クエリ回避）。
    """
    from common.magetab import biosample as _bs
    _bs.fetch_attrs_gated(context, sub, account, _bs.ref_columns(context),
                          warn_prefix="gea BioSample fetch failed", share_account_biosamples=True)


def _fetch_account_refs(context, sub, account, refs_done=False):
    """GEA_REF0002 用: account で登録済みの BioProject/BioSample/Run 集合を取得（DRA db_meta 再利用）。

    参照元: IDF Comment[BioProject] / SDRF Comment[BioSample] / SDRF Comment[SRA_RUN]。
    取得ごとに独立に失敗を吸収（1 接続失敗が他を巻き込まない）。
    """
    from common.db_manager import DatabaseManager
    from apps.dra import db_meta
    dm = DatabaseManager()

    def _try(label, fn):
        return cli_modes.warn_none(label, fn, "gea account ref fetch failed")

    def _sdrf_vals(col):
        out = set()
        if sub.sdrf:
            for i in sub.sdrf.col_indices(col):
                for row in sub.sdrf.rows:
                    v = (row[i] if i < len(row) else "").strip()
                    if v:
                        out.add(v)
        return out

    ref_bp = {v.strip() for v in (sub.idf.get("Comment[BioProject]") if sub.idf else []) if v.strip()}
    ref_bs = _sdrf_vals("Comment[BioSample]")
    ref_drr = _sdrf_vals("Comment[SRA_RUN]")
    dra_conn = _try("dra_conn", dm.get_dra_conn)
    if not refs_done:
        # record API で取れなかったときだけ直接 SQL で引く（_fetch_refs_record_api）
        cli_modes.db_checking("BioProject DB", len(ref_bp), "project")
        cli_modes.db_checking("DRA DB", len(ref_drr), "DRA Run")
        context.account_bioprojects = _try("bp", lambda: db_meta.fetch_account_bioprojects(dm.get_bp_conn(), dra_conn, account, ref_bp))
        # account_biosamples は _fetch_biosample_attrs が allowed ゲート用に既に解決済みなら再利用（重複クエリ回避）。
        if getattr(context, "account_biosamples", None) is None:
            context.account_biosamples = _try("bs", lambda: db_meta.fetch_account_biosamples(dm.get_bs_conn(), dra_conn, account, ref_bs))
        context.account_runs = _try("runs", lambda: db_meta.fetch_account_runs(dra_conn, account, ref_drr))
        # GEA_REF0009 用: 参照 accession が「そもそも DB に在るか」。所有集合と別に引く
        # （所有集合だけだと「他アカウントのもの」と「存在しない番号」を区別できないため）。
        context.existing_bioprojects = _try("bp_exist", lambda: db_meta.fetch_existing_bioprojects(dm.get_bp_conn(), ref_bp))
        context.existing_biosamples = _try("bs_exist", lambda: db_meta.fetch_existing_biosamples(dm.get_bs_conn(), ref_bs))
        context.existing_runs = _try("run_exist", lambda: db_meta.fetch_existing_runs(dra_conn, ref_drr))

    # GEA 固有 DB メタ（REF0005 ADF / REF0003・0004 DRA linkage）。GEA DB は .env の GEA_DB_NAME から。
    from apps.gea import db_meta as gea_db

    cli_modes.db_checking("GEA DB", 1, "submission account")
    gea_conn = _try("gea_conn", dm.get_gea_conn)
    # ADF（GEA_REF0005）は record API で取れていれば引き直さない（_fetch_adf_record_api）
    if gea_conn is not None and getattr(context, "array_designs_registered", None) is None:
        context.array_designs_registered = _try("adf", lambda: gea_db.fetch_array_designs(gea_conn, account))
    if dra_conn is not None:
        runs_bs = _try("dra_link", lambda: gea_db.fetch_dra_submission_objects(dra_conn, dm.get_bs_conn(), ref_drr))
        if runs_bs:
            context.dra_submission_runs, context.dra_submission_biosamples = runs_bs
        context.dra_run_triples = _try("dra_triples", lambda: gea_db.fetch_dra_run_triples(dra_conn, ref_drr))
        # GEA_REF0002 用: 参照 DRA submission から引き写した Run / BioSample / BioProject。
        # 登録 web の DRA タブで選んだ submission の中身は所有していなくても引用してよい。
        cit = _try("dra_citable", lambda: gea_db.fetch_citable_dra_objects(
            dra_conn, dm.get_bs_conn(), dm.get_bp_conn(), account, ref_drr))
        if cit:
            (context.dra_citable_runs, context.dra_citable_biosamples,
             context.dra_citable_bioprojects) = cit
        # GEA_LC0004 用: 参照 DRX に登録済みの library メタデータ（SDRF と突合する）
        ref_drx = _sdrf_vals("Comment[SRA_EXPERIMENT]")
        context.dra_experiment_library = _try(
            "dra_exp_lib", lambda: gea_db.fetch_dra_experiment_library(dra_conn, ref_drx))


def _fetch_adf_record_api(context, sub, account):
    """GEA_REF0005 用: 参照している ADF のうち参照してよいもの（所有 ∪ 公開 ∪ 外部）を record API で取る。

    取れたら context.array_designs_registered に入れて True。record API が未設定・失敗なら False
    （直接 SQL に戻す。直接 SQL を使わないモードではスキップ）。account が無ければ所有を判定できないので
    取らない（REF0005 は requires_auth で、そのときはどのみちスキップされる）。
    """
    if not record_api.enabled() or not account or context.skip_auth:
        return False
    from apps.gea.rules.reference_db import _idf_array_designs
    ads = {a for a in _idf_array_designs(sub) if re.match(r"^A-[A-Z]+-\d+$", a)}
    if ads:
        cli_modes.db_checking("record-api", len(ads), "array design")
    allowed = record_api.array_designs_allowed(account, ads)
    if allowed is None:
        return False
    context.array_designs_registered = allowed
    return True


def _fetch_refs_record_api(context, sub, account):
    """参照 BioProject / BioSample / Run の実在（GEA_REF0009）と引用可否（GEA_REF0002）を
    record API の ID 単位の問い合わせで取る。取れたら True（未設定・失敗なら False＝直接 SQL に戻す）。

    account が無い（skip_auth）なら実在だけを取る。citable/check が判定できない他極の ID は
    一覧で補う。直接 SQL を使わないモードでは、record API で引かないもの（BioSample 属性の突合
    GEA_BS*、DRA submission との対応 GEA_REF0003 / 0004、DRX の library 突合 GEA_LC0004）は
    None のまま＝スキップ。ADF（GEA_REF0005）は _fetch_adf_record_api で取る。
    """
    if not record_api.enabled():
        return False
    def _sdrf_vals(col):
        out = set()
        if sub.sdrf:
            for i in sub.sdrf.col_indices(col):
                for row in sub.sdrf.rows:
                    v = (row[i] if i < len(row) else "").strip().upper()
                    if v:
                        out.add(v)
        return out

    ref_bp = {v.strip().upper() for v in (sub.idf.get("Comment[BioProject]") if sub.idf else []) if v.strip()}
    ref_bs = _sdrf_vals("Comment[BioSample]")
    ref_drr = _sdrf_vals("Comment[SRA_RUN]")
    refs = ref_bp | ref_bs | ref_drr
    if refs:
        cli_modes.db_checking("record-api", len(refs), "reference")
    acct = account if not context.skip_auth else None
    chk = record_api.check_refs(acct, refs)
    if chk is None:
        return False
    context.existing_bioprojects = chk.existing & ref_bp
    context.existing_biosamples = chk.existing & ref_bs
    context.existing_runs = chk.existing & ref_drr
    if chk.citable is not None:
        context.account_bioprojects = chk.citable & ref_bp
        context.account_biosamples = chk.citable & ref_bs
        context.account_runs = chk.citable & ref_drr
    return True


def _write_fixed(sub, out_dir, results, context):
    """autofix: fixed/ に IDF/SDRF を書き出す（blank_before 整形＋日付/null 補正＋BioSample 同期）。"""
    from apps.gea.defs import load_definitions
    from common.insdc_missing import normalize_null_value
    fixed = Path(out_dir) / "fixed"
    fixed.mkdir(parents=True, exist_ok=True)
    defs = load_definitions()
    nulls_nr = defs.get("null_values", {}).get("not_recommended", [])
    nulls_ok = set(defs.get("null_values", {}).get("accepted", []))
    # null value の補正は metabobank と同じ common.insdc_missing.normalize_null_value に揃える
    # （表記揺れ揃え＋非推奨 null → missing。mb 側で「提案と fixed/ の食い違い」を直した経緯を gea にも適用）。
    # gea は idf.autofix_null_to_empty を定義していないので to_empty は使わない。
    written = []
    if sub.idf:
        idf = sub.idf
        # Experimental Factor Type ← Name（GEA は Name を Type として使う）
        names = idf.get("Experimental Factor Name")
        if names and idf.get("Experimental Factor Type") != names:
            idf.fields["Experimental Factor Type"] = list(names)
        lines = []
        for name in idf.field_order:
            if name in idf.blank_before:
                lines.append("")
            vals = []
            for v in idf.get(name):
                vv = v
                m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", vv.strip())
                if m:  # 日付 / → -
                    vv = f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
                nf = normalize_null_value(vv, nulls_ok, nulls_nr)
                if nf is not None:
                    vv = nf      # 表記揺れ揃え／非推奨 null → missing
                vals.append(vv)
            lines.append("\t".join([name] + vals))
        p = fixed / Path(idf.raw_path).name
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(str(p))
    if sub.sdrf:
        s = sub.sdrf
        # BioSample 同期（GEA_BS0003）は autofix.apply_bs2sdrf が方向に応じて sub.sdrf.rows に反映済み。
        # ここでは sub.sdrf をそのまま直列化する。
        rows = ["\t".join(s.header)] + ["\t".join(r) for r in s.rows]
        p = fixed / Path(s.raw_path).name
        p.write_text("\n".join(rows) + "\n", encoding="utf-8")
        written.append(str(p))
    return written


def run(args):
    started = datetime.datetime.now(_JST)
    idf_path, sdrf_path = _resolve_inputs(args)
    if not idf_path and not sdrf_path:
        print("[ERROR] 入力がありません（--idf/--sdrf またはディレクトリ）", file=sys.stderr)
        return 2
    for pth in (idf_path, sdrf_path):
        if pth and not Path(pth).exists():
            print(f"[ERROR] Input not found: {pth}", file=sys.stderr)
            return 2

    skip_db, skip_ncbi, skip_auth = _resolve_modes(args)
    sub, pre = reader.parse(idf_path, sdrf_path, account=args.account)
    reason = reader.wrong_db_reason(sub)
    if reason:
        print(f"[ERROR] {reason} Aborting GEA validation. (use the correct subcommand)", file=sys.stderr)
        return 2
    out_dir = args.out_dir or str(Path(idf_path or sdrf_path).parent)

    # account 未指定なら ESUB/E-GEAD（IDF Comment[GEA Accession] 優先、無ければファイル名）から自動導出
    gea_accession = _gea_accession(sub, idf_path or sdrf_path)
    account = args.account or (_account_from_gea_accession(gea_accession) if not skip_db else None)
    # account 未確定なら認証系ルール（GEA_REF0002-0004）をスキップ（誤検出防止。ddbj/dra と同方針）
    if not account:
        skip_auth = True
    context = ValidationContext(account=account, skip_db=skip_db, skip_ncbi=skip_ncbi, skip_auth=skip_auth)

    if not args.json:
        cli_modes.print_found(1, "file set")   # idf+sdrf = 1 set
    if not context.skip_db:
        cli_modes.reset_db_access_log()
        try:
            only = record_api.only()
            if not only:
                _fetch_db_submission_type(context, sub, gea_accession)   # IDF に無ければ DB の submission type
                _fetch_biosample_attrs(context, sub, account)            # BS 突合（requires_rdb）
            # 実在と引用可否は record API を既定にする（BS 突合の account_biosamples を上書きする）
            refs_done = _fetch_refs_record_api(context, sub, account)
            _fetch_adf_record_api(context, sub, account)                # GEA_REF0005（ADF）
            if not only and not context.skip_auth:                      # 認証系 REF は auth 有効時のみ
                _fetch_account_refs(context, sub, account, refs_done=refs_done)
        finally:
            # 取得が終わったら必ず接続を返す。ルールは context に積んだ値しか見ないので
            # ここで閉じてよい。閉じないと 1 プロセスで複数回検証したとき接続が溜まる（ddbj と同方針）。
            from common.db_manager import DatabaseManager
            DatabaseManager().close_all()
    results = pre + Validator(context).run(sub)

    now = datetime.datetime.now(_JST)
    when = started.strftime("%Y-%m-%d %H:%M:%S JST")
    elapsed = str(datetime.timedelta(seconds=int((now - started).total_seconds())))
    version = _tool_version()
    label = f"{Path(idf_path).name if idf_path else ''} {Path(sdrf_path).name if sdrf_path else ''}".strip()
    # ヘッダ用: 参照 SAMD の重複排除数 ＋ submission type（Microarray/Sequencing）
    from common.magetab import biosample as _bs
    sample_count = len(_bs.referenced_samds(sub, _bs.ref_columns(context))) if sub.sdrf else None
    from apps.gea.rules.base import submission_type as _sub_type
    sub_type = _sub_type(sub, context).capitalize()
    summary = build_summary(results, label, version, when, elapsed, sample_count, sub_type)
    if args.json:
        write_json_report(results, out_dir, label, version)
        report_files = ["validation_report.json"]
    else:
        details = build_details(results, label, version, when, elapsed, sample_count, sub_type)
        write_text_reports(summary, details, out_dir)
        report_files = ["validation_report_summary.txt", "validation_report_details.txt"]
        print(cli_modes.stdout_summary(summary))   # === タイトル行は出さず前後に空行

    # BioSample <-> SDRF 双方向 autofix（GEA_BS0003）。mb と同一仕様。内部 DB モードのみ提案が出る。
    from apps.gea import autofix
    if args.biosample and context.skip_db:
        print("[WARN] Local mode or --skip-db is enabled. The --biosample (-b) option will be ignored.",
              file=sys.stderr)
    proposals = autofix.build_proposals(results)
    if proposals:
        autofix.review(proposals, force_fix=args.force_fix,
                       biosample_apply=args.biosample_apply, biosample_mode=args.biosample)
        autofix.write_confirmation(proposals, out_dir)
        autofix.apply_bs2sdrf(sub, proposals)   # bs2sdrf を sub.sdrf に反映（fixed/ へ）
        if args.biosample and not context.skip_db:
            autofix.build_ssub_tsvs(sub, proposals, out_dir, _bs.ref_columns(context))

    has_bs2sdrf = any(p["direction"] == "bs2sdrf" for p in proposals)
    if args.force_fix or has_bs2sdrf:
        for p in _write_fixed(sub, out_dir, results, context):
            print(f"  => fixed file: {p}")

    print(f"[ All reports successfully generated to {Path(out_dir)/'reports'} ]\n"
          + "\n".join(f"  {f}" for f in report_files))
    return 1 if any(r.get("level") == "error" for r in results) else 0


def main():
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    args = _build_parser().parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
