"""フェーズ 3 の書き出し: 承認済み autofix の .ann への適用、クリーンな .ann / FASTA、CDS アミノ酸 FASTA。

`AutofixTask` と `_apply_autofix_worker` は ProcessPoolExecutor に渡すため**モジュールのトップレベル**に置く
（pickle 可能である必要がある）。他はファイル書き出しの純粋な関数。
2026-09-15 に apps/ddbj/orchestrator.py から移動（中身は不変）。
"""
import pickle
import shutil
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apps.ddbj.preprocessor import preprocess_files, ANN_EXTENSIONS
from apps.ddbj.parser import parse_ddbj_submission, strip_terminator, has_seq_cleanup_chars, SEQ_CLEANUP_PATTERN
from apps.ddbj.utils.translation import get_cds_translation_params, get_insdc_translation
from common.features import get_features, get_expected_transl_table


@dataclass(frozen=True)
class AutofixTask:
    """Autofix 適用ワーカー (_apply_autofix_worker) へ渡す入力一式。"""
    ann_path: Any
    seq_path: Any
    file_updates: Any
    tax_data: Any
    cv_terms: Any
    report_out_dir: Any
    # definitions.json（metadata_field の判定に使う）。空だと再パース時に DBLINK 等が生物学的
    # フィーチャー扱いになり、COMMON テンプレートの展開先がずれる。
    ddbj_dict: Any = None
    # 検証ワーカーが書いた前処理済みの ann 行・クリーンな FASTA・AA FASTA の置き場（.val_tmp）。
    # あればそれを使い、ファイルの読み直しと再パースをしない。
    tmp_dir_str: Any = None
    # --scope source: fixed/ には .ann だけを書く（FASTA は読まないので、FASTA と aa/ は作らない）
    source_only: bool = False


def phase3_cache_paths(tmp_dir_str, ann_path):
    """検証ワーカー（フェーズ 2）が書き、ここ（フェーズ 3）が使う中間ファイルのパス。

    以前はフェーズ 3 で .ann と FASTA を読み直して前処理・パースをやり直しており、
    数 GB のゲノムでは全体の 2〜4 割がそれだった（2026-10-31）。
    名前は検証結果の JSONL（<ann ファイル名>.jsonl）にそろえる。
    """
    base = Path(tmp_dir_str) / Path(ann_path).name
    return {
        "ann_lines": base.with_name(base.name + ".annlines.pkl"),
        "fasta": base.with_name(base.name + ".fixed.fasta"),
        "aa": base.with_name(base.name + ".aa.faa"),
    }


def write_phase3_cache(tmp_dir_str, ann_path, ann_lines, fasta_content, records, tax_data, cv_terms):
    """フェーズ 3 で要るもの（前処理済みの ann 行・クリーンな FASTA・AA FASTA）を中間ファイルに書く。

    records はパース直後（検証で触る前）のものを渡す。フェーズ 3 で再パースした結果と同じにするため。
    """
    paths = phase3_cache_paths(tmp_dir_str, ann_path)
    fast_copy_and_fix_fasta(fasta_content, paths["fasta"])
    write_aa_fasta(records, paths["aa"], tax_data, cv_terms)
    # ann 行は最後に書く。これがあることを「中間ファイルがそろっている」印にする
    with open(paths["ann_lines"], "wb") as f:
        pickle.dump(ann_lines, f, protocol=pickle.HIGHEST_PROTOCOL)


# ============================================================================
# ワーカー2: Autofix 適用とファイル生成を行う
# ============================================================================
def _apply_autofix_worker(task):
    ann_path = task.ann_path
    seq_path = task.seq_path
    file_updates = task.file_updates
    tax_data = task.tax_data
    cv_terms = task.cv_terms
    report_out_dir = task.report_out_dir

    if task.source_only:
        return _write_source_scope_ann(ann_path, file_updates, report_out_dir)

    cache = phase3_cache_paths(task.tmp_dir_str, ann_path) if task.tmp_dir_str else None
    use_cache = cache is not None and cache["ann_lines"].exists()
    if use_cache:
        with open(cache["ann_lines"], "rb") as f:
            ann_lines = pickle.load(f)
        records = None
    else:
        ann_lines, fasta_content, _ = preprocess_files(ann_path, seq_path)
        records, _, _ = parse_ddbj_submission(fasta_content, ann_path, ann_lines, task.ddbj_dict or {})
    
    # -o オプションがあればそこへ。なければ入力ファイルの親へ
    base_out_dir = Path(report_out_dir) if report_out_dir else Path(ann_path).parent
    
    fixed_dir = base_out_dir / "fixed"
    fixed_dir.mkdir(parents=True, exist_ok=True)
    
    fixed_fasta = fixed_dir / Path(seq_path).name 
    if use_cache:
        # FASTA が空のときは中間ファイルもできない（fast_copy_and_fix_fasta と同じ）
        if cache["fasta"].exists():
            shutil.move(str(cache["fasta"]), str(fixed_fasta))
    else:
        fast_copy_and_fix_fasta(fasta_content, fixed_fasta)
                
    original_ann_name = _fixed_ann_name(ann_path)
    fixed_ann = fixed_dir / original_ann_name
    
    if file_updates:
        write_autofix_to_file(ann_lines, file_updates, fixed_ann)
    else:
        write_clean_ann(ann_lines, fixed_ann)

    aa_dir = base_out_dir / "aa"
    base_name = original_ann_name[:-4] if original_ann_name.endswith('.ann') else Path(original_ann_name).stem
    aa_fasta_path = aa_dir / f"AA_{base_name}.faa"
    
    if use_cache:
        is_aa_written = cache["aa"].exists()
        if is_aa_written:
            aa_fasta_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(cache["aa"]), str(aa_fasta_path))
    else:
        is_aa_written = write_aa_fasta(records, aa_fasta_path, tax_data, cv_terms)
    
    msgs = []
    if file_updates:
        msgs.append(f"  => Auto-fixed ANN saved to: {fixed_ann}")
    else:
        msgs.append(f"  => Cleaned ANN saved to: {fixed_ann}")
    msgs.append(f"  => Cleaned FASTA saved to: {fixed_fasta}")
    if is_aa_written:
        msgs.append(f"  => Translated AA FASTA saved to: {aa_fasta_path}")
        
    return "\n".join(msgs)
    
    


def _fixed_ann_name(ann_path):
    """fixed/ に書く .ann の名前（.annt.tsv / .ann.txt も .ann にそろえる）。"""
    name = Path(ann_path).name
    for ext in ANN_EXTENSIONS:
        if name.endswith(ext):
            return name[:-len(ext)] + ".ann"
    return Path(ann_path).with_suffix(".ann").name


def _write_source_scope_ann(ann_path, file_updates, report_out_dir):
    """--scope source のフェーズ 3: .ann を全部読み直して autofix を当て、fixed/ に .ann だけを書く。

    検証は COMMON と source の行だけで行ったが、autofix の行指定は元の行番号なので、全行に当てられる。
    FASTA は読まないので fixed/ の FASTA と aa/ は作らない。
    """
    ann_lines, _, _ = preprocess_files(ann_path, None, read_fasta=False)
    base_out_dir = Path(report_out_dir) if report_out_dir else Path(ann_path).parent
    fixed_dir = base_out_dir / "fixed"
    fixed_dir.mkdir(parents=True, exist_ok=True)
    fixed_ann = fixed_dir / _fixed_ann_name(ann_path)
    if file_updates:
        write_autofix_to_file(ann_lines, file_updates, fixed_ann)
        return f"  => Auto-fixed ANN saved to: {fixed_ann}"
    write_clean_ann(ann_lines, fixed_ann)
    return f"  => Cleaned ANN saved to: {fixed_ann}"


class _UpdateIndex:
    """提案を、当たる行の条件で引けるようにしたもの。

    行ごとに全提案を見ると「行数 x 提案数」の照合になり、locus_tag などの提案が数千件あると
    それだけで数十秒かかる（2026-12-30）。
    """
    def __init__(self, updates):
        self.updates = updates
        self.add_qualifiers = defaultdict(list)  # feature_line → 提案
        # 条件 → 提案の番号（昇順）。COMMON の行にはどの entry の提案も当たるので、entry を問わない表も持つ
        self._any_entry = defaultdict(list)
        self._by_entry = defaultdict(list)
        for i, u in enumerate(updates):
            action = u.get("action", "")
            old_value = str(u.get("old_value", "")).strip()
            qualifier = str(u.get("qualifier", "")).strip()
            if action == "update_location":
                key = (action, str(u.get("feature_type", "")).strip(), old_value.replace(" ", ""))
            elif action == "update_qualifier_in_feature":
                key = (action, u.get("feature_line"), qualifier, old_value)
            elif action == "update_qualifier":
                key = (action, qualifier, old_value)
            else:
                if action == "add_qualifier":
                    self.add_qualifiers[u.get("feature_line")].append(u)
                continue
            self._any_entry[key].append(i)
            self._by_entry[str(u.get("entry", "")).strip(), key].append(i)

    def next_match(self, after, active_entry, keys):
        """after 番より後ろで、keys のどれかに当たる最初の提案を (番号, 提案) で返す。無ければ (after, None)。"""
        best = None
        for key in keys:
            if active_entry in ("", "COMMON"):
                found = (self._any_entry.get(key),)
            else:
                found = (self._by_entry.get((active_entry, key)), self._by_entry.get(("ALL_ENTRIES", key)))
            for numbers in found:
                if not numbers:
                    continue
                k = bisect_right(numbers, after)
                if k < len(numbers) and (best is None or numbers[k] < best):
                    best = numbers[k]
        return (after, None) if best is None else (best, self.updates[best])


def write_autofix_to_file(ann_lines, updates, out_path):
    current_entry = ""
    # 「今どの feature の中か」。継続行の qualifier を feature 単位で絞るために使う
    # （update_qualifier_in_feature）。feature type 列が非空の行がその feature の開始。
    current_feature_line = None
    update_count = 0
    pending_new_features = [u for u in updates if u.get("action") == "add_feature"]
    # 同じ行に同じ qualifier/値を足す add_qualifier が重複して渡っても 1 回しか書かないための記録。
    # COMMON テンプレートの source は全 entry へ複製されるため、提案が entry 数ぶん届きうる。
    added_qualifiers = set()
    # reorder_lines（ANN0875: ST_COMMENT の項目の並べ替え）: 書く位置の行番号 → 元の行番号。
    # 入れ替える行はどれも「項目名と値だけの継続行」なので、行ごと差し替えればよい。
    # 差し替えた後の行にも、ほかの update（値の置き換えなど）はふつうに当たる。
    line_map = {}
    for u in updates:
        if u.get("action") == "reorder_lines":
            for target, src in u.get("line_map", []):
                line_map[int(target)] = int(src)
    index = _UpdateIndex(updates)

    with open(out_path, "w", encoding="utf-8", newline="\n") as fout:
        for line_no_0, line in enumerate(ann_lines):
            line_no = line_no_0 + 1
            if line_no in line_map and 0 < line_map[line_no] <= len(ann_lines):
                line = ann_lines[line_map[line_no] - 1]
                update_count += 1
            clean_line = line.rstrip("\r\n")

            if not clean_line or clean_line.isspace():
                continue

            cols = clean_line.split("\t")
            
            if len(cols) > 0 and cols[0].strip():
                new_entry = cols[0].strip()
                
                if current_entry and new_entry != current_entry:
                    for u in list(pending_new_features):
                        if u.get("entry") == current_entry:
                            fout.write(f"\t{u.get('feature_type', '')}\t\t{u.get('qualifier', '')}\t{u.get('new_value', '')}\n")
                            update_count += 1
                            pending_new_features.remove(u)
                            
                current_entry = new_entry
                
            active_entry = current_entry

            # 列数が合わない行（ANN0140）は解釈せず、そのまま書く
            if len(cols) not in (3, 4, 5):
                fout.write(line + "\n")
                continue
                                
            entry = cols[0]
            feat_type = cols[1]
            loc_str = cols[2]

            if feat_type.strip():
                current_feature_line = line_no

            qualifier = cols[3] if len(cols) > 3 else ""
            value = cols[4] if len(cols) > 4 else ""
            
            line_modified = False

            # この行に当たる提案だけを、提案の並び順に当てる。当てると値が変わるので、毎回引き直す
            pos = -1
            while True:
                pos, u = index.next_match(pos, active_entry, (
                    ("update_location", feat_type.strip(), loc_str.strip().replace(" ", "")),
                    ("update_qualifier_in_feature", current_feature_line, qualifier.strip(), str(value).strip()),
                    ("update_qualifier", qualifier.strip(), str(value).strip()),
                ))
                if u is None:
                    break
                if u["action"] == "update_location":
                    cols[2] = str(u["new_value"])
                    loc_str = cols[2]
                else:
                    if len(cols) == 3:
                        cols.extend([str(u["qualifier"]), str(u["new_value"])])
                    elif len(cols) == 4:
                        cols.append(str(u["new_value"]))
                    else:
                        cols[4] = str(u["new_value"])
                    qualifier = cols[3] if len(cols) > 3 else ""
                    value = cols[4] if len(cols) > 4 else ""
                line_modified = True
                update_count += 1

            if line_modified:
                fout.write("\t".join(cols) + "\n")
            else:
                fout.write(line + "\n")

            for u in index.add_qualifiers.get(line_no, ()):
                key = (line_no, str(u.get("qualifier", "")), str(u.get("new_value", "")))
                if key in added_qualifiers:
                    continue
                added_qualifiers.add(key)
                fout.write(f"\t\t\t{u['qualifier']}\t{u['new_value']}\n")
                update_count += 1
                    
        for u in pending_new_features:
            if u.get("entry") == current_entry or current_entry == "":
                fout.write(f"\t{u.get('feature_type', '')}\t\t{u.get('qualifier', '')}\t{u.get('new_value', '')}\n")
                update_count += 1

    return update_count > 0
    
def write_clean_ann(ann_lines, out_path):
    with open(out_path, "w", encoding="utf-8", newline="\n") as fout:
        for line in ann_lines:
            clean_line = line.rstrip("\r\n")

            if not clean_line or clean_line.isspace():
                continue

            # 列数が合わない行（ANN0140 の ERROR が出ている行）もそのまま書く。以前はここで捨てていて、
            # 自動修正が無い実行のときだけ fixed/ から行が消えていた（write_autofix_to_file は残す。#15）
            fout.write(line + "\n")

def write_aa_fasta(records, out_path, tax_data=None, cv_terms=None):
    has_output = False
    out_lines = []

    for entry_id, record in records.items():
        if entry_id == "COMMON":
            continue

        cds_serial = 1
        default_table_id = get_expected_transl_table(record, tax_data) if tax_data else 1

        for feature in get_features(record, "CDS"):
            if any(q in feature.qualifiers for q in ("pseudo", "pseudogene", "exception")):
                cds_serial += 1
                continue

            table_id, codon_start = get_cds_translation_params(feature, default_table_id)
            aa_seq = get_insdc_translation(feature, record, table_id, codon_start, cv_terms)

            if aa_seq:
                loc_str = getattr(feature, 'original_location', str(feature.location))
                header = f">{entry_id}.{cds_serial} {loc_str}"
                
                seq_lines = [aa_seq[i:i+60] for i in range(0, len(aa_seq), 60)]
                
                out_lines.append(header)
                out_lines.extend(seq_lines)
                out_lines.append("//")
                
                has_output = True
            
            cds_serial += 1

    if has_output:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8", newline="\n") as fout:
            fout.write("\n".join(out_lines) + "\n")
        return True
        
    return False    
                                        
def fast_copy_and_fix_fasta(fasta_content, dst_fasta_path):
    if not fasta_content:
        return

    data = fasta_content
    if data.startswith('>'):
        data = data[1:]

    blocks = data.split('\n>')
    
    with open(dst_fasta_path, 'w', encoding='utf-8', newline='\n') as f:
        for block in blocks:
            if not block or block.isspace():
                continue
                
            idx = block.find('\n')
            if idx == -1:
                # 配列がなくヘッダーのみの場合
                f.write(f">{block}\n//\n")
            else:
                header = block[:idx]
                raw_seq = block[idx+1:].lower()
                
                # 1. 末尾の正しい '//' を安全に除去（改行や空白が連続していても対応）
                raw_seq = strip_terminator(raw_seq)
                
                # 2. 不正な文字（タブ、スペース等の空白、ハイフン、途中の //）のみを削除
                # 元の改行（折り返し）はそのまま維持される。含まないときは正規表現をかけない（全長を作り直すため）
                clean_seq = SEQ_CLEANUP_PATTERN.sub('', raw_seq) if has_seq_cleanup_chars(raw_seq) else raw_seq
                
                # 3. ヘッダー出力後、配列を出力し、最後に // を追加
                f.write(f">{header}\n")
                if clean_seq:
                    # 末尾の余分な改行を一旦整理して出力
                    f.write(clean_seq.rstrip('\r\n') + "\n")
                f.write("//\n")
                
                
