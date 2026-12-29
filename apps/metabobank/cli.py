"""MetaboBank validator の CLI（サブコマンド metabobank / mb）。

入力: `--idf X.idf.txt --sdrf Y.sdrf.txt`、またはディレクトリ（*.idf.txt / *.sdrf.txt を自動検出）。
モード: -l ローカル / -n NCBI / -d 内部DB。-j/--json で JSON 出力。-o 出力先（reports/ ＋ fixed/）。
autofix は fixed/ に IDF/SDRF を書き出す（-f で全適用）。
"""
import argparse
import datetime
import re
import sys

from common import cli_modes, record_api
from pathlib import Path

from apps.metabobank.context import ValidationContext
from apps.metabobank import reader
from apps.metabobank.validator import Validator
from apps.metabobank.reporter import (
    build_summary, build_details, write_text_reports, write_json_report,
)

_JST = datetime.timezone(datetime.timedelta(hours=9))


def _build_parser():
    p = argparse.ArgumentParser(prog="ddbj-validator metabobank", description="MetaboBank Validator")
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
    # -f 時の既定方向（内部/テスト用・非表示）: bs2sdrf=BioSample->SDRF / sdrf2bs=SDRF->BioSample
    p.add_argument("--biosample-apply", choices=["bs2sdrf", "sdrf2bs"], default="bs2sdrf",
                   help=argparse.SUPPRESS)
    return p


def _tool_version():
    return cli_modes.tool_version("apps.metabobank")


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


def _fetch_biosample_attrs(context, sub, account):
    """参照 SAMD の BioSample 属性を内部 DB から取得（MB_SR0021/0022/0023 用）。core は common/magetab/biosample。

    account が確定していれば allowed（account 所有∪permit）でゲートし、account 外の SAMD は突合しない
    （account 無しは全参照が対象）。allowed は MB_SR0041 用の account_biosamples とも共有する
    （同一の参照 SAMD 集合なので再クエリを避ける）。
    """
    from common.magetab import biosample as _bs
    cols = _bs.ref_columns(context, default=("Comment[BioSample]", "Characteristics[biosample_accession]"))
    _bs.fetch_attrs_gated(context, sub, account, cols, warn_prefix="metabobank BioSample fetch failed",
                          share_account_biosamples=True)


def _fetch_existing_refs(context, sub):
    """MB_IR0042 / MB_SR0051 用: 参照 accession が **そもそも内部 DB に在るか**。

    `citable`（引用できるか）とは別物。citable が偽になる理由は「他アカウント」「umbrella」
    「未採番」「存在しない」の 4 つあり、最後の 1 つだけを切り出すのに実在集合が要る。
    **account を見ないので `skip_auth` でも取得する。** 取れなければ None のままにして
    該当ルールをスキップさせる（誤検知を出さない）。
    """
    from common.db_manager import DatabaseManager
    from apps.dra import db_meta
    from common.magetab import biosample as _bs

    ref_bp = {v.strip() for v in (sub.idf.get("Comment[BioProject]") if sub.idf else []) if v.strip()}
    cols = _bs.ref_columns(context, default=("Comment[BioSample]", "Characteristics[biosample_accession]"))
    ref_bs = {s.strip() for s in _bs.referenced_samds(sub, cols) if s.strip()} if sub.sdrf else set()
    if not ref_bp and not ref_bs:
        return
    dm = DatabaseManager()
    if ref_bp:
        context.existing_bioprojects = cli_modes.warn_none(
            "bp_exist", lambda: db_meta.fetch_existing_bioprojects(dm.get_bp_conn(), ref_bp),
            "metabobank BioProject existence fetch failed")
    if ref_bs:
        context.existing_biosamples = cli_modes.warn_none(
            "bs_exist", lambda: db_meta.fetch_existing_biosamples(dm.get_bs_conn(), ref_bs),
            "metabobank BioSample existence fetch failed")


def _fetch_refs_record_api_only(context, sub, account):
    """`DDBJ_RECORD_API_ONLY`（直接 SQL を使わないモード）用: 実在と引用可否を record API の
    ID 単位の問い合わせで取る（MB_IR0042 / MB_SR0051 と MB_IR0040 / 0041）。

    BioSample 属性の突合（MB_SR0021-0023）は record API で引かないので None のまま＝スキップ。
    account が無い（skip_auth）なら実在だけを取る。取れなければ None のまま＝スキップ。
    """
    from common.magetab import biosample as _bs
    ref_bp = {v.strip().upper() for v in (sub.idf.get("Comment[BioProject]") if sub.idf else []) if v.strip()}
    cols = _bs.ref_columns(context, default=("Comment[BioSample]", "Characteristics[biosample_accession]"))
    ref_bs = {s.strip().upper() for s in _bs.referenced_samds(sub, cols) if s.strip()} if sub.sdrf else set()
    if not ref_bp and not ref_bs:
        return
    cli_modes.db_checking("record-api", len(ref_bp | ref_bs), "reference")
    acct = account if not context.skip_auth else None
    existing, citable = record_api.resolve_refs(acct, ref_bp | ref_bs)
    if existing is not None:
        context.existing_bioprojects = existing & ref_bp
        context.existing_biosamples = existing & ref_bs
    if citable is not None:
        context.account_bioprojects = citable & ref_bp
        context.account_biosamples = citable & ref_bs


def _fetch_db_refs(context, sub, account):
    """DB 依存ルール用の参照情報を context へ。直接 SQL を使わないモード（B-2）なら record API だけ。"""
    if record_api.only():
        _fetch_refs_record_api_only(context, sub, account)
        return
    _fetch_biosample_attrs(context, sub, account)
    # 実在判定（MB_IR0042 / MB_SR0051）は account を見ないので skip_auth でも取る。
    _fetch_existing_refs(context, sub)
    if not context.skip_auth:
        # 引用可否（MB_IR0040/0041）は record-api があればそちらを使う。
        # umbrella 除外と permitted を API 側が解決してくれるため。
        if record_api.enabled():
            _fetch_citable_from_api(context, account)
        else:
            _fetch_account_bioprojects(context, sub, account)


def _fetch_citable_from_api(context, account):
    """MB_IR0040/0041 用: record-api から「その account が引用できる ID」を取得する。

    `DDBJ_RECORD_API_URL` が設定されているときだけ呼ばれる。直 SQL との違いは
    **permitted を含む / umbrella の BioProject を除く / 未採番を含まない**の 3 点で、
    これが「所有しているか」ではなく「引用できるか」の判定になる。

    取れなければ None のままにして該当ルールをスキップさせる（誤検知を出さない）。
    BioSample 属性の突合（MB_SR0021-0023）は内部 DB のままなので、ここでは上書きしない。
    """
    cli_modes.db_checking("record-api", 2, "citable list")
    bp = record_api.fetch_citable(account, "bioproject")
    bs = record_api.fetch_citable(account, "biosample")
    if bp is not None:
        context.account_bioprojects = bp
    if bs is not None:
        context.account_biosamples = bs


def _fetch_account_bioprojects(context, sub, account):
    """MB_IR0040 用: IDF Comment[BioProject] のうち account 所有 ∪ DRA permit の集合を取得。

    record-api が使えないときのフォールバック。**API と違い umbrella を除けず、
    permitted も DRA permit の分しか見られない**（`docs/record-api-migration.md`）。
    BioSample 側（MB_SR0041 の account_biosamples）は _fetch_biosample_attrs が解決済み。
    取得に失敗しても None のままにして該当ルールをスキップさせる（他の検証は続行）。
    """
    if not account or not sub.idf:
        return
    from common.db_manager import DatabaseManager
    from apps.dra import db_meta

    ref_bp = {v.strip() for v in sub.idf.get("Comment[BioProject]") if v.strip()}
    if not ref_bp:
        return
    cli_modes.db_checking("BioProject DB", len(ref_bp), "project")

    def _fetch():
        dm = DatabaseManager()
        try:
            dra_conn = dm.get_dra_conn()
        except Exception:
            dra_conn = None
        return db_meta.fetch_account_bioprojects(dm.get_bp_conn(), dra_conn, account, ref_bp)

    context.account_bioprojects = cli_modes.warn_none(
        "bp", _fetch, "metabobank account BioProject fetch failed")


def _write_fixed(sub, out_dir):
    """autofix: fixed/ に IDF/SDRF を書き出す（blank_before 整形＋簡易値補正）。"""
    from apps.metabobank.defs import load_definitions
    fixed = Path(out_dir) / "fixed"
    fixed.mkdir(parents=True, exist_ok=True)
    from apps.metabobank.rules.base import normalize_null
    defs = load_definitions()
    nulls_nr = defs.get("null_values", {}).get("not_recommended", [])
    nulls_ok = set(defs.get("null_values", {}).get("accepted", []))
    # null value の補正は MB_IR0023 と同じ base.normalize_null に一本化する
    # （提案として報告した内容と fixed/ の中身が食い違わないようにするため）。
    # null_to_empty に挙げた項目は null と判定できた時点で値を消す
    # （任意項目に null value を書くこと自体が不正＝「書かない」が正規の書き方）。
    null_to_empty = set(defs.get("idf", {}).get("autofix_null_to_empty", []))
    written = []
    if sub.idf:
        idf = sub.idf
        lines = []
        for name in idf.field_order:
            if name in idf.blank_before:
                lines.append("")
            vals = []
            for v in idf.get(name):
                vv = v
                m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", vv.strip())
                if m:  # 日付 / → -（MB_IR0013）
                    vv = f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
                nf = normalize_null(vv, nulls_ok, nulls_nr, to_empty=name in null_to_empty)
                if nf is not None:
                    vv = nf      # 表記揺れ揃え／非推奨 null → missing／null → 空
                elif name in null_to_empty and vv.strip() in nulls_ok:
                    vv = ""      # 既に正規表記の null。この項目では値を書かない
                vals.append(vv)
            while vals and not vals[-1].strip():
                vals.pop()       # 末尾の空値は列を落とす（項目名だけの行にする）
            lines.append("\t".join([name] + vals))
        p = fixed / Path(idf.raw_path).name
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(str(p))
    if sub.sdrf:
        s = sub.sdrf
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
    # account 未指定なら認証系ルールをスキップ（誤検出防止。ddbj/dra と同方針。
    # mb の BS 突合 MB_SR0021-0023 は SAMD 参照で account 非依存＝requires_rdb のため影響なし）
    if not args.account:
        skip_auth = True
    context = ValidationContext(account=args.account, skip_db=skip_db, skip_ncbi=skip_ncbi, skip_auth=skip_auth)
    sub, pre = reader.parse(idf_path, sdrf_path, account=args.account)
    reason = reader.wrong_db_reason(sub)
    if reason:
        print(f"[ERROR] {reason} Aborting MetaboBank validation. (use the correct subcommand)", file=sys.stderr)
        return 2
    out_dir = args.out_dir or str(Path(idf_path or sdrf_path).parent)

    if not args.json:
        cli_modes.print_found(1, "file set")   # idf+sdrf = 1 set
    if not context.skip_db:
        cli_modes.reset_db_access_log()
        try:
            _fetch_db_refs(context, sub, args.account)
        finally:
            # 取得が終わったら必ず接続を返す（gea / ddbj と同方針）。
            from common.db_manager import DatabaseManager
            DatabaseManager().close_all()
    results = pre + Validator(context).run(sub)

    now = datetime.datetime.now(_JST)
    when = started.strftime("%Y-%m-%d %H:%M:%S JST")
    elapsed = str(datetime.timedelta(seconds=int((now - started).total_seconds())))
    version = _tool_version()
    label = f"{Path(idf_path).name if idf_path else ''} {Path(sdrf_path).name if sdrf_path else ''}".strip()
    # ヘッダ用: 参照 SAMD の重複排除数 ＋ submission type（Comment[Submission Type]）
    from common.magetab import biosample as _bs
    _cols = _bs.ref_columns(context, default=("Comment[BioSample]", "Characteristics[biosample_accession]"))
    sample_count = len(_bs.referenced_samds(sub, _cols)) if sub.sdrf else None
    sub_type = sub.idf.submission_type if sub.idf else ""
    summary = build_summary(results, label, version, when, elapsed, sample_count, sub_type)
    if args.json:
        write_json_report(results, out_dir, label, version)
        report_files = ["validation_report.json"]
    else:
        details = build_details(results, label, version, when, elapsed, sample_count, sub_type)
        write_text_reports(summary, details, out_dir)
        report_files = ["validation_report_summary.txt", "validation_report_details.txt"]
        print(cli_modes.stdout_summary(summary))   # === タイトル行は出さず前後に空行

    # BioSample <-> SDRF 双方向 autofix（MB_SR0023）。内部 DB モードのみ提案が出る。
    from apps.metabobank import autofix
    if args.biosample and context.skip_db:
        print("[WARN] Local mode or --skip-db is enabled. The --biosample (-b) option will be ignored.",
              file=sys.stderr)
    proposals = autofix.build_proposals(results)
    if proposals:
        # -b（biosample_mode）あり時のみ SDRF -> BioSample 提案を出す（無ければ BS -> SDRF のみ）
        autofix.review(proposals, force_fix=args.force_fix,
                       biosample_apply=args.biosample_apply, biosample_mode=args.biosample)
        autofix.write_confirmation(proposals, out_dir)
        autofix.apply_bs2sdrf(sub, proposals)   # sub.sdrf を BioSample 値へ（fixed/ に反映される）
        if args.biosample and not context.skip_db:
            autofix.build_ssub_tsvs(sub, proposals, out_dir, _cols)   # ddbj 体裁で保存メッセージを出力

    # fixed 出力: -f 指定時、または bs2sdrf の autofix が確定した場合に SDRF/IDF を fixed/ へ
    has_bs2sdrf = any(p["direction"] == "bs2sdrf" for p in proposals)
    if args.force_fix or has_bs2sdrf:
        for p in _write_fixed(sub, out_dir):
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
