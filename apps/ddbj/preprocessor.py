import sys
import re
from pathlib import Path

from common.cleanup import normalize_space_like
from common.rules.base import is_fatal

ANN_EXTENSIONS = ('.ann', '.annt.tsv', '.ann.txt')
FASTA_EXTENSIONS = ('.fasta', '.seq.fa', '.fa', '.fna', '.seq')

MULTI_SPACE_PATTERN = re.compile(r' {2,}')
# 全角空白も削除
STRIP_CHARS = ' \t\r\n"　'

# preprocessor が出す rule のうち ignore できない（公開を止める）もの。表（rule catalogue）の
# Internal ignore 列が false のもの。ルールのクラスを通らないので、ここに持つ（2026-12-18）
NON_IGNORABLE_PREPROCESS_RULES = frozenset({"ANN0040", "ANN0050", "ANN0140", "ANN0190"})

def starts_non_common_entry(line):
    """ann の行が COMMON 以外のエントリの開始行なら True。

    --common-only は COMMON 部分だけを読むので、この行で読み込みを打ち切る。
    空行・コメント行・継続行（1 列目が空）・ヘッダー行（Entry Feature ...）は False。
    """
    if not line or line.isspace() or line.startswith('#'):
        return False
    entry = line.split('\t', 1)[0].strip(STRIP_CHARS)
    if not entry or entry == "COMMON":
        return False
    return not re.sub(r'\s+', '', line).lower().startswith("entryfeature")


# --scope source でエントリ部から残す feature（source と、エントリにも書ける DDBJ のメタデータ feature）。
# definitions.json の features のうち大文字のもの（STS は生物学的 feature なので除く）
SOURCE_SCOPE_FEATURES = {
    "source", "SUBMITTER", "REFERENCE", "COMMENT", "ST_COMMENT", "DIVISION", "TOPOLOGY",
    "KEYWORD", "DATE", "DATATYPE", "PRIMARY_CONTIG", "SUBCONTACT", "DBLINK",
}


def _is_header_line(line):
    return re.sub(r'\s+', '', line).lower().startswith("entryfeature")


def keep_source_scope_lines(lines):
    """--scope source: COMMON と、エントリ部の source / メタデータ feature の行だけを残す。

    捨てる行は空行に置き換える（行番号を変えないため。レポートの Line と autofix の行指定が通常実行と揃う）。
    捨てた行が entry 名を持っていた場合（entry の最初の feature が CDS など）は、その entry の
    次に残す行の 1 列目へ entry 名を移す（でないと前の entry の続きと読まれる）。
    """
    out = []
    cur_entry = None
    cur_feature = None
    pending_entry = None
    for line in lines:
        if not line or line.isspace() or line.startswith('#') or _is_header_line(line):
            out.append(line)
            continue
        cols = line.split('\t')
        if len(cols) < 3:
            # 列数の足りない行（ANN0140）は通常実行と同じ扱いになるよう、そのまま残して状態も変えない
            out.append(line)
            continue
        entry = cols[0].strip(STRIP_CHARS)
        if entry:
            cur_entry, cur_feature, pending_entry = entry, None, None
        feature = cols[1].strip(STRIP_CHARS) if len(cols) > 1 else ""
        if feature:
            cur_feature = feature
        if cur_entry in (None, "COMMON") or cur_feature in SOURCE_SCOPE_FEATURES:
            if not entry and pending_entry:
                cols[0] = pending_entry
                line = '\t'.join(cols)
            pending_entry = None
            out.append(line)
        else:
            if entry:
                pending_entry = entry
            out.append("")
    return out


# 戻り値の2つ目は「FASTAのパス」ではなく「FASTAのファイル内容(文字列)」になる
# common_only=True（--common-only）のときは COMMON 部分だけを読み、FASTA は読まない
# （fasta_path_str は None でもよい。FASTA 内容は "" を返す）。
# source_only=True（--scope source）のときは .ann を最後まで読むが COMMON と source だけを残し、FASTA は読まない。
# read_fasta=False は .ann を全部読んで FASTA だけ読まない（--scope source のフェーズ 3。fixed/ の .ann を書く）
_LINE_CACHE_MAX = 100_000


def preprocess_files(ann_path_str: str, fasta_path_str, common_only: bool = False,
                     source_only: bool = False, read_fasta=None, cleanup: bool = True,
                     stream_fasta: bool = False) -> tuple[list, str, list]:
    """cleanup=False は値に手を入れない読み方（patent 用）。

    値の前後の空白・引用符を取らない、連続する空白を詰めない、空白に似た文字を置き換えない、
    二重引用符を ANN0185 にしない。見出し行は報告せずに読み飛ばす。CRLF も報告しない。
    列数（ANN0140）・非 ASCII（ANN0040）・行の長さ（ANN0050）の検査は同じ。
    """
    if read_fasta is None:
        read_fasta = not (common_only or source_only)
    ann_path = Path(ann_path_str)
    fasta_path = Path(fasta_path_str) if fasta_path_str else None
    warnings = []

    def _add_warn(level, rule, target, entry, msg, category, is_cleanup=False, file_name=ann_path.name, full_path=ann_path_str):
        """警告・エラー辞書を構築してリストに追加するヘルパー"""
        w = {
            "level": level, "rule": rule, "target": target, "entry": entry,
            "message": msg, "file": file_name, "full_path": full_path, "category": category,
            # FATAL は常に ignore 不可（ANN0185 の二重引用符など、同じ ID でも FATAL の出し口だけ不可にする）
            "internal_ignore": rule not in NON_IGNORABLE_PREPROCESS_RULES and not is_fatal(level),
        }
        if is_cleanup:
            w["is_cleanup"] = True
        warnings.append(w)

    # 1. インメモリで保持するためのリスト
    cleaned_ann_lines = []
    ann_crlf_detected = False
    
    ann0180_count = 0
    ann0170_count = 0
    ann0185_count = 0
    space_like_count = 0
    line_cache = {}   # 整える前の行 → (整えた行, ANN0180 / ANN0170 / ANN0185 の件数の増分)
    
    if common_only:
        # 最初の COMMON 以外のエントリ行で読むのをやめる（数百 MB の ann を丸ごと読まない）。
        # 行番号は先頭からなので変わらない。改行の扱い（open の既定・行ごとの splitlines）は通常時と揃える。
        lines = []
        with open(ann_path, 'r', encoding='utf-8', errors='replace') as f:
            for raw in f:
                if '\r\n' in raw:
                    ann_crlf_detected = True
                parts = raw.splitlines()
                stop = next((i for i, part in enumerate(parts) if starts_non_common_entry(part)), None)
                lines.extend(parts if stop is None else parts[:stop])
                if stop is not None:
                    break
    else:
        with open(ann_path, 'r', encoding='utf-8', errors='replace') as f:
            content = f.read()

        if '\r\n' in content:
            ann_crlf_detected = True

        lines = content.splitlines()
        if source_only:
            lines = keep_source_scope_lines(lines)
    for line_no, clean_line in enumerate(lines, 1):
        # 空白に似た文字（NBSP・全角空白・ゼロ幅空白など）を半角空白へ（2026-10-03）。
        # ANN0040（非 ASCII で fatal）の判定より前に行い、これだけで fatal にしない。
        # 表は common/cleanup（GEA / MetaboBank / BioSample / BioProject と共通）。
        spaced = normalize_space_like(clean_line) if cleanup else clean_line
        if spaced != clean_line:
            space_like_count += 1
            clean_line = spaced
        if not clean_line or clean_line.isspace() or clean_line.startswith('#'):
            cleaned_ann_lines.append(clean_line)
            continue
            
        # 空白(スペース・タブ)をすべて除去し、小文字化して前方一致でヘッダーをキャッチする。
        # 空白を除いた先頭が e / E でなければヘッダーではないので、正規表現をかけない（全行にかけると重い）
        if clean_line.lstrip()[:1] in ("e", "E") and \
                re.sub(r'\s+', '', clean_line).lower().startswith("entryfeature"):
            if cleanup:
                _add_warn("warning", "ANN0190", "file/format", "ALL",
                          f"[Auto-cleanup] Header line was detected and automatically removed. (Line {line_no})",
                          "annotation", is_cleanup=True)
            
            # データは破棄しつつ、下流での行番号ズレを防ぐために「空行」を格納する
            cleaned_ann_lines.append("") 
            continue  # これ以降のカラム分割やエントリーとしての格納処理はスキップ
        
        # 同じ中身の行（assembly_gap の qualifier 行など、WGS では同じ行が数十万回並ぶ）は、
        # 一度整えた結果を使い回す。行番号つきの指摘（ANN0140 / ANN0040 / ANN0050）が出ない行だけ覚える
        cached = line_cache.get(clean_line)
        if cached is not None:
            out_line, d180, d170, d185 = cached
            ann0180_count += d180
            ann0170_count += d170
            ann0185_count += d185
            cleaned_ann_lines.append(out_line)
            continue
        counts_before = (ann0180_count, ann0170_count, ann0185_count)

        cols = clean_line.split('\t')
        num_cols = len(cols)
                
        if num_cols not in (3, 4, 5):
            entry_name = cols[0].strip() if cols[0].strip() else "ALL"
            base_msg = f"Invalid column count (Expected 3, 4 or 5, Found {num_cols})."
            # 6 列目以降が空（末尾タブ）なら切り詰めて先へ進む。値があるとき（行頭のタブが多く
            # 列がずれた行など）に切ると、その値が fixed/ から消えるので行をそのまま残す（#15）
            trailing_empty = num_cols > 5 and all(not c.strip() for c in cols[5:])
            if trailing_empty:
                msg = f"{base_msg} Empty columns 6 and beyond will be ignored."
            elif num_cols > 5:
                msg = f"{base_msg} Columns 6 and beyond have values; the line is kept as is."
            else:
                msg = base_msg

            _add_warn("ERROR", "ANN0140", "file", entry_name, msg, "annotation")

            if trailing_empty:
                cols = cols[:5]
            else:
                # 正常に処理できないため、元のまま追加してスキップ
                cleaned_ann_lines.append(clean_line)
                continue
                                                                
        # ANN0180, ANN0170, ANN0185 の処理
        cleaned_cols = []
        # cleanup=False は値をそのまま通す（前後の空白・引用符・連続する空白に手を入れない）
        for i, val in enumerate(cols if cleanup else ()):
            if val:
                # 正規表現ではなく組み込みメソッドで高速に前後の空白・クォートを除去
                cleaned_val = val.strip(STRIP_CHARS)
                if cleaned_val != val:
                    ann0180_count += 1
                    val = cleaned_val
            
                if i == 4 and val:
                    # 連続スペースの縮約
                    new_val = MULTI_SPACE_PATTERN.sub(' ', val)
                    if new_val != val:
                        ann0170_count += 1
                        val = new_val
                        
                    if '"' in val:
                        ann0185_count += 1
                    
            cleaned_cols.append(val)
        if not cleanup:
            cleaned_cols = cols

        entry_id = cleaned_cols[0] if cleaned_cols[0] else "UNKNOWN"

        if not clean_line.isascii():
            _add_warn("fatal", "ANN0040", "", entry_id, f"Non-ASCII characters detected. (Line {line_no})", "annotation")

        if len(clean_line) > 10000:
            _add_warn("fatal", "ANN0050", "", entry_id, f"Line exceeds 10,000 characters. (Line {line_no})", "annotation")

        out_line = '\t'.join(cleaned_cols)
        # locus_tag の行のように 1 回しか出ない行も多いので、覚える数に上限を置く（メモリを増やさない）
        if len(line_cache) < _LINE_CACHE_MAX and num_cols in (3, 4, 5) and clean_line.isascii() \
                and len(clean_line) <= 10000:
            line_cache[clean_line] = (out_line, ann0180_count - counts_before[0],
                                      ann0170_count - counts_before[1], ann0185_count - counts_before[2])
        cleaned_ann_lines.append(out_line)

    if ann0180_count > 0:
        _add_warn("warning", "ANN0180", "file/format", "ALL", 
                  f"[Auto-cleanup] Surrounding spaces or double-quotes were automatically removed. ({ann0180_count} items)", 
                  "annotation", is_cleanup=True)
    if ann0170_count > 0:
        _add_warn("warning", "ANN0170", "qualifier", "ALL", 
                  f"[Auto-cleanup] Consecutive spaces will be automatically reduced to a single space. ({ann0170_count} items)", 
                  "annotation", is_cleanup=True)
    if space_like_count > 0:
        _add_warn("warning", "ANN0170", "qualifier", "ALL",
                  f"[Auto-cleanup] Space-like characters (no-break space, ideographic space, zero-width space, etc.) "
                  f"were automatically replaced with a regular space. ({space_like_count} lines)",
                  "annotation", is_cleanup=True)
    if ann0185_count > 0:
        _add_warn("FATAL", "ANN0185", "qualifier", "ALL", 
                  'Double quotes (") are not allowed.', 
                  "annotation")

    # =========================================================
    # 3. FASTAファイルのCRLFチェックとインメモリ読み込み
    # =========================================================
    fasta_crlf_detected = False
    fasta_content = ""

    if read_fasta and stream_fasta:
        # 全文を読まず、ファイルの場所だけを渡す（apps/ddbj/fasta_stream.py。issue #28。2027-01-02）。
        # 開けないときの例外は全文を読むときと同じにする。テキストモードは '\r\n' を '\n' にして渡すので、
        # 全文を読む方でも下の '\r\n' は見つからない（ANN0035 の FASTA 側は出ない）。
        from apps.ddbj.fasta_stream import FastaFile
        with open(fasta_path, 'r', encoding='utf-8', errors='replace') as fin:
            fin.read(1)
        fasta_content = FastaFile(fasta_path)
    elif read_fasta:
        with open(fasta_path, 'r', encoding='utf-8', errors='replace') as fin:
            fasta_content = fin.read()
            if '\r\n' in fasta_content:
                fasta_crlf_detected = True

    if fasta_crlf_detected:
        _add_warn("warning", "ANN0035", "file/format", "ALL", 
                  "[Auto-cleanup] Line endings will be automatically converted to LF.", 
                  "sequence", is_cleanup=True, file_name=fasta_path.name, full_path=fasta_path_str)

    if ann_crlf_detected:
        _add_warn("warning", "ANN0035", "file/format", "ALL", 
                  "[Auto-cleanup] Line endings will be automatically converted to LF.", 
                  "annotation", is_cleanup=True)

    return cleaned_ann_lines, fasta_content, warnings