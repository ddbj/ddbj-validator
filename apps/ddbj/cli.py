import os
import sys
import argparse
import logging
from pathlib import Path
from dotenv import load_dotenv
from apps.ddbj.file_manager import find_file_pairs
from apps.ddbj.preprocessor import ANN_EXTENSIONS, FASTA_EXTENSIONS
from apps.ddbj.orchestrator import ValidatorPipeline
from apps.ddbj.reporter import ValidationReporter

load_dotenv()


SCOPES = ("common", "source", "all")


def _resolve_scope(args):
    """--scope と --common-only（後方互換）から範囲を決め、args.common_only / args.source_only を立てる。"""
    if args.common_only and args.scope not in (None, "common"):
        print(f"[ERROR] --common-only cannot be used with --scope {args.scope}.", file=sys.stderr)
        sys.exit(1)
    args.scope = "common" if args.common_only else (args.scope or "all")
    args.common_only = args.scope == "common"
    args.source_only = args.scope == "source"
    # FASTA を読まない範囲（.ann だけでも実行できる）
    args.ann_only = args.common_only or args.source_only


def _build_parser():
    parser = argparse.ArgumentParser(description="DDBJ Validator")
    
    # 位置引数（ターゲット）を追加。0個以上の引数を受け付ける
    parser.add_argument("targets", nargs="*", help="Target directories or files (default: current directory)")
    parser.add_argument("-r", "--record", help="DDBJ Record (v3 JSON) of Trad entries, in place of an ANN/FASTA pair")
    
    # 既存のフラグも後方互換性のために残す
    parser.add_argument("-d", "--dir", action="append", help="Target directory (deprecated, use positional arguments)")
    parser.add_argument("-a", "--ann", help="Annotation file (deprecated, use positional arguments)")
    parser.add_argument("-s", "--seq", help="Sequence file (deprecated, use positional arguments)")
    parser.add_argument("--account", type=str, help="Submitter account ID")
    parser.add_argument("-j", "--jobs", type=int, default=None, help="Number of parallel processes (default: up to 8. Use 0 to use all available cores)")
    parser.add_argument("-w", "--web", action="store_true", help="NSSS (web submission) mode")
    parser.add_argument("--json", action="store_true", help="Output report as JSON (validation_report.json). -j is --jobs, not JSON")
    parser.add_argument("-f", "--force-fix", action="store_true", help="Automatically apply all auto-fixes without prompting")
    # 検証する範囲（2026-11-04）。common = COMMON だけ（レポートのみ）、source = COMMON と source だけ
    # （FASTA は読まない。fixed/ には .ann だけを書く）、all = すべて（既定）
    parser.add_argument("--scope", choices=SCOPES, default=None,
                        help="What to validate: common = the COMMON entry only (report only, no auto-fix); "
                             "source = COMMON and source features (other features and FASTA are not read; fixed/ gets the .ann only); "
                             "all = everything (default)")
    # 後方互換: --scope common と同じ
    parser.add_argument("--common-only", action="store_true",
                        help="Same as --scope common")
    # 前回の出力を消してから実行（既定は消さず同名上書き）。curator は wrapper（ddbj-validator.sh）が
    # DDBJ_VALIDATOR_CLEAN=1 を設定して既定を有効にする。--no-clean で打ち消せる
    parser.add_argument("--clean", action=argparse.BooleanOptionalAction,
                        default=os.environ.get("DDBJ_VALIDATOR_CLEAN") == "1",
                        help="Empty fixed/, aa/ and reports/ in the output directory before running (default: overwrite same-name files only)")
    # ファイル横断の表（rule id ごとの集計・同じ出方のファイルのまとめ・ファイル × rule id の行列）を reports/ に追加で出す。
    # curator は wrapper（ddbj-validator.sh）が DDBJ_VALIDATOR_SUMMARY_TABLE=1 を設定して既定を有効にする（--clean と同じ）。
    # --no-summary-table で打ち消せる
    parser.add_argument("--summary-table", action=argparse.BooleanOptionalAction,
                        default=os.environ.get("DDBJ_VALIDATOR_SUMMARY_TABLE") == "1",
                        help="Also write reports/validation_report_table.txt and .tsv: counts by rule id across files, "
                             "files grouped by the same pattern of messages, and a file x rule id matrix")
    # 関連 BioSample を SSUB 単位の更新用 TSV として出力（内部使用のみ・要内部DB）
    parser.add_argument("-b", "--biosample", action="store_true", help="Generate SSUB-unit BioSample update TSV from DBLINK biosample accessions (internal use; requires internal DB)")
    # -f -b 時の同期方向（内部/テスト用）。ann2bs は「全 [b]（ann 値で BioSample を更新）」を非対話で再現する。
    parser.add_argument("--biosample-apply", choices=["bs2ann", "ann2bs"], default="bs2ann",
                        help=argparse.SUPPRESS)

    # --- ユーザー向けメインオプション ---
    # 出力ディレクトリの指定 (-o / --out-dir)
    parser.add_argument("-o", "--out-dir", type=str, help="Output directory for reports and fixed files")
    
    parser.add_argument("-l", "--local", action="store_true", help="Run in completely local mode (Skip both internal DB and NCBI API)")
    parser.add_argument("-n", "--ncbi-api", action="store_true", help="Run with public NCBI API (Skip internal DB, but use NCBI API)")
    
    # --- 開発者向け個別制御オプション ---
    parser.add_argument("--skip-db", action="store_true", help="Skip internal DB queries")
    parser.add_argument("--skip-ncbi", action="store_true", help="Skip NCBI API queries")
    parser.add_argument("--skip-auth", action="store_true", help="Skip rules that require DDBJ account authentication")
    
    # NCBI API key 指定
    parser.add_argument("--ncbi-api-key", type=str, help="NCBI API key to increase rate limits (optional)")

    # システム診断ログの詳細化（開発者向け）
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose system/debug logging to stderr (for developers)")
    return parser


def _init_logging(args):
    # --- ロギングの初期化 ---
    # システム診断・警告ログは標準エラー出力(stderr)へ出す（標準出力＝検証結果と分離する）。
    # 既定は WARNING 以上のみ表示。-v 指定時のみ DEBUG まで出力し、内部の握りつぶし例外なども可視化する。
    log_level = logging.DEBUG if args.verbose else logging.WARNING
    logging.basicConfig(level=log_level, format="%(levelname)s [%(name)s] %(message)s", stream=sys.stderr)

    if args.ncbi_api_key:
        os.environ["NCBI_API_KEY"] = args.ncbi_api_key


def _resolve_modes(args):
    # --- オプションの論理解決 ---
    skip_db = False
    skip_ncbi = False
    skip_auth = False

    # 1. ローカルモードの適用 (-l)
    if args.local:
        skip_db = True
        skip_ncbi = True

    # 2. NCBI APIモードの適用 (-n)
    # (-l と同時に指定された場合、NCBIをスキップするという設定を上書きしてONにする)
    if args.ncbi_api:
        skip_db = True
        skip_ncbi = False

    # 3. 開発者向け個別指定オプションの適用 (さらに上書き)
    if args.skip_db:
        skip_db = True
    if args.skip_ncbi:
        skip_ncbi = True

    # Online mode で認証オフ
    if args.skip_auth:
        print("\n[ INFO ]\nSkipping authentication-dependent rules. This option is not intended for local mode.\n", file=sys.stderr)
        skip_auth = True
        
    # --- 0. 並列数の決定 ---
    cpu_count = os.cpu_count() or 1
    if args.jobs is None:
        # 未指定: 最大8までに制限 (OOMとI/Oスラッシングを防止)
        jobs = min(cpu_count, 8)
    elif args.jobs <= 0:
        # -j 0 指定: 制限なしでありったけのコアを使う (HPC等のハイエンド環境向け)
        jobs = cpu_count
    else:
        # 明示的な指定 (例: -j 16)
        jobs = args.jobs
    return skip_db, skip_ncbi, skip_auth, jobs


def _record_targets(args):
    """-r の Record を .ann と FASTA に書き出し、その .ann を対象にする（apps/ddbj/record_reader.py）。

    書き出し先は出力先（-o、無ければ Record のあるディレクトリ）の record/。レポートは出力先に出る。
    """
    from apps.ddbj import record_reader

    if args.targets or args.dir or args.ann or args.seq:
        print("[ERROR] -r/--record cannot be combined with ANN/FASTA targets.", file=sys.stderr)
        sys.exit(1)
    path = Path(args.record)
    if not args.out_dir:
        args.out_dir = str(path.parent)
    try:
        record = record_reader.load(path)
        ann_path, _, _ = record_reader.write(record, Path(args.out_dir) / "record", path.stem)
    except record_reader.RecordError as e:
        print(f"[FATAL] {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:  # 形の崩れた Record。トレースバックではなく、読めなかったと言う
        print(f"[FATAL] DDBJ Record を .ann / FASTA に書き出せません: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
    return [str(ann_path)]


def _resolve_targets(args):
    # --- 1. ターゲットの収集とデフォルト設定 ---
    raw_targets = _record_targets(args) if args.record else list(args.targets)
    if args.dir: raw_targets.extend(args.dir)
    if args.ann: raw_targets.append(args.ann)
    if args.seq: raw_targets.append(args.seq)

    # 何も指定されなかった場合はカレントディレクトリを対象とする
    if not raw_targets:
        raw_targets = ["."]

    # --- 2. ディレクトリとファイルの振り分けと存在チェック ---
    dirs = []
    files = []
    # 複数回同じパスが指定された場合の重複を排除
    for t in list(dict.fromkeys(raw_targets)): 
        p = Path(t)
        if p.is_dir():
            dirs.append(p)
        elif p.is_file():
            files.append(p)
        else:
            print(f"[ERROR] Target not found: '{t}'", file=sys.stderr)
            sys.exit(1)

    # --- 3. 追加チェック1: 混在エラー ---
    if dirs and files:
        print("[ERROR] Cannot mix directories and files in arguments. Please specify only directories or only files.", file=sys.stderr)
        sys.exit(1)

    pairs = []
    
    # -o オプションで指定された出力先ディレクトリの初期化
    report_out_dir = None 
    if args.out_dir:
        report_out_dir = Path(args.out_dir)
        report_out_dir.mkdir(parents=True, exist_ok=True)
        
    target_dirs_for_report = []

    # --- 4. ディレクトリモードの処理 ---
    if dirs:
        if len(dirs) > 1:
            print("[ERROR] Cannot specify multiple directories. Please specify only one directory.", file=sys.stderr)
            sys.exit(1)

        target_dirs_for_report = dirs
        for d in dirs:
            if not report_out_dir: report_out_dir = d
            
            sub_pairs, file_errors = find_file_pairs(d, require_fasta=not args.ann_only)
            
            if file_errors:
                for err in file_errors:
                    print(f"[FATAL] {err['message']}", file=sys.stderr)
                sys.exit(1)

            if not sub_pairs:
                if args.ann_only:
                    print(f"[FATAL] No annotation files found in '{d}'.", file=sys.stderr)
                else:
                    print(f"[FATAL] No matching ANN/FASTA file pairs found in '{d}'.", file=sys.stderr)
                sys.exit(1)
                
            pairs.extend(sub_pairs)
                            
        set_str = "1 file set" if len(pairs) == 1 else f"{len(pairs)} file sets"
        print(f"Found {set_str} in 1 directory.")

    # --- 5. ファイルモードの処理 ---
    elif files:
        # 追加チェック3: 拡張子の妥当性チェック
        valid_files = []
        for f in files:
            is_valid = any(f.name.endswith(ext) for ext in ANN_EXTENSIONS + FASTA_EXTENSIONS)
            if not is_valid:
                print(f"[ERROR] Invalid ANN or FASTA file extension for '{f.name}'.", file=sys.stderr)
                sys.exit(1)
            valid_files.append(f)

        paired_stems = set()
        for f in valid_files:
            if not report_out_dir: report_out_dir = f.parent
            target_dirs_for_report.append(f.parent)
            
            is_ann = any(f.name.endswith(ext) for ext in ANN_EXTENSIONS)
            
            base_name = f.name
            for ext in ANN_EXTENSIONS + FASTA_EXTENSIONS:
                if f.name.endswith(ext):
                    base_name = f.name[:-len(ext)]
                    break
            
            # すでにペアとして処理済みの場合はスキップ
            if base_name in paired_stems:
                continue 

            ann_path = None
            seq_path = None

            if is_ann:
                ann_path = str(f)
                for ext in FASTA_EXTENSIONS:
                    candidate = f.parent / (base_name + ext)
                    if candidate.is_file():
                        seq_path = str(candidate)
                        break
            else:
                seq_path = str(f)
                for ext in ANN_EXTENSIONS:
                    candidate = f.parent / (base_name + ext)
                    if candidate.is_file():
                        ann_path = str(candidate)
                        break
            
            if args.ann_only:
                # COMMON（と source）だけを見るので FASTA は不要。FASTA だけが指定された場合は対応する .ann が要る
                if not ann_path:
                    print(f"[FATAL] Corresponding annotation file not found for '{f}'.", file=sys.stderr)
                    sys.exit(1)
            elif not ann_path or not seq_path:
                print(f"[FATAL] Corresponding paired file not found for '{f}'.", file=sys.stderr)
                sys.exit(1)
            
            pairs.append((ann_path, seq_path))
            paired_stems.add(base_name)
            
        # 重複する出力先ディレクトリを整理
        target_dirs_for_report = list(dict.fromkeys(target_dirs_for_report))
    return pairs, report_out_dir, target_dirs_for_report


# 実行ごとに中身を空にする出力ディレクトリ（出力先 = -o、無ければ対象ディレクトリ）
OUTPUT_DIR_NAMES = ("fixed", "aa", "reports", "biosample")


def clear_output_dirs(base_dir, pairs=()):
    """前回の実行結果を出力先から消す（--clean のとき、2026-11-03）。

    同名ファイルは上書きされるが、登録ファイル名を変えて再実行すると前回の fixed/ が残り、
    そのまま load-nsub すると二重登録になる。--clean では fixed/ aa/ reports/ biosample/ を空にする。
    一般ユーザが fixed/ に別のファイルを置いていることもあるので、既定では消さない。
    - symlink のディレクトリはたどらない（リンク先を消さない）
    - 入力ファイルを含むディレクトリは消さない（例: -o . fixed/ で fixed/ の登録ファイルを検証する場合）
    戻り値: [(ディレクトリ名, 消したファイル数)]
    """
    import shutil
    base = Path(base_dir)
    inputs = [Path(p).resolve() for pair in pairs for p in pair if p]
    cleared = []
    for name in OUTPUT_DIR_NAMES:
        d = base / name
        if d.is_symlink():
            print(f"[WARN] {d} is a symbolic link. Previous outputs in it are not cleared.", file=sys.stderr)
            continue
        if not d.is_dir():
            continue
        real = d.resolve()
        if any(real in p.parents for p in inputs):
            print(f"[WARN] {d} contains input files. Previous outputs in it are not cleared.", file=sys.stderr)
            continue
        n = sum(1 for p in d.rglob("*") if p.is_file() or p.is_symlink())
        for child in d.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        if n:
            cleared.append((name, n))
    return cleared


# 前回の残りを警告するディレクトリ（登録ファイルが置かれ、名前が変わると残るもの）
STALE_CHECK_DIR_NAMES = ("fixed", "aa")


def find_stale_outputs(base_dir, since):
    """今回の実行で書かなかった（mtime が since より前の）ファイルを返す。{ディレクトリ名: [ファイル名]}"""
    stale = {}
    for name in STALE_CHECK_DIR_NAMES:
        d = Path(base_dir) / name
        if not d.is_dir():
            continue
        old = sorted(p.name for p in d.iterdir() if p.is_file() and p.stat().st_mtime < since)
        if old:
            stale[name] = old
    return stale


def warn_stale_outputs(base_dir, since):
    """前回の残りがあれば警告する（消さない）。load-nsub で前回のファイルまで登録するのを防ぐため"""
    for name, files in find_stale_outputs(base_dir, since).items():
        shown = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
        print(f"[WARN] {name}/ has {len(files)} file(s) not written by this run (from an earlier run?): {shown}", file=sys.stderr)
        print("       Remove them, or run with --clean to empty fixed/, aa/ and reports/ first.", file=sys.stderr)


def _run(args, pairs, report_out_dir, target_dirs_for_report, skip_db, skip_ncbi, jobs):
    import time
    # 前回の残りの判定基準（mtime 比較。少し余裕を持たせる）
    run_started = time.time() - 1

    # --clean: 前回の出力（fixed/ aa/ reports/ biosample/）を消してから実行する。
    # 検証の前に消すので、途中で落ちても新しいレポートと古い fixed/ が並んで残らない
    if args.clean and report_out_dir:
        cleared = clear_output_dirs(report_out_dir, pairs)
        if cleared:
            print("[INFO] Cleared previous outputs: " + ", ".join(f"{n}/ ({c} files)" for n, c in cleared))

    # --- パイプラインの実行とレポート出力 --- #
    account_id = args.account
    
    # ローカルモード (-l) や --skip-db が有効な場合はDBアクセスができないため、アカウント認証を無効化
    if skip_db and account_id:
        print("[WARN] Local mode or --skip-db is enabled. The --account option will be ignored.", file=sys.stderr)
        account_id = None
        
    is_curator_mode = (account_id is None)  # --account が有効でなければ内部キュレーター扱い

    # -b/--biosample: SSUB 単位の BioSample 更新用 TSV を生成（内部 DB 必須）。
    # --account と同様、ローカル/--skip-db 時は DB を引けないため警告して無効化する。
    emit_biosample_tsv = args.biosample
    if skip_db and emit_biosample_tsv:
        print("[WARN] Local mode or --skip-db is enabled. The --biosample (-b) option will be ignored.", file=sys.stderr)
        emit_biosample_tsv = False

    # --common-only はレポートだけを出す（autofix・-b の TSV はエントリ部が要るので行わない）
    if args.common_only:
        if emit_biosample_tsv:
            print("[WARN] --common-only is enabled. The --biosample (-b) option will be ignored.", file=sys.stderr)
            emit_biosample_tsv = False
        if args.force_fix:
            print("[WARN] --common-only is enabled. The --force-fix (-f) option will be ignored.", file=sys.stderr)
    # --scope source の -b は ann の一部しか読まないので行わない（BioSample の突合と autofix は行う）
    if args.source_only and emit_biosample_tsv:
        print("[WARN] --scope source is enabled. The --biosample (-b) option will be ignored.", file=sys.stderr)
        emit_biosample_tsv = False

    # NSUB = ann/fasta のサブミッションID（TSV ファイル名 SSUBID_NSUBID.txt に使用）。
    # 対象ディレクトリのパス／ann ファイル名から NSUB/DSUB を抽出する
    # （例: ".../NSUB003703/20260608/" や "20260608NSUB003703....ann" → "NSUB003703"）。
    # 見つからなければ対象ディレクトリの basename にフォールバック。
    import re as _re
    nsub = None
    _search = []
    if target_dirs_for_report:
        _search.append(str(target_dirs_for_report[0].resolve()))
    if pairs:
        _search.append(str(pairs[0][0]))  # ann ファイルパス
    for _s in _search:
        _m = _re.search(r'[ND]SUB\d+', _s)
        if _m:
            nsub = _m.group(0)
            break
    if nsub is None:
        nsub = target_dirs_for_report[0].name if target_dirs_for_report else None

    pipeline = ValidatorPipeline(
        pairs, report_out_dir, args.web, args.force_fix, jobs,
        skip_db=skip_db, skip_ncbi=skip_ncbi, skip_auth=args.skip_auth,
        account_id=account_id, is_curator_mode=is_curator_mode,
        emit_biosample_tsv=emit_biosample_tsv, nsub=nsub,
        biosample_apply=args.biosample_apply, common_only=args.common_only,
        source_only=args.source_only
    )
        
    start_time = time.time()
    
    # バージョンは biosample と独立管理（apps/ddbj/__init__.py の __version__）
    try:
        from apps.ddbj import __version__ as tool_version
    except Exception:
        tool_version = "unknown"
    
    try:
        # 1. 検証の実行と Autofix 提案の収集 (戻り値はメモリ配列ではなく JSONL のパスリスト)
        jsonl_paths = pipeline.run_validation()
        
        end_time = time.time()
        
        # 2. レポートの生成 (ストリーミング処理)
        # -o オプションがあればそれを最優先に、なければ対象ディレクトリに出力
        target_dir = report_out_dir if args.out_dir else (target_dirs_for_report[0] if target_dirs_for_report else Path(report_out_dir))
        reporter = ValidationReporter(out_dir=target_dir)
        scope = {"common": "common_only", "source": "common_source"}.get(args.scope)
        # NCBI API に届かなかったリクエストの数（検証エラーではないのでレポートのヘッダーと画面に別に出す）
        from common.ncbi_api import ncbi_failures
        ncbi_failed = len(ncbi_failures())
        if args.json:
            reporter.write_json_report(jsonl_paths, version=tool_version, scope=scope, ncbi_failed=ncbi_failed)
            report_files = ["validation_report.json"]
            if args.summary_table:
                reporter.write_table_report(jsonl_paths, header_info=f"Version: {tool_version}\n",
                                            set_str=f"{sum(1 for p in jsonl_paths if 'Submission_Cross_File' not in str(p))} file sets")
                report_files += ["validation_report_table.txt", "validation_report_table.tsv"]
        else:
            reporter.generate_report(jsonl_paths, print_console=True, start_time=start_time, end_time=end_time, version=tool_version, scope=scope, ncbi_failed=ncbi_failed,
                                     table=args.summary_table)
            report_files = ["validation_report_summary.txt", "validation_report_details.txt"]
            if args.summary_table:
                report_files += ["validation_report_table.txt", "validation_report_table.tsv"]

        # 3. Autofix の承認と適用（--common-only はレポートのみ。fixed/ aa/ は作らない）。
        # DDBJ Record（-r）も同じ: 直るのは書き出した .ann で、Record ではない
        if not args.common_only and not args.record:
            pipeline.run_autofix()

        # 既定（--clean 無し）では前回の fixed/ aa/ が残りうるので、今回書かなかったファイルを警告する
        if not args.clean and report_out_dir:
            warn_stale_outputs(report_out_dir, run_started)

        # --- 変更点: 表示用パスに reports ディレクトリを追加 ---
        reports_dir = target_dir / "reports"
        print(f"\n\n[ All reports successfully generated to {reports_dir} ]")
        if ncbi_failed:
            req = "request" if ncbi_failed == 1 else "requests"
            print(f"\n[WARNING] NCBI API could not be reached ({ncbi_failed} {req} failed after retries). "
                  f"Checks that use NCBI were not fully done; run again later.")
        for _f in report_files:
            print(f"  {_f}")
        print()
    finally:
        # 4. コンテナやホストのディスクを圧迫しないよう、テンポラリファイルを確実に削除
        pipeline.cleanup_tmp_dir()


def main():
    args = _build_parser().parse_args()
    _resolve_scope(args)
    _init_logging(args)
    skip_db, skip_ncbi, skip_auth, jobs = _resolve_modes(args)
    pairs, report_out_dir, target_dirs_for_report = _resolve_targets(args)
    _run(args, pairs, report_out_dir, target_dirs_for_report, skip_db, skip_ncbi, jobs)


if __name__ == "__main__":
    main()
